"""In-memory chat transcript and its redacted markdown rendering.

:class:`Transcript` keeps the provider-neutral :class:`Message` history of
one chat session in memory only (at most :data:`MAX_TRANSCRIPT_MESSAGES`;
older messages are dropped and counted). :func:`render_markdown` turns
messages into a markdown document for ``/export``:

- one fixed heading per role (``### User``, ``### Assistant``,
  ``### Tool call``, ``### Tool output (exit N)``); ``system`` messages are
  never exported, only the line ``(system prompt omitted)``;
- text, tool call arguments (canonical JSON) and tool output are put in
  fenced code blocks whose fence is always longer than the longest backtick
  run of the content, so content can never close the fence or inject
  markdown;
- ANSI escapes and control/format characters (except ``\\n`` and ``\\t``)
  are removed, every field is redacted with :func:`redact_text` and the
  whole document is redacted once more at the end;
- the document is capped at :data:`MAX_EXPORT_CHARS` characters: the oldest
  messages are left out (whole messages only) and replaced by the line
  ``... N earlier messages omitted``.

Pure module: no file access, no logging. Writing the file is the job of
``write_export`` in the ``export`` module, outside ``agent/``.
"""

import json
import re
import unicodedata
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from ostack_agent.agent.loop import TurnResult
from ostack_agent.agent.provider import (
    ROLE_SYSTEM,
    ROLE_TOOL,
    ROLE_USER,
    Message,
    ToolCall,
)
from ostack_agent.redact import redact_text

MAX_TRANSCRIPT_MESSAGES = 2000
MAX_EXPORT_CHARS = 2 * 1024 * 1024
# One text field (message content, tool call arguments) is clipped to this.
MAX_FIELD_CHARS = 256 * 1024
# A rendered message larger than this is replaced by a fixed line.
MAX_BLOCK_CHARS = 1024 * 1024
MAX_TITLE_CHARS = 200
MAX_META_CHARS = 200
META_KEYS: Tuple[str, ...] = ("platform", "provider", "model", "exported_at")

DEFAULT_TITLE = "OStack Agent transcript"
SYSTEM_OMITTED = "(system prompt omitted)"
EMPTY_CONTENT = "(empty)"
BLOCK_TOO_LARGE = "(message too large, omitted)"
ARGS_UNSERIALIZABLE = "(arguments not serializable)"
OMITTED_MARKER = "... {count} earlier messages omitted"
CLIPPED_MARKER = "\n[... {count} characters truncated]"

NOT_CONTINUATION = "turn result does not continue this transcript"
INVALID_META_KEY = "meta keys must be one of: " + ", ".join(META_KEYS)
INVALID_META_VALUE = "meta values must be strings"

# ANSI / terminal escape sequences: CSI (7-bit and 8-bit), OSC, 8-bit
# DCS/SOS/OSC/PM/APC strings, nF escapes and other two-byte escapes.
_ANSI_PATTERN = (
    r"\x1b\[[0-?]*[ -/]*[@-~]?"
    r"|\x9b[0-?]*[ -/]*[@-~]?"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"
    r"|[\x90\x98\x9d\x9e\x9f][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"
    r"|\x1b[ -/]+[0-~]?"
    r"|\x1b[0-~]?"
)
# Control, format (zero-width, bidi overrides) and surrogate characters are
# dropped; ``\n`` and ``\t`` are kept.
_DROP_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
_KEEP = frozenset("\n\t")
_BACKTICKS_PATTERN = r"`+"
_EXIT_PATTERN = r"exit_code: (-?[0-9]{1,6})(?:\n|\Z)"


class Transcript:
    """The messages of one chat session, in memory only.

    :meth:`append` takes a :class:`TurnResult`, whose ``messages`` hold the
    whole conversation (input plus the turn); only the messages this
    transcript has not seen yet are added. :meth:`extend` adds messages
    directly (e.g. the user message before a turn). When more than
    :data:`MAX_TRANSCRIPT_MESSAGES` are held, the oldest are dropped and
    counted in :attr:`dropped`.
    """

    def __init__(self) -> None:
        self._messages: List[Message] = []
        self._dropped = 0

    @property
    def dropped(self) -> int:
        """Number of old messages dropped because of the size limit."""
        return self._dropped

    @property
    def total(self) -> int:
        """Number of messages ever added (held plus dropped)."""
        return self._dropped + len(self._messages)

    def __len__(self) -> int:
        return len(self._messages)

    def messages(self) -> Tuple[Message, ...]:
        """Return the held messages, oldest first (an immutable copy)."""
        return tuple(self._messages)

    def clear(self) -> None:
        """Forget every message and reset the dropped counter."""
        self._messages = []
        self._dropped = 0

    def extend(self, messages: Sequence[Message]) -> None:
        """Add ``messages`` in order (``TypeError`` for anything else)."""
        items = tuple(messages)
        if any(not isinstance(item, Message) for item in items):
            raise TypeError("transcript items must be Message")
        self._messages.extend(items)
        excess = len(self._messages) - MAX_TRANSCRIPT_MESSAGES
        if excess > 0:
            del self._messages[:excess]
            self._dropped += excess

    def append(self, turn_result: TurnResult) -> None:
        """Add the messages of ``turn_result`` not seen yet.

        ``turn_result.messages`` must start with the conversation this
        transcript already holds (``ValueError`` otherwise; call
        :meth:`clear` to start a new conversation).
        """
        if not isinstance(turn_result, TurnResult):
            raise TypeError("turn_result must be a TurnResult")
        history = turn_result.messages
        total = self.total
        start = total - len(self._messages)
        if len(history) < total or tuple(history[start:total]) != tuple(self._messages):
            raise ValueError(NOT_CONTINUATION)
        self.extend(history[total:])


def clean_text(text: str) -> str:
    """Remove ANSI escapes and control/format characters except ``\\n``/``\\t``."""
    text = text.replace("\r\n", "\n").replace(" ", "\n").replace(" ", "\n")
    text = re.sub(_ANSI_PATTERN, "", text)
    return "".join(
        ch for ch in text if ch in _KEEP or unicodedata.category(ch) not in _DROP_CATEGORIES
    )


def _field(text: str) -> str:
    # Clean and redact before clipping, so a clip can never cut a secret
    # out of reach of the redaction patterns.
    text = redact_text(clean_text(text))
    if len(text) > MAX_FIELD_CHARS:
        text = text[:MAX_FIELD_CHARS] + CLIPPED_MARKER.format(count=len(text) - MAX_FIELD_CHARS)
    return text


def _one_line(text: str, limit: int) -> str:
    text = " ".join(_field(text).split())
    return text[:limit]


def _fenced(body: str) -> str:
    body = body.rstrip("\n")
    if not body:
        return EMPTY_CONTENT
    longest = max((len(run) for run in re.findall(_BACKTICKS_PATTERN, body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{body}\n{fence}"


def _section(heading: str, body: str) -> str:
    return f"### {heading}\n\n{body}\n\n"


def _arguments_json(arguments: Any) -> str:
    try:
        return json.dumps(arguments, sort_keys=True, ensure_ascii=True)
    except (TypeError, ValueError, RecursionError):
        return ARGS_UNSERIALIZABLE


def _tool_call_section(call: Any) -> str:
    if not isinstance(call, ToolCall):
        return _section("Tool call", ARGS_UNSERIALIZABLE)
    name = call.name if isinstance(call.name, str) else ""
    body = _one_line(name, MAX_TITLE_CHARS) + "\n" + _field(_arguments_json(call.arguments))
    return _section("Tool call", _fenced(body))


def _tool_output_section(content: str) -> str:
    match = re.match(_EXIT_PATTERN, content)
    if match is None:
        return _section("Tool output", _fenced(_field(content)))
    heading = f"Tool output (exit {int(match.group(1))})"
    return _section(heading, _fenced(_field(content[match.end() :])))


def _render_message(message: Message) -> str:
    role = message.role
    if role == ROLE_SYSTEM:
        return SYSTEM_OMITTED + "\n\n"
    if role == ROLE_TOOL:
        return _tool_output_section(message.content)
    if role == ROLE_USER:
        return _section("User", _fenced(_field(message.content)))
    parts = []
    if message.content or not message.tool_calls:
        parts.append(_section("Assistant", _fenced(_field(message.content))))
    parts.extend(_tool_call_section(call) for call in message.tool_calls)
    return "".join(parts)


def _block(message: Message) -> str:
    block = _render_message(message)
    if len(block) > MAX_BLOCK_CHARS:
        return BLOCK_TOO_LARGE + "\n\n"
    return block


def _header(title: Optional[str], meta: Optional[Mapping[str, str]]) -> str:
    if title is not None and not isinstance(title, str):
        raise TypeError("title must be a string")
    if meta is not None and not isinstance(meta, Mapping):
        raise TypeError("meta must be a mapping")
    meta = dict(meta or {})
    if any(key not in META_KEYS for key in meta):
        raise ValueError(INVALID_META_KEY)
    if any(not isinstance(value, str) for value in meta.values()):
        raise ValueError(INVALID_META_VALUE)
    heading = _one_line(title, MAX_TITLE_CHARS) if title else ""
    lines = ["# " + (heading or DEFAULT_TITLE), ""]
    meta_lines = [
        f"- {key}: {_one_line(meta[key], MAX_META_CHARS) or '-'}"
        for key in META_KEYS
        if key in meta
    ]
    if meta_lines:
        lines.extend(meta_lines + [""])
    return "\n".join(lines) + "\n"


def render_markdown(
    messages: Sequence[Message],
    *,
    title: Optional[str] = None,
    meta: Optional[Mapping[str, str]] = None,
    omitted: int = 0,
) -> str:
    """Render ``messages`` as a redacted, size-capped markdown document.

    ``omitted`` is the number of earlier messages already left out by the
    caller (e.g. :attr:`Transcript.dropped`); it is added to the count of the
    ``... N earlier messages omitted`` line.
    """
    if type(omitted) is not int or omitted < 0:
        raise ValueError("omitted must be a non-negative int")
    items = tuple(messages)
    if any(not isinstance(item, Message) for item in items):
        raise TypeError("messages must be Message")
    header = _header(title, meta)
    blocks = [_block(item) for item in items]
    # Keep the newest messages that fit; leave room for the marker line.
    budget = MAX_EXPORT_CHARS - len(header) - 64
    kept = len(blocks)
    size = 0
    for index in range(len(blocks) - 1, -1, -1):
        if size + len(blocks[index]) > budget:
            break
        size += len(blocks[index])
        kept = index
    while True:
        dropped = omitted + kept
        marker = OMITTED_MARKER.format(count=dropped) + "\n\n" if dropped else ""
        document = redact_text(header + marker + "".join(blocks[kept:]))
        if len(document) <= MAX_EXPORT_CHARS or kept >= len(blocks):
            return document[:MAX_EXPORT_CHARS]
        kept += 1
