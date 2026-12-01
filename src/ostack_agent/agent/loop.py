"""Bounded agent loop: model steps and ``ostack`` tool calls for one turn.

:func:`run_turn` sends the conversation to a :class:`Provider`, collects the
streamed text and tool calls of one model response (one *step*), runs the
tool calls one after the other and starts the next step, until the model
answers without a tool call (``stop_reason="done"``) or a limit is hit.

Limits and stop reasons:

- ``max_steps`` (int, 1..:data:`MAX_STEPS_CAP`): one step is one
  ``provider.stream`` call; when every allowed step asked for tools the turn
  ends with ``"max_steps"``.
- ``timeout_s`` (number, >0..:data:`TIMEOUT_CAP_S`): checked with the
  injected ``clock`` before each step, before each streamed event and before
  each tool call (``"timeout"``). A provider call that hangs cannot be
  interrupted from here; HTTP timeouts are the provider's job.
- ``cancel`` (``threading.Event``): checked at the same points
  (``"cancelled"``).
- an ``Exception`` from the provider or from ``on_event`` ends the turn with
  ``"error"``; :attr:`TurnResult.error` is a fixed message naming only the
  exception type (never its text). ``KeyboardInterrupt`` and other
  non-``Exception`` errors are not caught.

After a stop no further tool call runs. Calls of the current step that did
not run are answered with a fixed "not run" tool message, so the history
stays a valid conversation; partial streamed text is kept as an
``assistant`` message.

Tool calls: only ``ostack`` with arguments exactly ``{"argv": ...}`` reach
``tool_runner`` (default :func:`ostack_agent.agent.tools.run_ostack`, which
validates argv itself). When ``skills`` (a
:class:`~ostack_agent.agent.skills.SkillLibrary`) is given, the model is also
offered ``load_skill`` (arguments exactly ``{"name": str}``) and
``read_reference`` (exactly ``{"path": str}``), which the library validates
and answers; with ``skills=None`` only ``ostack`` exists. Anything else is
answered with a fixed refusal that never echoes the model's name or
arguments. At most
:data:`MAX_TOOL_CALLS_PER_STEP` calls run per step; the rest are refused.
Streamed events must hold plain data: text, tool call id and name of exact
type ``str`` and tool call arguments of exact type ``dict`` (a provider
decodes the model's JSON into a dict); anything else is an invalid event and
ends the turn with ``"error"``.

``on_event`` (optional) receives every :class:`TextDelta`, :class:`ToolCall`
and :class:`ToolOutput` for a future UI. If it raises, the turn stops with
``"error"`` (a broken display must not let tools keep running unseen).

The input ``messages`` are never modified; the loop works on a copy.
"""

import math
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

from ostack_agent.agent.provider import (
    LOAD_SKILL_TOOL_NAME,
    OSTACK_TOOL_NAME,
    READ_REFERENCE_TOOL_NAME,
    ROLE_ASSISTANT,
    ROLE_TOOL,
    Event,
    Message,
    Provider,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
    load_skill_tool_spec,
    ostack_tool_spec,
    read_reference_tool_spec,
)
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.agent.tools import ERROR_EXIT, USAGE_EXIT, ToolResult, run_ostack
from ostack_agent.redact import redact_text

MAX_STEPS_CAP = 50
TIMEOUT_CAP_S = 1800
MAX_TOOL_CALLS_PER_STEP = 8

STOP_DONE = "done"
STOP_MAX_STEPS = "max_steps"
STOP_TIMEOUT = "timeout"
STOP_CANCELLED = "cancelled"
STOP_ERROR = "error"

# Fixed tool answers: none of them includes anything sent by the model.
REFUSED_TOOL = "ostack tool: refused: unknown tool; the only tool is ostack"
REFUSED_TOOL_WITH_SKILLS = (
    "ostack tool: refused: unknown tool; the tools are ostack, load_skill and read_reference"
)
REFUSED_ARGUMENTS = 'ostack tool: refused: arguments must be exactly {"argv": [...]}'
REFUSED_SKILL_ARGUMENTS = 'load_skill tool: refused: arguments must be exactly {"name": "..."}'
REFUSED_REFERENCE_ARGUMENTS = (
    'read_reference tool: refused: arguments must be exactly {"path": "..."}'
)
REFUSED_TOO_MANY = (
    f"ostack tool: refused: at most {MAX_TOOL_CALLS_PER_STEP} tool calls per step are run"
)
NOT_RUN = "ostack tool: not run: the turn was stopped"
RUNNER_ERROR = "ostack tool: internal error ({name})"

# Fixed turn errors (only the exception type name is filled in).
PROVIDER_ERROR = "provider error ({name})"
PROVIDER_BAD_EVENT = "provider error (invalid event)"
CALLBACK_ERROR = "on_event callback error ({name})"

ToolRunner = Callable[[Any], ToolResult]


@dataclass(frozen=True)
class ToolOutput:
    """Result of one tool call, as reported to ``on_event``."""

    tool_call_id: str
    exit_code: int
    output: str


@dataclass(frozen=True)
class TurnResult:
    """Outcome of :func:`run_turn`.

    ``messages`` is the full history (input plus this turn), ``text`` the
    text of the last assistant message of the turn (possibly partial),
    ``steps`` the number of ``provider.stream`` calls, ``usage`` the summed
    token counts and ``error`` a fixed, redacted message when
    ``stop_reason == "error"``.
    """

    messages: Tuple[Message, ...]
    text: str
    stop_reason: str
    steps: int
    usage: Usage
    error: Optional[str] = None


class _CallbackFailed(Exception):
    """Internal: ``on_event`` raised (the original is kept as ``__cause__``)."""


class _BadEvent(Exception):
    """Internal: the provider streamed something that is not a valid event."""


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _check_limits(max_steps: Any, timeout_s: Any) -> None:
    if type(max_steps) is not int or not 1 <= max_steps <= MAX_STEPS_CAP:
        raise ValueError(f"max_steps must be an integer from 1 to {MAX_STEPS_CAP}")
    if not _is_number(timeout_s) or not 0 < timeout_s <= TIMEOUT_CAP_S:
        raise ValueError(f"timeout_s must be a number above 0 and at most {TIMEOUT_CAP_S}")


def _valid_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _check_event(event: Any) -> Event:
    # Exact types only (no subclasses): a provider must hand over plain
    # data, so no model-controlled object code runs inside the loop.
    if isinstance(event, TextDelta) and type(event.text) is str:
        return event
    if (
        isinstance(event, ToolCall)
        and type(event.id) is str
        and type(event.name) is str
        and type(event.arguments) is dict
    ):
        return event
    if (
        isinstance(event, Usage)
        and _valid_count(event.input_tokens)
        and _valid_count(event.output_tokens)
    ):
        return event
    raise _BadEvent()


def _refusal(message: str) -> ToolResult:
    return ToolResult(exit_code=USAGE_EXIT, output=message)


def _single_argument(arguments: Any, key: str) -> Any:
    """Return ``arguments[key]`` when ``arguments`` is exactly ``{key: ...}``.

    Raises ``LookupError`` for any other shape; the caller turns every error
    into a fixed refusal.
    """
    if not isinstance(arguments, Mapping):
        raise LookupError()
    keys = list(arguments.keys())
    if len(keys) != 1 or type(keys[0]) is not str or keys[0] != key:
        raise LookupError()
    return arguments[key]


def _checked_result(result: Any) -> ToolResult:
    if not isinstance(result, ToolResult) or type(result.exit_code) is not int:
        return ToolResult(exit_code=ERROR_EXIT, output=RUNNER_ERROR.format(name="bad result"))
    output = result.output if isinstance(result.output, str) else ""
    return ToolResult(exit_code=result.exit_code, output=redact_text(output))


def _run_skill_call(call: ToolCall, skills: SkillLibrary) -> ToolResult:
    """Run one ``load_skill``/``read_reference`` call; problems become refusals."""
    if call.name == LOAD_SKILL_TOOL_NAME:
        key, refusal, method = "name", REFUSED_SKILL_ARGUMENTS, skills.load_skill
    else:
        key, refusal, method = "path", REFUSED_REFERENCE_ARGUMENTS, skills.read_reference
    try:
        value = _single_argument(call.arguments, key)
    except Exception:  # never echo or propagate model-controlled errors
        return _refusal(refusal)
    if type(value) is not str:
        return _refusal(refusal)
    try:
        result = method(value)
    except Exception as exc:  # a library bug must not end the turn
        return ToolResult(exit_code=ERROR_EXIT, output=RUNNER_ERROR.format(name=type(exc).__name__))
    return _checked_result(result)


def _run_call(
    call: ToolCall, tool_runner: ToolRunner, skills: Optional[SkillLibrary] = None
) -> ToolResult:
    """Run one checked tool call; any problem becomes a fixed refusal."""
    if skills is not None and call.name in (LOAD_SKILL_TOOL_NAME, READ_REFERENCE_TOOL_NAME):
        return _run_skill_call(call, skills)
    if call.name != OSTACK_TOOL_NAME:
        return _refusal(REFUSED_TOOL if skills is None else REFUSED_TOOL_WITH_SKILLS)
    try:
        # _check_event already requires a plain dict; the shape check stays
        # inside the try as defense in depth.
        argv = _single_argument(call.arguments, "argv")
    except Exception:  # never echo or propagate model-controlled errors
        return _refusal(REFUSED_ARGUMENTS)
    try:
        # argv is passed on unchanged: the runner (run_ostack) validates it.
        result = tool_runner(argv)
    except Exception as exc:  # a runner bug must not end the turn
        return ToolResult(exit_code=ERROR_EXIT, output=RUNNER_ERROR.format(name=type(exc).__name__))
    return _checked_result(result)


def _tool_message(call_id: str, result: ToolResult) -> Message:
    content = f"exit_code: {result.exit_code}\n{result.output}"
    return Message(role=ROLE_TOOL, content=content, tool_call_id=call_id)


def run_turn(
    provider: Provider,
    messages: Sequence[Message],
    *,
    max_steps: int,
    timeout_s: float,
    clock: Callable[[], float] = time.monotonic,
    cancel: Optional[threading.Event] = None,
    tool_runner: ToolRunner = run_ostack,
    on_event: Optional[Callable[[Any], None]] = None,
    skills: Optional[SkillLibrary] = None,
) -> TurnResult:
    """Run one bounded agent turn (see module docstring)."""
    _check_limits(max_steps, timeout_s)
    if not isinstance(provider, Provider):
        raise TypeError("provider must be a Provider")
    if cancel is not None and not isinstance(cancel, threading.Event):
        raise TypeError("cancel must be a threading.Event")
    if not callable(clock) or not callable(tool_runner):
        raise TypeError("clock and tool_runner must be callable")
    if on_event is not None and not callable(on_event):
        raise TypeError("on_event must be callable")
    if skills is not None and not isinstance(skills, SkillLibrary):
        raise TypeError("skills must be a SkillLibrary")
    history: List[Message] = list(messages)
    if any(not isinstance(message, Message) for message in history):
        raise TypeError("messages must be Message objects")

    if skills is None:
        tools: Tuple[ToolSpec, ...] = (ostack_tool_spec(),)
    else:
        tools = (
            ostack_tool_spec(),
            load_skill_tool_spec(skills.names()),
            read_reference_tool_spec(),
        )
    deadline = clock() + timeout_s
    usage = Usage()
    steps = 0
    text = ""

    def stop_reason() -> Optional[str]:
        if cancel is not None and cancel.is_set():
            return STOP_CANCELLED
        if clock() >= deadline:
            return STOP_TIMEOUT
        return None

    def emit(event: Any) -> None:
        if on_event is None:
            return
        try:
            on_event(event)
        except Exception as exc:
            raise _CallbackFailed(type(exc).__name__) from exc

    def finish(reason: str, error: Optional[str] = None) -> TurnResult:
        return TurnResult(
            messages=tuple(history),
            text=text,
            stop_reason=reason,
            steps=steps,
            usage=usage,
            error=redact_text(error) if error is not None else None,
        )

    while True:
        reason = stop_reason()
        if reason is not None:
            return finish(reason)
        if steps >= max_steps:
            return finish(STOP_MAX_STEPS)
        steps += 1

        parts: List[str] = []
        calls: List[ToolCall] = []
        error: Optional[str] = None
        try:
            stream = provider.stream(tuple(history), tools)
            try:
                for raw in stream:
                    reason = stop_reason()
                    if reason is not None:
                        break
                    event = _check_event(raw)
                    if isinstance(event, Usage):
                        usage = usage + event
                        continue
                    if isinstance(event, TextDelta):
                        parts.append(event.text)
                    else:
                        calls.append(event)
                    emit(event)
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()
        except _CallbackFailed as exc:
            reason, error = STOP_ERROR, CALLBACK_ERROR.format(name=exc.args[0])
        except _BadEvent:
            reason, error = STOP_ERROR, PROVIDER_BAD_EVENT
        except Exception as exc:  # any provider failure ends the turn
            reason, error = STOP_ERROR, PROVIDER_ERROR.format(name=type(exc).__name__)

        step_text = "".join(parts)
        if reason is not None:
            # Interrupted while streaming: keep the partial text, drop the
            # tool calls (none of them ran).
            if step_text:
                history.append(Message(role=ROLE_ASSISTANT, content=step_text))
                text = step_text
            return finish(reason, error)

        text = step_text
        history.append(Message(role=ROLE_ASSISTANT, content=step_text, tool_calls=tuple(calls)))
        if not calls:
            return finish(STOP_DONE)

        for index, call in enumerate(calls):
            if reason is None:
                reason = stop_reason()
            if reason is not None:
                history.append(_tool_message(call.id, _refusal(NOT_RUN)))
                continue
            if index >= MAX_TOOL_CALLS_PER_STEP:
                result = _refusal(REFUSED_TOO_MANY)
            else:
                result = _run_call(call, tool_runner, skills)
            history.append(_tool_message(call.id, result))
            try:
                emit(ToolOutput(call.id, result.exit_code, result.output))
            except _CallbackFailed as exc:
                reason, error = STOP_ERROR, CALLBACK_ERROR.format(name=exc.args[0])
        if reason is not None:
            return finish(reason, error)
