"""``claude-code`` provider, part 3a: parse ``stream-json`` output, build argv.

The ``claude-code`` provider runs the Claude CLI (``claude -p --output-format
stream-json --verbose``) under the runtime profile. The CLI runs its own
tools (``Bash(ostack:*)`` only, enforced by the profile), so the tool uses
it reports are **display only**: they are emitted as :class:`ToolUseView` /
:class:`ToolResultView`, which are deliberately *not* members of the
:data:`~ostack_agent.agent.provider.Event` union. Handing one to
``run_turn`` ends the turn with ``"error"``; nothing here can make the agent
loop run a tool.

This module is pure: no process, no file and no network access. Starting
``claude`` (part 3b) lives in a separate module outside ``providers/``.

:class:`ClaudeStreamState` takes the output one line at a time
(:meth:`~ClaudeStreamState.feed`) and returns the items of that line:

- ``system``/``init`` -> :class:`SessionInfo` (session id and model only;
  ``cwd``, tool and MCP lists, ``apiKeySource``, ... are never emitted);
- ``assistant`` -> :class:`~ostack_agent.agent.provider.TextDelta` per text
  block, :class:`ToolUseView` per ``tool_use`` block (the per-message
  ``usage`` is ignored, it would be counted twice); a message written by
  the CLI itself (``message.model == "<synthetic>"`` or a top-level string
  ``error`` key: login, usage limit, API error) -> exactly one
  :class:`ProviderNotice` with a fixed ``kind`` and nothing else (its text
  is never emitted, see :func:`notice_kind`);
- ``user`` -> :class:`ToolResultView` per ``tool_result`` block (redacted,
  capped like the in-process ``ostack`` tool);
- ``result`` -> :class:`~ostack_agent.agent.provider.Usage` then
  :class:`ResultInfo` (the ``result`` text is not repeated);
- any other line type is ignored (newer CLI versions add types).

Every failure is a :class:`~ostack_agent.agent.provider.ProviderError` with
a fixed message that never echoes the line or a value; it is raised outside
``except`` blocks, so no exception is chained.
"""

import json
from dataclasses import dataclass
from typing import Any, List, Mapping, Optional, Union

from ostack_agent.agent.provider import ProviderError, TextDelta, Usage
from ostack_agent.agent.tools import cap_output
from ostack_agent.agent.transcript import clean_text
from ostack_agent.launcher import Preflight
from ostack_agent.persona import CLAUDE_CODE_PROMPT
from ostack_agent.redact import redact_text

PROVIDER_NAME = "claude-code"
MAX_LINE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 16 * 1024 * 1024
MAX_BLOCKS = 64
MAX_ID_CHARS = 256
MAX_MODEL_CHARS = 128
MAX_SUMMARY_CHARS = 1000
MAX_COUNT = 2**31 - 1
UNKNOWN_MODEL = "-"
BASH_TOOL_NAME = "Bash"

INVALID_OUTPUT = "claude-code: invalid output"
OUTPUT_TOO_LARGE = "claude-code: output too large"
STREAM_ENDED_EARLY = "claude-code: stream ended early"
SESSION_CHANGED = "claude-code: session changed"
INVALID_RESUME = "claude-code: invalid resume session id"

RESULT_SUBTYPES = frozenset(("success", "error_max_turns", "error_during_execution"))
RESULT_SUBTYPE_OTHER = "other"

# A message written by the Claude CLI itself (not by the model).
SYNTHETIC_MODEL = "<synthetic>"
NOTICE_LOGIN = "login"
NOTICE_USAGE_LIMIT = "usage_limit"
NOTICE_PROVIDER_ERROR = "provider_error"
NOTICE_KINDS = frozenset((NOTICE_LOGIN, NOTICE_USAGE_LIMIT, NOTICE_PROVIDER_ERROR))
# The top-level ``error`` key of newer CLI versions, by kind.
NOTICE_ERROR_KINDS = {
    "authentication_failed": NOTICE_LOGIN,
    "rate_limit": NOTICE_USAGE_LIMIT,
    "billing_error": NOTICE_USAGE_LIMIT,
}
# Without an ``error`` key: case-insensitive substrings of the (clipped)
# text, checked in this order; anything else is a provider error.
NOTICE_TEXT_MARKERS = (
    (NOTICE_LOGIN, ("/login", "api key", "oauth token", "authentication")),
    (NOTICE_USAGE_LIMIT, ("usage limit", "rate limit", "credit balance")),
)
MAX_NOTICE_TEXT_CHARS = 2000

_UUID_GROUPS = (8, 4, 4, 4, 12)
_LOWER_HEX = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class SessionInfo:
    """Session id and model from the ``system``/``init`` line."""

    session_id: str
    model: str


@dataclass(frozen=True)
class ToolUseView:
    """A tool use the CLI already runs itself (display only, never executed here)."""

    id: str
    name: str
    summary: str


@dataclass(frozen=True)
class ToolResultView:
    """The (redacted, capped) result of a tool use run by the CLI (display only)."""

    tool_use_id: str
    is_error: bool
    output: str


@dataclass(frozen=True)
class ResultInfo:
    """Outcome of the CLI run from the final ``result`` line."""

    is_error: bool
    subtype: str
    num_turns: int


@dataclass(frozen=True)
class ProviderNotice:
    """A message of the Claude CLI itself (login, usage limit, error).

    Only the fixed ``kind`` (one of :data:`NOTICE_KINDS`) is kept: the text
    and the ``error`` value of the line are never stored.
    """

    kind: str


StreamItem = Union[
    TextDelta, Usage, SessionInfo, ToolUseView, ToolResultView, ResultInfo, ProviderNotice
]


class _Invalid(Exception):
    """Internal: the line has a wrong shape (turned into a static ProviderError)."""


def is_session_id(value: Any) -> bool:
    """True for a lowercase ``8-4-4-4-12`` hex UUID string."""
    if type(value) is not str or len(value) != 36:
        return False
    groups = value.split("-")
    return tuple(len(group) for group in groups) == _UUID_GROUPS and all(
        ch in _LOWER_HEX for group in groups for ch in group
    )


def _printable_ascii(value: Any, limit: int) -> bool:
    return type(value) is str and 1 <= len(value) <= limit and all(" " <= ch <= "~" for ch in value)


def _ident(value: Any) -> str:
    if not _printable_ascii(value, MAX_ID_CHARS):
        raise _Invalid()
    return value


def _count(value: Any) -> int:
    return min(value, MAX_COUNT) if type(value) is int and value >= 0 else 0


def _blocks(message: Any) -> List[Any]:
    if type(message) is not dict:
        raise _Invalid()
    content = message.get("content")
    if type(content) is not list or len(content) > MAX_BLOCKS:
        raise _Invalid()
    for block in content:
        if type(block) is not dict or type(block.get("type")) is not str:
            raise _Invalid()
    return content


def _display(text: str) -> str:
    # Clean and redact before clipping, so a clip cannot cut a secret out of
    # reach of the redaction patterns.
    return redact_text(clean_text(text))


def _summary(name: str, tool_input: Mapping[str, Any]) -> str:
    command = tool_input.get("command")
    if name == BASH_TOOL_NAME and type(command) is str:
        text = command
    else:
        try:
            text = json.dumps(tool_input, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        except (TypeError, ValueError, RecursionError):
            text = "{}"
    return _display(text)[:MAX_SUMMARY_CHARS]


def _tool_use(block: Mapping[str, Any]) -> ToolUseView:
    call_id = _ident(block.get("id"))
    name = _ident(block.get("name"))
    tool_input = block.get("input")
    if type(tool_input) is not dict:
        raise _Invalid()
    return ToolUseView(id=call_id, name=name, summary=_summary(name, tool_input))


def _result_text(content: Any) -> str:
    if content is None:
        return ""
    if type(content) is str:
        return content
    if type(content) is not list or len(content) > MAX_BLOCKS:
        raise _Invalid()
    parts = []
    for item in content:
        if type(item) is not dict:
            raise _Invalid()
        if item.get("type") == "text":
            text = item.get("text")
            if type(text) is not str:
                raise _Invalid()
            parts.append(text)
    return "\n".join(parts)


def _tool_result(block: Mapping[str, Any]) -> ToolResultView:
    tool_use_id = _ident(block.get("tool_use_id"))
    text = _result_text(block.get("content"))
    return ToolResultView(
        tool_use_id=tool_use_id,
        is_error=block.get("is_error") is True,
        output=cap_output(_display(text)),
    )


def _is_notice(data: Mapping[str, Any]) -> bool:
    """True for an ``assistant`` line written by the CLI itself, not the model."""
    if type(data.get("error")) is str:
        return True
    message = data.get("message")
    return type(message) is dict and message.get("model") == SYNTHETIC_MODEL


def _notice_text(message: Any) -> str:
    """The text blocks of a CLI message, joined and clipped ("" for any other shape)."""
    if type(message) is not dict:
        return ""
    content = message.get("content")
    if type(content) is str:
        return content[:MAX_NOTICE_TEXT_CHARS]
    if type(content) is not list:
        return ""
    parts: List[str] = []
    size = 0
    for block in content[:MAX_BLOCKS]:
        if type(block) is dict and block.get("type") == "text":
            text = block.get("text")
            if type(text) is str:
                parts.append(text[: MAX_NOTICE_TEXT_CHARS - size])
                size += len(parts[-1])
                if size >= MAX_NOTICE_TEXT_CHARS:
                    break
    return "\n".join(parts)[:MAX_NOTICE_TEXT_CHARS]


def notice_kind(error: Any, text: Any) -> str:
    """The fixed kind of a CLI message (pure, bounded, no regex).

    A string ``error`` value decides first (:data:`NOTICE_ERROR_KINDS`,
    any other value is :data:`NOTICE_PROVIDER_ERROR`); without one, the
    first :data:`NOTICE_TEXT_MARKERS` entry with a substring in the
    lowercased text clipped to :data:`MAX_NOTICE_TEXT_CHARS` wins.
    """
    if type(error) is str:
        return NOTICE_ERROR_KINDS.get(error, NOTICE_PROVIDER_ERROR)
    if type(text) is not str:
        return NOTICE_PROVIDER_ERROR
    lowered = text[:MAX_NOTICE_TEXT_CHARS].lower()
    for kind, markers in NOTICE_TEXT_MARKERS:
        if any(marker in lowered for marker in markers):
            return kind
    return NOTICE_PROVIDER_ERROR


def _assistant(data: Mapping[str, Any]) -> List[StreamItem]:
    if _is_notice(data):
        # Never a TextDelta: the CLI text (e.g. "run /login") is not an answer.
        return [
            ProviderNotice(kind=notice_kind(data.get("error"), _notice_text(data.get("message"))))
        ]
    items: List[StreamItem] = []
    for block in _blocks(data.get("message")):
        kind = block["type"]
        if kind == "text":
            text = block.get("text")
            if type(text) is not str:
                raise _Invalid()
            if text:
                items.append(TextDelta(text=text))
        elif kind == "tool_use":
            items.append(_tool_use(block))
        # thinking and unknown block types are ignored
    return items


def _user(data: Mapping[str, Any]) -> List[StreamItem]:
    message = data.get("message")
    if type(message) is dict and type(message.get("content")) is str:
        return []  # plain user text
    return [_tool_result(block) for block in _blocks(message) if block["type"] == "tool_result"]


def _result(data: Mapping[str, Any]) -> List[StreamItem]:
    usage = data.get("usage")
    if usage is None:
        usage = {}
    if type(usage) is not dict:
        raise _Invalid()
    subtype = data.get("subtype")
    return [
        Usage(
            input_tokens=_count(usage.get("input_tokens")),
            output_tokens=_count(usage.get("output_tokens")),
        ),
        ResultInfo(
            is_error=data.get("is_error") is True,
            subtype=subtype if subtype in RESULT_SUBTYPES else RESULT_SUBTYPE_OTHER,
            num_turns=_count(data.get("num_turns")),
        ),
    ]


def _model(value: Any) -> str:
    return value if _printable_ascii(value, MAX_MODEL_CHARS) else UNKNOWN_MODEL


_INVALID = object()


def _decode(line: bytes) -> Any:
    try:
        return json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _INVALID


class ClaudeStreamState:
    """Incremental parser of ``claude -p --output-format stream-json --verbose``.

    Feed every output line (bytes, with or without the trailing newline) to
    :meth:`feed`, then call :meth:`finish` at end of output. After an error
    the state stays failed: every later call raises ``invalid output``.
    """

    def __init__(self) -> None:
        self._session_id: Optional[str] = None
        self._total = 0
        self._done = False
        self._failed = False
        self._error = INVALID_OUTPUT

    @property
    def session_id(self) -> Optional[str]:
        """Session id from the ``init`` line (``None`` before it)."""
        return self._session_id

    def feed(self, line: bytes) -> List[StreamItem]:
        """Parse one output line and return its items (possibly none)."""
        error = self._feed_error(line)
        if error is None:
            items = self._parse(line)
            if items is not None:
                return items
            error = self._error
        self._failed = True
        raise ProviderError(error)

    def finish(self) -> List[StreamItem]:
        """End of output: fail unless a ``result`` line was seen."""
        if self._failed:
            raise ProviderError(INVALID_OUTPUT)
        if not self._done:
            self._failed = True
            raise ProviderError(STREAM_ENDED_EARLY)
        return []

    def _feed_error(self, line: Any) -> Optional[str]:
        if self._failed or type(line) is not bytes:
            return INVALID_OUTPUT
        if len(line) > MAX_LINE_BYTES:
            return OUTPUT_TOO_LARGE
        self._total += len(line)
        if self._total > MAX_TOTAL_BYTES:
            return OUTPUT_TOO_LARGE
        return None

    def _parse(self, line: bytes) -> Optional[List[StreamItem]]:
        """Items of ``line``, or ``None`` with :attr:`_error` set."""
        self._error = INVALID_OUTPUT
        if not line.strip():
            return []
        if self._done:
            return None
        data = _decode(line)
        if type(data) is not dict or type(data.get("type")) is not str:
            return None
        session_id = data.get("session_id")
        if self._session_id is not None and "session_id" in data:
            if session_id != self._session_id:
                self._error = SESSION_CHANGED
                return None
        try:
            return self._dispatch(data)
        except _Invalid:
            pass
        return None

    def _dispatch(self, data: Mapping[str, Any]) -> List[StreamItem]:
        kind = data["type"]
        if kind == "system":
            if data.get("subtype") != "init":
                return []
            return self._init(data)
        if kind not in ("assistant", "user", "result"):
            return []  # stream_event and types of other CLI versions
        if self._session_id is None:
            raise _Invalid()  # a known message before init
        if kind == "assistant":
            return _assistant(data)
        if kind == "user":
            return _user(data)
        self._done = True
        return _result(data)

    def _init(self, data: Mapping[str, Any]) -> List[StreamItem]:
        session_id = data.get("session_id")
        if not is_session_id(session_id):
            raise _Invalid()
        if self._session_id is not None:
            return []  # same session (a different one was refused above)
        self._session_id = session_id
        return [SessionInfo(session_id=session_id, model=_model(data.get("model")))]


def stream_argv(pre: Preflight, resume: Optional[str] = None) -> List[str]:
    """argv of one ``claude`` stream-json run; the question goes on stdin.

    The fixed persona :data:`ostack_agent.persona.CLAUDE_CODE_PROMPT` is
    always appended with ``--append-system-prompt`` (before ``--resume``).

    ``resume`` (a session id from a previous :class:`SessionInfo`) adds
    ``--resume <id>`` and must be a lowercase UUID (``ValueError`` otherwise,
    the value is not echoed).
    """
    if not isinstance(pre, Preflight):
        raise TypeError("pre must be a launcher.Preflight")
    argv = [
        pre.claude,
        "-p",
        "--settings",
        pre.profile,
        "--output-format",
        "stream-json",
        "--verbose",
        "--append-system-prompt",
        CLAUDE_CODE_PROMPT,
    ]
    if resume is not None:
        if not is_session_id(resume):
            raise ValueError(INVALID_RESUME)
        argv += ["--resume", resume]
    return argv
