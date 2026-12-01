"""Tests for the provider interface and the bounded agent loop.

No network and no real model: ``FakeProvider`` replays a script of events,
the clock is injected and the tool runner is a recording fake (or the real
:func:`run_ostack` with the in-process CLI replaced by a spy).
"""

import ast
import dataclasses
import math
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Iterator, List, Sequence, Union

import pytest

from ostack_agent.agent import loop, tools
from ostack_agent.agent.loop import (
    CALLBACK_ERROR,
    MAX_STEPS_CAP,
    MAX_TOOL_CALLS_PER_STEP,
    NOT_RUN,
    PROVIDER_BAD_EVENT,
    REFUSED_ARGUMENTS,
    REFUSED_REFERENCE_ARGUMENTS,
    REFUSED_SKILL_ARGUMENTS,
    REFUSED_TOO_MANY,
    REFUSED_TOOL,
    REFUSED_TOOL_WITH_SKILLS,
    TIMEOUT_CAP_S,
    ToolOutput,
    TurnResult,
    run_turn,
)
from ostack_agent.agent.provider import (
    LOAD_SKILL_TOOL_NAME,
    READ_REFERENCE_TOOL_NAME,
    Message,
    Provider,
    ProviderError,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
    load_skill_tool_spec,
    ostack_tool_spec,
    read_reference_tool_spec,
)
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.agent.tools import ToolResult
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
AGENT_PKG = ROOT / "src" / "ostack_agent" / "agent"
FAKE_SECRET = "hunter2"  # noqa: S105  # fake value, must never appear in results

Action = Callable[[], None]
Item = Union[TextDelta, ToolCall, Usage, Action, BaseException, object]


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeProvider(Provider):
    """Replays one scripted list of items per step.

    An item is an event (yielded), a callable (run when reached, e.g. to
    move the clock) or an exception instance (raised mid-stream). A step
    that is itself an exception instance is raised by ``stream`` directly.
    """

    def __init__(self, steps: Sequence[Any]) -> None:
        self.steps = list(steps)
        self.calls: List[Any] = []
        self.closed = 0

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        self.calls.append((tuple(messages), tuple(tools)))
        step = self.steps[len(self.calls) - 1]
        if isinstance(step, BaseException):
            raise step
        return self._gen(step)

    def _gen(self, step: Sequence[Item]) -> Iterator[Any]:
        try:
            for item in step:
                if isinstance(item, BaseException):
                    raise item
                if callable(item) and not isinstance(item, (TextDelta, ToolCall, Usage)):
                    item()
                    continue
                yield item
        finally:
            self.closed += 1


class Runner:
    """Recording fake tool runner."""

    def __init__(self, action: Any = None, output: str = "ok") -> None:
        self.argvs: List[Any] = []
        self.action = action
        self.output = output

    def __call__(self, argv: Any) -> ToolResult:
        self.argvs.append(argv)
        if self.action is not None:
            self.action()
        return ToolResult(exit_code=0, output=self.output)


def ostack_call(call_id: str, *argv: str) -> ToolCall:
    return ToolCall(id=call_id, name="ostack", arguments={"argv": list(argv)})


USER = (Message(role="user", content="is the control plane healthy?"),)


def turn(provider: Provider, **kwargs: Any) -> TurnResult:
    kwargs.setdefault("max_steps", 5)
    kwargs.setdefault("timeout_s", 10)
    kwargs.setdefault("clock", FakeClock())
    kwargs.setdefault("tool_runner", Runner())
    return run_turn(provider, USER, **kwargs)


# --------------------------------------------------------------------------
# 1. steps, text, tool calls
# --------------------------------------------------------------------------


def test_step_without_tool_call_is_done() -> None:
    provider = FakeProvider([[TextDelta("All "), TextDelta("good.")]])
    runner = Runner()
    result = turn(provider, tool_runner=runner)
    assert result.stop_reason == "done"
    assert result.steps == 1
    assert result.text == "All good."
    assert result.error is None
    assert result.messages == USER + (Message(role="assistant", content="All good."),)
    assert runner.argvs == []
    assert len(provider.calls) == 1
    sent_messages, sent_tools = provider.calls[0]
    assert sent_messages == USER
    assert sent_tools == (ostack_tool_spec(),)


def test_tool_call_result_is_sent_back_and_next_step_runs() -> None:
    call = ostack_call("call-1", "cp-health")
    provider = FakeProvider([[TextDelta("Checking."), call], [TextDelta("Healthy.")]])
    runner = Runner(output="pacemaker: ok")
    result = turn(provider, tool_runner=runner)
    assert result.stop_reason == "done"
    assert result.steps == 2
    assert result.text == "Healthy."
    assert runner.argvs == [["cp-health"]]
    assistant = Message(role="assistant", content="Checking.", tool_calls=(call,))
    tool_msg = Message(role="tool", content="exit_code: 0\npacemaker: ok", tool_call_id="call-1")
    assert result.messages[1:] == (
        assistant,
        tool_msg,
        Message(role="assistant", content="Healthy."),
    )
    # The second step sees the tool answer.
    assert provider.calls[1][0] == USER + (assistant, tool_msg)


def test_tool_calls_run_in_order() -> None:
    calls = [ostack_call("a", "detect"), ostack_call("b", "cp-health"), ostack_call("c", "info")]
    provider = FakeProvider([calls, [TextDelta("done")]])
    runner = Runner()
    result = turn(provider, tool_runner=runner)
    assert runner.argvs == [["detect"], ["cp-health"], ["info"]]
    tool_ids = [m.tool_call_id for m in result.messages if m.role == "tool"]
    assert tool_ids == ["a", "b", "c"]


def test_tool_output_is_redacted_again() -> None:
    provider = FakeProvider([[ostack_call("a", "detect")], [TextDelta("done")]])
    runner = Runner(output=f"password={FAKE_SECRET}")
    result = turn(provider, tool_runner=runner)
    assert FAKE_SECRET not in repr(result)


# --------------------------------------------------------------------------
# 2. limits
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, -1, MAX_STEPS_CAP + 1, True, 1.0, "3", None])
def test_bad_max_steps_rejected_before_provider(value: Any) -> None:
    provider = FakeProvider([[TextDelta("x")]])
    with pytest.raises(ValueError):
        turn(provider, max_steps=value)
    assert provider.calls == []


@pytest.mark.parametrize(
    "value",
    [0, -1, TIMEOUT_CAP_S + 1, TIMEOUT_CAP_S + 0.5, math.nan, math.inf, True, "10", None],
)
def test_bad_timeout_rejected_before_provider(value: Any) -> None:
    provider = FakeProvider([[TextDelta("x")]])
    with pytest.raises(ValueError):
        turn(provider, timeout_s=value)
    assert provider.calls == []


@pytest.mark.parametrize("max_steps,timeout_s", [(1, 0.5), (MAX_STEPS_CAP, TIMEOUT_CAP_S)])
def test_limit_boundaries_accepted(max_steps: int, timeout_s: float) -> None:
    result = turn(FakeProvider([[TextDelta("x")]]), max_steps=max_steps, timeout_s=timeout_s)
    assert result.stop_reason == "done"


def test_max_steps_stops_the_turn() -> None:
    provider = FakeProvider([[ostack_call(str(i), "detect")] for i in range(5)])
    runner = Runner()
    result = turn(provider, max_steps=2, tool_runner=runner)
    assert result.stop_reason == "max_steps"
    assert result.steps == 2
    assert len(provider.calls) == 2
    assert len(runner.argvs) == 2
    assert result.messages[-1].role == "tool"


def test_timeout_before_next_step() -> None:
    clock = FakeClock()
    provider = FakeProvider([[ostack_call("a", "detect")], [TextDelta("never")]])
    runner = Runner(action=lambda: clock.advance(11))
    result = turn(provider, clock=clock, tool_runner=runner)
    assert result.stop_reason == "timeout"
    assert result.steps == 1
    assert len(provider.calls) == 1
    assert result.messages[-1] == Message(role="tool", content="exit_code: 0\nok", tool_call_id="a")


def test_timeout_between_events_keeps_partial_text_and_runs_nothing() -> None:
    clock = FakeClock()
    provider = FakeProvider(
        [[TextDelta("Partial"), lambda: clock.advance(10), ostack_call("a", "detect")]]
    )
    runner = Runner()
    result = turn(provider, clock=clock, tool_runner=runner)
    assert result.stop_reason == "timeout"
    assert runner.argvs == []
    assert result.text == "Partial"
    assert result.messages == USER + (Message(role="assistant", content="Partial"),)
    assert provider.closed == 1


def test_timeout_before_tool_call_answers_rest_with_not_run() -> None:
    clock = FakeClock()
    provider = FakeProvider([[ostack_call("a", "detect"), ostack_call("b", "cp-health")]])
    runner = Runner(action=lambda: clock.advance(20))
    result = turn(provider, clock=clock, tool_runner=runner)
    assert result.stop_reason == "timeout"
    assert runner.argvs == [["detect"]]
    assert result.messages[-1] == Message(
        role="tool", content=f"exit_code: 2\n{NOT_RUN}", tool_call_id="b"
    )
    assert len(provider.calls) == 1


def test_cancel_before_start() -> None:
    cancel = threading.Event()
    cancel.set()
    provider = FakeProvider([[TextDelta("x")]])
    result = turn(provider, cancel=cancel)
    assert result.stop_reason == "cancelled"
    assert result.steps == 0
    assert provider.calls == []
    assert result.messages == USER


def test_cancel_during_tool_calls() -> None:
    cancel = threading.Event()
    provider = FakeProvider(
        [[ostack_call("a", "detect"), ostack_call("b", "info")], [TextDelta("never")]]
    )
    runner = Runner(action=cancel.set)
    result = turn(provider, cancel=cancel, tool_runner=runner)
    assert result.stop_reason == "cancelled"
    assert runner.argvs == [["detect"]]
    assert len(provider.calls) == 1
    assert [m.tool_call_id for m in result.messages if m.role == "tool"] == ["a", "b"]


def test_cancel_between_events() -> None:
    cancel = threading.Event()
    provider = FakeProvider([[TextDelta("x"), cancel.set, ostack_call("a", "detect")]])
    runner = Runner()
    result = turn(provider, cancel=cancel, tool_runner=runner)
    assert result.stop_reason == "cancelled"
    assert runner.argvs == []


def test_cancel_must_be_an_event() -> None:
    with pytest.raises(TypeError):
        turn(FakeProvider([[TextDelta("x")]]), cancel=True)


# --------------------------------------------------------------------------
# 3. tool call checks
# --------------------------------------------------------------------------

_MODEL_MARKER = "evil-marker-1234"


@pytest.mark.parametrize(
    "call,expected",
    [
        (ToolCall(id="x", name=_MODEL_MARKER, arguments={"argv": ["detect"]}), REFUSED_TOOL),
        (ToolCall(id="x", name="bash", arguments={"argv": ["detect"]}), REFUSED_TOOL),
        (ToolCall(id="x", name="ostack", arguments={}), REFUSED_ARGUMENTS),
        (ToolCall(id="x", name="ostack", arguments={"args": [_MODEL_MARKER]}), REFUSED_ARGUMENTS),
        (
            ToolCall(id="x", name="ostack", arguments={"argv": ["detect"], _MODEL_MARKER: 1}),
            REFUSED_ARGUMENTS,
        ),
    ],
)
def test_bad_tool_call_refused_statically(call: ToolCall, expected: str) -> None:
    provider = FakeProvider([[call], [TextDelta("ok")]])
    runner = Runner()
    result = turn(provider, tool_runner=runner)
    assert runner.argvs == []
    tool_msg = result.messages[-2]
    assert tool_msg == Message(role="tool", content=f"exit_code: 2\n{expected}", tool_call_id="x")
    assert _MODEL_MARKER not in tool_msg.content
    # The loop continues after a refusal.
    assert result.stop_reason == "done"
    assert result.steps == 2


@pytest.mark.parametrize(
    "argv",
    [["chat"], ["info", "a;b"], ["openstack", "server", "delete"], "detect", [1]],
)
def test_argv_goes_through_run_ostack_validation(
    argv: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    invoked: List[Any] = []
    monkeypatch.setattr(tools, "_invoke", lambda args: invoked.append(args) or (0, "", ""))
    call = ToolCall(id="x", name="ostack", arguments={"argv": argv})
    result = run_turn(
        FakeProvider([[call], [TextDelta("ok")]]),
        USER,
        max_steps=3,
        timeout_s=10,
        clock=FakeClock(),
    )
    assert invoked == []
    assert result.messages[-2].content.startswith("exit_code: 2\nostack tool: refused")


def test_default_runner_is_run_ostack() -> None:
    assert loop.run_turn.__kwdefaults__["tool_runner"] is tools.run_ostack


def test_tool_calls_per_step_are_capped() -> None:
    extra = 2
    calls = [ostack_call(f"c{i}", "detect") for i in range(MAX_TOOL_CALLS_PER_STEP + extra)]
    provider = FakeProvider([calls, [TextDelta("ok")]])
    runner = Runner()
    result = turn(provider, tool_runner=runner)
    assert len(runner.argvs) == MAX_TOOL_CALLS_PER_STEP
    tool_msgs = [m for m in result.messages if m.role == "tool"]
    assert len(tool_msgs) == MAX_TOOL_CALLS_PER_STEP + extra
    for msg in tool_msgs[-extra:]:
        assert msg.content == f"exit_code: 2\n{REFUSED_TOO_MANY}"


def test_runner_exception_becomes_static_tool_error() -> None:
    def boom(_argv: Any) -> ToolResult:
        raise RuntimeError(f"password={FAKE_SECRET}")

    provider = FakeProvider([[ostack_call("a", "detect")], [TextDelta("ok")]])
    result = turn(provider, tool_runner=boom)
    assert result.stop_reason == "done"
    assert result.messages[-2].content == "exit_code: 1\nostack tool: internal error (RuntimeError)"
    assert FAKE_SECRET not in repr(result)


# --------------------------------------------------------------------------
# 4. usage and on_event
# --------------------------------------------------------------------------


def test_usage_is_summed_across_steps() -> None:
    provider = FakeProvider(
        [
            [Usage(10, 2), ostack_call("a", "detect"), Usage(1, 1)],
            [TextDelta("ok"), Usage(30, 5)],
        ]
    )
    result = turn(provider)
    assert result.usage == Usage(input_tokens=41, output_tokens=8)


def test_on_event_receives_text_tool_call_and_result() -> None:
    call = ostack_call("a", "detect")
    seen: List[Any] = []
    provider = FakeProvider([[TextDelta("hi"), Usage(1, 1), call], [TextDelta("bye")]])
    turn(provider, on_event=seen.append, tool_runner=Runner(output="rhosp"))
    assert seen == [
        TextDelta("hi"),
        call,
        ToolOutput(tool_call_id="a", exit_code=0, output="rhosp"),
        TextDelta("bye"),
    ]


def test_on_event_error_stops_turn_before_tools() -> None:
    def broken(_event: Any) -> None:
        raise RuntimeError(f"token={FAKE_SECRET}")

    provider = FakeProvider([[TextDelta("hi"), ostack_call("a", "detect")]])
    runner = Runner()
    result = turn(provider, on_event=broken, tool_runner=runner)
    assert result.stop_reason == "error"
    assert result.error == CALLBACK_ERROR.format(name="RuntimeError")
    assert runner.argvs == []
    assert FAKE_SECRET not in repr(result)


def test_on_event_error_on_tool_output_skips_remaining_calls() -> None:
    def broken(event: Any) -> None:
        if isinstance(event, ToolOutput):
            raise ValueError("display broke")

    provider = FakeProvider(
        [[ostack_call("a", "detect"), ostack_call("b", "info")], [TextDelta("never")]]
    )
    runner = Runner()
    result = turn(provider, on_event=broken, tool_runner=runner)
    assert result.stop_reason == "error"
    assert result.error == CALLBACK_ERROR.format(name="ValueError")
    assert runner.argvs == [["detect"]]
    assert result.messages[-1].content == f"exit_code: 2\n{NOT_RUN}"
    assert len(provider.calls) == 1


# --------------------------------------------------------------------------
# 5. provider errors
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "steps,name",
    [
        ([ProviderError(f"auth failed password={FAKE_SECRET}")], "ProviderError"),
        ([[TextDelta("par"), RuntimeError(f"password={FAKE_SECRET}")]], "RuntimeError"),
        ([[ostack_call("a", "detect")], ValueError(FAKE_SECRET)], "ValueError"),
    ],
)
def test_provider_error_is_static_and_redacted(steps: Any, name: str) -> None:
    runner = Runner()
    result = turn(FakeProvider(steps), tool_runner=runner)
    assert result.stop_reason == "error"
    assert result.error == f"provider error ({name})"
    assert FAKE_SECRET not in repr(result)


def test_partial_text_kept_on_provider_error() -> None:
    result = turn(FakeProvider([[TextDelta("par"), RuntimeError("x"), ostack_call("a", "x")]]))
    assert result.messages[-1] == Message(role="assistant", content="par")
    assert result.text == "par"


class _Str(str):
    pass


class _HostileMapping(Mapping):  # type: ignore[type-arg]
    """A Mapping whose methods raise an error carrying a fake secret."""

    def _boom(self, *_args: Any) -> Any:
        raise RuntimeError(f"password={FAKE_SECRET}")

    __getitem__ = keys = _boom  # type: ignore[assignment]

    def __iter__(self) -> Iterator[str]:
        return self._boom()

    def __len__(self) -> int:
        return self._boom()


class _HostileDict(dict):  # type: ignore[type-arg]
    def keys(self) -> Any:
        raise RuntimeError(f"password={FAKE_SECRET}")


@pytest.mark.parametrize(
    "bad",
    [
        object(),
        TextDelta(1),  # type: ignore[arg-type]
        TextDelta(_Str("x")),
        Usage(-1, 0),
        Usage(True, 0),
        ToolCall(id=1, name="ostack", arguments={}),  # type: ignore[arg-type]
        ToolCall(id=_Str("a"), name="ostack", arguments={"argv": ["detect"]}),
        ToolCall(id="a", name=_Str("ostack"), arguments={"argv": ["detect"]}),
        ToolCall(id="a", name="ostack", arguments=[_MODEL_MARKER]),  # type: ignore[arg-type]
        ToolCall(id="a", name="ostack", arguments=_MODEL_MARKER),  # type: ignore[arg-type]
        ToolCall(id="a", name="ostack", arguments=None),  # type: ignore[arg-type]
        ToolCall(id="a", name="ostack", arguments=_HostileMapping()),
        ToolCall(id="a", name="ostack", arguments=_HostileDict(argv=["detect"])),
    ],
)
def test_invalid_event_is_a_provider_error(bad: Any) -> None:
    runner = Runner()
    result = turn(FakeProvider([[bad, ostack_call("a", "detect")]]), tool_runner=runner)
    assert result.stop_reason == "error"
    assert result.error == PROVIDER_BAD_EVENT
    assert runner.argvs == []
    assert FAKE_SECRET not in repr(result)
    assert _MODEL_MARKER not in repr(result)


@pytest.mark.parametrize("arguments", [_HostileMapping(), _HostileDict(argv=["detect"])])
def test_run_call_contains_hostile_mapping(arguments: Any) -> None:
    # Defense in depth behind _check_event: the shape check never raises.
    runner = Runner()
    call = ToolCall(id="a", name="ostack", arguments=arguments)
    result = loop._run_call(call, runner)
    assert result == ToolResult(exit_code=2, output=REFUSED_ARGUMENTS)
    assert runner.argvs == []


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(3)])
def test_base_exceptions_are_not_caught(exc: BaseException) -> None:
    with pytest.raises(type(exc)):
        turn(FakeProvider([[TextDelta("x"), exc]]))


# --------------------------------------------------------------------------
# 6. immutability
# --------------------------------------------------------------------------


def test_input_messages_not_mutated() -> None:
    messages = [Message(role="system", content="be brief"), Message(role="user", content="hi")]
    before = list(messages)
    provider = FakeProvider([[ostack_call("a", "detect")], [TextDelta("ok")]])
    result = run_turn(
        provider, messages, max_steps=3, timeout_s=10, clock=FakeClock(), tool_runner=Runner()
    )
    assert messages == before
    assert isinstance(result.messages, tuple)
    assert result.messages[:2] == tuple(before)


@pytest.mark.parametrize(
    "obj",
    [
        Message(role="user", content="x"),
        TextDelta("x"),
        ToolCall(id="a", name="ostack", arguments={}),
        Usage(1, 2),
        ToolSpec(name="n", description="d", parameters={}),
        ToolOutput(tool_call_id="a", exit_code=0, output=""),
        TurnResult(messages=(), text="", stop_reason="done", steps=0, usage=Usage()),
    ],
)
def test_dataclasses_are_frozen(obj: Any) -> None:
    field = dataclasses.fields(obj)[0].name
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(obj, field, None)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"role": "admin", "content": "x"},
        {"role": "user", "content": 1},
        {"role": "assistant", "content": "x", "tool_calls": []},
    ],
)
def test_message_validation(kwargs: Any) -> None:
    with pytest.raises(ValueError):
        Message(**kwargs)


def test_messages_must_be_message_objects() -> None:
    with pytest.raises(TypeError):
        run_turn(FakeProvider([]), [{"role": "user"}], max_steps=1, timeout_s=1)  # type: ignore[list-item]


def test_ostack_tool_spec_schema() -> None:
    spec = ostack_tool_spec()
    assert spec.name == "ostack"
    assert spec.parameters["required"] == ["argv"]
    assert spec.parameters["properties"]["argv"] == {"type": "array", "items": {"type": "string"}}
    assert spec.parameters["additionalProperties"] is False
    assert ostack_tool_spec() is not spec  # a fresh copy each time


# --------------------------------------------------------------------------
# 7. static import checks
# --------------------------------------------------------------------------

_NO_IO_MODULES = {"subprocess", "os", "socket", "http", "urllib"}


@pytest.mark.parametrize("name", ["loop.py", "provider.py"])
def test_loop_and_provider_do_no_io(name: str) -> None:
    path = AGENT_PKG / name
    for module in _imported_modules(path):
        assert module.split(".")[0] not in _NO_IO_MODULES, (name, module)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert called not in {"open", "exec", "eval", "__import__"}, (name, called)


# --------------------------------------------------------------------------
# 8. skill tools (load_skill / read_reference)
# --------------------------------------------------------------------------

_SKILL_TEXT = "# demo\nRun `ostack cp-health`.\n"


@pytest.fixture()
def library(tmp_path: Path) -> SkillLibrary:
    root = tmp_path / "skills"
    (root / "demo" / "references").mkdir(parents=True)
    (root / "demo" / "SKILL.md").write_text(_SKILL_TEXT, encoding="utf-8")
    (root / "demo" / "references" / "rhosp.md").write_text(
        f"# ref\npassword={FAKE_SECRET}\n", encoding="utf-8"
    )
    return SkillLibrary(root)


def test_without_skills_only_ostack_is_offered() -> None:
    provider = FakeProvider([[TextDelta("ok")]])
    turn(provider)
    assert [spec.name for spec in provider.calls[0][1]] == ["ostack"]


def test_skill_tools_not_dispatched_without_skills() -> None:
    call = ToolCall(id="x", name="load_skill", arguments={"name": "demo"})
    result = turn(FakeProvider([[call], [TextDelta("ok")]]))
    assert result.messages[-2].content == f"exit_code: 2\n{REFUSED_TOOL}"


def test_with_skills_three_tools_are_offered(library: SkillLibrary) -> None:
    provider = FakeProvider([[TextDelta("ok")]])
    turn(provider, skills=library)
    specs = provider.calls[0][1]
    assert [spec.name for spec in specs] == ["ostack", "load_skill", "read_reference"]
    assert specs[1].parameters["properties"]["name"]["enum"] == ["demo"]


def test_load_skill_and_read_reference_dispatch(library: SkillLibrary) -> None:
    calls = [
        ToolCall(id="a", name="load_skill", arguments={"name": "demo"}),
        ToolCall(id="b", name="read_reference", arguments={"path": "demo/references/rhosp.md"}),
        ostack_call("c", "detect"),
    ]
    events: List[Any] = []
    runner = Runner()
    result = turn(
        FakeProvider([calls, [TextDelta("done")]]),
        skills=library,
        tool_runner=runner,
        on_event=events.append,
    )
    assert result.stop_reason == "done"
    tool_msgs = [m for m in result.messages if m.role == "tool"]
    assert tool_msgs[0] == Message(
        role="tool", content=f"exit_code: 0\n{_SKILL_TEXT}", tool_call_id="a"
    )
    assert tool_msgs[1].content.startswith("exit_code: 0\n# ref\n")
    assert FAKE_SECRET not in repr(result)
    assert runner.argvs == [["detect"]]
    outputs = [e for e in events if isinstance(e, ToolOutput)]
    assert [o.tool_call_id for o in outputs] == ["a", "b", "c"]
    assert FAKE_SECRET not in repr(events)


@pytest.mark.parametrize(
    "call,expected",
    [
        (ToolCall(id="x", name="load_skill", arguments={}), REFUSED_SKILL_ARGUMENTS),
        (ToolCall(id="x", name="load_skill", arguments={"path": "demo"}), REFUSED_SKILL_ARGUMENTS),
        (
            ToolCall(id="x", name="load_skill", arguments={"name": "demo", _MODEL_MARKER: 1}),
            REFUSED_SKILL_ARGUMENTS,
        ),
        (
            ToolCall(id="x", name="load_skill", arguments={"name": [_MODEL_MARKER]}),
            REFUSED_SKILL_ARGUMENTS,
        ),
        (ToolCall(id="x", name="load_skill", arguments={"name": 1}), REFUSED_SKILL_ARGUMENTS),
        (ToolCall(id="x", name="read_reference", arguments={}), REFUSED_REFERENCE_ARGUMENTS),
        (
            ToolCall(id="x", name="read_reference", arguments={"name": _MODEL_MARKER}),
            REFUSED_REFERENCE_ARGUMENTS,
        ),
        (
            ToolCall(id="x", name="read_reference", arguments={"path": {"a": _MODEL_MARKER}}),
            REFUSED_REFERENCE_ARGUMENTS,
        ),
        (
            ToolCall(id="x", name=_MODEL_MARKER, arguments={"name": "demo"}),
            REFUSED_TOOL_WITH_SKILLS,
        ),
        (ToolCall(id="x", name="Load_Skill", arguments={"name": "demo"}), REFUSED_TOOL_WITH_SKILLS),
        (ToolCall(id="x", name="ostack", arguments={"name": "demo"}), REFUSED_ARGUMENTS),
    ],
)
def test_bad_skill_call_refused_statically(
    call: ToolCall, expected: str, library: SkillLibrary
) -> None:
    result = turn(FakeProvider([[call], [TextDelta("ok")]]), skills=library)
    tool_msg = result.messages[-2]
    assert tool_msg == Message(role="tool", content=f"exit_code: 2\n{expected}", tool_call_id="x")
    assert _MODEL_MARKER not in tool_msg.content
    assert result.stop_reason == "done"


@pytest.mark.parametrize(
    "call",
    [
        ToolCall(id="x", name="load_skill", arguments={"name": f"../{_MODEL_MARKER}"}),
        ToolCall(id="x", name="read_reference", arguments={"path": f"/{_MODEL_MARKER}.md"}),
        ToolCall(id="x", name="load_skill", arguments={"name": _MODEL_MARKER}),
    ],
)
def test_skill_library_refusals_do_not_echo(call: ToolCall, library: SkillLibrary) -> None:
    result = turn(FakeProvider([[call], [TextDelta("ok")]]), skills=library)
    content = result.messages[-2].content
    assert content.startswith(("exit_code: 1\n", "exit_code: 2\n"))
    assert _MODEL_MARKER not in content


def test_skill_library_error_is_static(
    library: SkillLibrary, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(name: Any) -> ToolResult:
        raise RuntimeError(_MODEL_MARKER)

    monkeypatch.setattr(library, "load_skill", boom)
    call = ToolCall(id="x", name="load_skill", arguments={"name": "demo"})
    result = turn(FakeProvider([[call], [TextDelta("ok")]]), skills=library)
    assert result.messages[-2].content == "exit_code: 1\nostack tool: internal error (RuntimeError)"


def test_skill_calls_count_towards_per_step_cap(library: SkillLibrary) -> None:
    calls = [
        ToolCall(id=str(i), name="load_skill", arguments={"name": "demo"})
        for i in range(MAX_TOOL_CALLS_PER_STEP + 1)
    ]
    result = turn(FakeProvider([calls, [TextDelta("ok")]]), skills=library)
    tool_msgs = [m for m in result.messages if m.role == "tool"]
    assert tool_msgs[-1].content == f"exit_code: 2\n{REFUSED_TOO_MANY}"
    assert all(m.content.startswith("exit_code: 0") for m in tool_msgs[:-1])


def test_skill_calls_stop_on_cancel(library: SkillLibrary) -> None:
    cancel = threading.Event()
    calls = [
        ToolCall(id="a", name="load_skill", arguments={"name": "demo"}),
        ToolCall(id="b", name="load_skill", arguments={"name": "demo"}),
    ]
    events: List[Any] = []

    def on_event(event: Any) -> None:
        events.append(event)
        if isinstance(event, ToolOutput):
            cancel.set()

    result = turn(FakeProvider([calls]), skills=library, cancel=cancel, on_event=on_event)
    assert result.stop_reason == "cancelled"
    assert result.messages[-1].content == f"exit_code: 2\n{NOT_RUN}"


def test_skills_must_be_a_library(tmp_path: Path) -> None:
    for bad in (str(tmp_path), tmp_path, object()):
        with pytest.raises(TypeError):
            turn(FakeProvider([[TextDelta("x")]]), skills=bad)


def test_skill_tool_specs_schema() -> None:
    load = load_skill_tool_spec()
    assert load.name == LOAD_SKILL_TOOL_NAME == "load_skill"
    assert load.parameters == {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    }
    with_enum = load_skill_tool_spec(("a", "b"))
    assert with_enum.parameters["properties"]["name"] == {"type": "string", "enum": ["a", "b"]}
    assert load_skill_tool_spec() is not load
    ref = read_reference_tool_spec()
    assert ref.name == READ_REFERENCE_TOOL_NAME == "read_reference"
    assert ref.parameters == {
        "type": "object",
        "properties": {"path": {"type": "string"}},
        "required": ["path"],
        "additionalProperties": False,
    }
    assert read_reference_tool_spec() is not ref
