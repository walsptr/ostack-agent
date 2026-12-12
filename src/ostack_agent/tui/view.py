"""Pure view model of the full-screen ``ostack-agent`` chat.

:class:`ChatView` holds the blocks of a conversation as display lines and
is fed the events of :func:`~ostack_agent.agent.loop.run_turn` through
:meth:`ChatView.on_event` (usable as ``run_turn(on_event=view.on_event)``):

- ``begin_turn(question)`` adds a user block: one line from
  :func:`~ostack_agent.agent_app.display_line`;
- :class:`~ostack_agent.agent.provider.TextDelta` goes to a
  :class:`~ostack_agent.agent.live_text.LiveText` per answer segment; only
  the lines it releases are shown while the turn runs;
- :class:`~ostack_agent.agent.provider.ToolCall` closes the current answer
  segment and adds a tool block, collapsed by default, whose header is
  :func:`~ostack_agent.agent_app.tool_call_line` (never the raw model data);
- :class:`~ostack_agent.agent.loop.ToolOutput` is attached to the tool
  block with the same ``tool_call_id``: a status ``exit <code>, <N> lines``
  and a body of the output
  scrubbed, cleaned, redacted and scrubbed again, each line cut to
  :data:`~ostack_agent.agent_app.MAX_LINE_CHARS`, at most
  :data:`MAX_TOOL_BODY_LINES` lines plus a ``[N more lines]`` marker;
- a tool output is matched only against the tool blocks of the current
  turn (a tool call id reused by an earlier turn never receives it);
- the stream items of the ``claude-code`` provider are shown the same way:
  ``ToolUseView`` adds a tool
  block whose header is :func:`~ostack_agent.agent_app.tool_use_line` (with
  the ``aliases`` given at construction) and
  ``ToolResultView`` gives it the
  status ``exit ok|error, <N> lines`` and a body
  made like the one of a ``ToolOutput`` (paths aliased first); a
  ``SessionInfo`` (session id,
  cwd), ``Usage`` and ``ResultInfo`` show nothing;
- a finished tool block renders as ONE line
  ``<header>  <duration>  <status>`` (:data:`STYLE_TOOL` on success,
  :data:`STYLE_TOOL_FAILED` for a non-zero exit code or a claude-code
  ``is_error``, :data:`STYLE_TOOL_DENIED` for an openai-compat output that
  starts with the refusal prefix of :mod:`ostack_agent.agent.tools`); a
  running one renders as its header alone. The duration is measured with the
  injected monotonic ``clock`` from the tool call to its result
  (:func:`format_duration`) and left out when there is no clock, the clock
  fails or the value is not finite or negative. A successful
  ``ostack os <resource> show ...`` block (openai-compat exit 0, claude-code
  not ``is_error``) also shows the resource status before the duration,
  ``<header>  <STATUS>  <duration>  <status>`` (:func:`os_show_status`).
  The line is scrubbed once
  more and cut to :data:`~ostack_agent.agent_app.MAX_LINE_CHARS` (the header
  is shortened first, so the status stays visible); an expanded block shows
  its body below it;
- unknown tool call ids, malformed tool outputs (an id that is not a
  ``str``, an exit code that is not an ``int``; an output that is not a
  ``str`` gives an empty body), other event types and events outside a
  turn are ignored (no exception, nothing shown);
- :attr:`ChatView.phase` names what the running turn does, for the
  progress line of the full-screen chat: :data:`PHASE_THINKING` after
  ``begin_turn`` and after each tool result that reaches a tool block,
  :data:`PHASE_WRITING` after a non-empty text delta, and for a tool block
  ``reading skill <name>`` (``load_skill``), ``reading reference <path>``
  (``read_reference``) or ``running: <command>``, always derived from the
  tool block header (already cleaned, redacted and scrubbed; never the raw
  model arguments), cleaned, redacted and scrubbed once more and cut to
  :data:`~ostack_agent.agent_app.MAX_LINE_CHARS`; ``None`` outside a turn.
  Events that show nothing leave it unchanged;
- ``add_note(text)`` adds one static note line (cleaned, redacted and
  scrubbed like every other line), during a turn or between turns;
- ``last_answer_text()`` gives the text of the last finished answer block
  for ``/copy`` (its redacted display lines; None during a turn);
- ``end_turn(result)`` finishes the last segment; every answer segment then
  shows its final lines (:attr:`LiveText.final_lines`: the answer exactly
  as the line-based chat prints it, plus ``[answer truncated]``), with the
  static line :data:`LIVE_REPLACED` after a segment whose live view
  diverged; a turn that did not finish adds the stop line of the line-based
  chat (``turn stopped (<reason>)[: <error>]``), except a cancelled turn
  (``stop_reason`` ``cancelled``, any provider), which adds the one static
  note :data:`TURN_CANCELLED` instead (its error is never shown). With
  ``answer`` (the
  ``claude-code`` chat), the answer segments of the turn are replaced by
  one answer block after the turn's tool blocks: the final lines of
  ``answer`` as a whole, exactly as the line-based chat prints it.

:meth:`ChatView.render` returns ``(style class, text)`` pairs, one per
display line; no text holds a line break or a control character (a tab is
shown as spaces). The lines of each answer block are styled by
:func:`~ostack_agent.tui.markdown.style_lines` (headings, bullets, code
blocks, quotes, rules, aligned tables; one of :data:`ANSWER_STYLES`), separately per block
and on the already redacted lines, and every styled text is scrubbed once
more; the stored lines (and so ``/export`` and the transcript) stay raw.
:func:`status_line` and :func:`parse_command` give the
status bar and the slash commands with the rules of the line-based chat;
:func:`turn_stats` gives the statistics of the last finished turn
(:class:`LastTurn`: duration and token counts, formatted numbers only) that
the full-screen chat adds to its status bar.

Pure module: no I/O, no processes, no threads, no UI library.
"""

import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Sequence, Tuple, Union

from ostack_agent.agent.live_text import LiveText
from ostack_agent.agent.loop import STOP_CANCELLED, STOP_DONE, ToolOutput, TurnResult
from ostack_agent.agent.provider import (
    LOAD_SKILL_TOOL_NAME,
    READ_REFERENCE_TOOL_NAME,
    TextDelta,
    ToolCall,
    Usage,
)
from ostack_agent.agent.tools import REFUSED_PREFIX
from ostack_agent.agent.transcript import clean_text
from ostack_agent.agent_app import (
    CLEAR_COMMAND,
    EXIT_COMMANDS,
    EXPORT_COMMAND,
    HELP_COMMAND,
    MAX_LINE_CHARS,
    MODEL_COMMAND,
    SCRUBBED,
    TURN_STOPPED,
    PathAliases,
    ToolResultView,
    ToolUseView,
    alias_paths,
    display_line,
    tool_call_line,
    tool_use_line,
)
from ostack_agent.redact import redact_text
from ostack_agent.tui.markdown import (
    STYLE_ANSWER,
    STYLE_MD_CODE,
    STYLE_MD_CODE_FENCE,
    STYLE_MD_HEADING,
    STYLE_MD_QUOTE,
    STYLE_MD_RULE,
    STYLE_MD_TABLE,
    STYLE_MD_TABLE_HEAD,
    style_lines,
)
from ostack_agent.tui.progress import format_elapsed

MAX_TOOL_BODY_LINES = 200
MORE_LINES = "[{count} more lines]"
LIVE_REPLACED = "[live view replaced by the final answer]"
EMPTY_VALUE = "-"
# Last-turn statistics of the status bar (turn_stats).
STATS_LAST_LABEL = "last"
STATS_TOKENS_LABEL = "tokens"
STATS_SEPARATOR = " | "
# The one note of a cancelled turn (both providers; the line-based chat keeps
# its own stop line).
TURN_CANCELLED = "cancelled - back to the input"
TAB = "    "
# Separator between header, duration and status of a finished tool block.
TOOL_SEP = "  "
TOOL_STATUS_CODE = "exit {code}, {count} lines"
TOOL_STATUS_OK = "exit ok, {count} lines"
TOOL_STATUS_ERROR = "exit error, {count} lines"
# Durations below this are shown with one decimal (0.8s), longer ones with
# progress.format_elapsed (1m05s).
SHORT_DURATION_SECONDS = 60
DURATION_EPSILON = 1e-6

# Phases of a running turn (ChatView.phase).
PHASE_THINKING = "thinking..."
PHASE_WRITING = "writing the answer..."
PHASE_SKILL = "reading skill {name}"
PHASE_REFERENCE = "reading reference {path}"
PHASE_RUNNING = "running: {command}"
# Tool block headers start with this prefix (agent_app.tool_call_line/tool_use_line).
HEADER_PREFIX = "> "
# The resource status of an `ostack os <resource> show` block (os_show_status).
OS_SHOW_COMMAND = ("ostack", "os")
OS_SHOW_ACTION = "show"
OS_LIST_ACTION = "list"
OS_JSON_OPTION = "--json"
OS_STATUS_KEY = "status"
OS_STATUS_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
# A header with any of these is not a plain `ostack os` command (claude-code Bash).
SHELL_CHARS = frozenset("|;&<>$`(){}*?[]\\'\"~!#=")

# Style classes of the rendered lines.
STYLE_USER = "class:user"
# STYLE_ANSWER and STYLE_MD_* come from tui.markdown (answer lines).
ANSWER_STYLES = (
    STYLE_ANSWER,
    STYLE_MD_HEADING,
    STYLE_MD_CODE,
    STYLE_MD_CODE_FENCE,
    STYLE_MD_QUOTE,
    STYLE_MD_RULE,
    STYLE_MD_TABLE_HEAD,
    STYLE_MD_TABLE,
)
STYLE_TOOL = "class:tool"
STYLE_TOOL_FAILED = "class:tool-failed"
STYLE_TOOL_DENIED = "class:tool-denied"
STYLE_TOOL_BODY = "class:tool-body"
STYLE_NOTE = "class:note"

# Kinds returned by parse_command.
CMD_EMPTY = "empty"
CMD_EXIT = "exit"
CMD_HELP = "help"
CMD_CLEAR = "clear"
CMD_EXPORT = "export"
CMD_COPY = "copy"
CMD_MODEL = "model"
CMD_UNKNOWN = "unknown"
CMD_QUESTION = "question"

# `/copy [FILE.md]` exists only in the full-screen chat (not in agent_app).
COPY_COMMAND = "/copy"

TURN_ACTIVE = "a turn is already active"
NO_TURN = "no turn is active"
NOT_A_RESULT = "result must be a TurnResult"
QUESTION_NOT_TEXT = "question must be a string"
NOTE_NOT_TEXT = "note must be a string"
INPUT_NOT_TEXT = "input must be a string"
SECRETS_NOT_TEXT = "secrets must be strings"
ALIASES_INVALID = "aliases must be (prefix, alias) string pairs"
ANSWER_NOT_TEXT = "answer must be a string"
CLOCK_NOT_CALLABLE = "clock must be callable"
INDEX_NOT_INT = "tool index must be an integer"
NO_SUCH_TOOL = "no such tool block"


def checked_secrets(secrets: Sequence[str]) -> Tuple[str, ...]:
    if isinstance(secrets, str):
        raise TypeError(SECRETS_NOT_TEXT)
    try:
        items = tuple(secrets)
    except TypeError:
        raise TypeError(SECRETS_NOT_TEXT) from None
    if any(not isinstance(item, str) for item in items):
        raise TypeError(SECRETS_NOT_TEXT)
    # Longest first, so a secret inside another one is replaced with it.
    return tuple(sorted((item for item in items if item), key=len, reverse=True))


def checked_aliases(aliases: Sequence[Tuple[str, str]]) -> PathAliases:
    """``aliases`` as a tuple of ``(prefix, alias)`` string pairs (TypeError otherwise)."""
    if isinstance(aliases, str):
        raise TypeError(ALIASES_INVALID)
    try:
        items = tuple(tuple(pair) for pair in aliases)
    except TypeError:
        raise TypeError(ALIASES_INVALID) from None
    for pair in items:
        if len(pair) != 2 or not all(isinstance(part, str) for part in pair):
            raise TypeError(ALIASES_INVALID)
    return tuple((prefix, alias) for prefix, alias in items)


def clock_value(clock: Optional[Callable[[], float]]) -> Optional[float]:
    """``clock()`` as a finite float; None without a clock, on error or a bad value."""
    if clock is None:
        return None
    try:
        value = clock()
    except Exception:  # a broken clock must never break a turn or a redraw
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:  # an int too big for a float
        return None
    return value if math.isfinite(value) else None


def format_duration(seconds: Any) -> Optional[str]:
    """``0.8s``/``2.1s`` below one minute, else :func:`format_elapsed`; never raises.

    Tenths are rounded down (like the whole seconds of ``format_elapsed``).
    None for a value that is not a finite, non-negative number (also a bool).
    """
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    try:
        value = float(seconds)
    except OverflowError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    if value < SHORT_DURATION_SECONDS:
        # The epsilon keeps a float like 5.8 - 5 (0.7999...) at 0.8; never 60.0s.
        tenths = min(math.floor(value * 10 + DURATION_EPSILON), SHORT_DURATION_SECONDS * 10 - 1)
        return f"{tenths / 10:.1f}s"
    return format_elapsed(value)


@dataclass(frozen=True)
class LastTurn:
    """Statistics of the last finished turn for the status bar (immutable).

    ``seconds`` is its duration by the controller's monotonic clock (None
    when unknown) and ``usage`` the token counts the provider reported.
    """

    seconds: Optional[float]
    usage: Usage


def _token_count(value: Any) -> Optional[int]:
    """``value`` as a plain non-negative int (never a bool); None otherwise."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return int(value)


def turn_stats(seconds: Any, usage: Any) -> Optional[str]:
    """``last: 12.3s | tokens: 1234 in / 567 out`` for the status bar; never raises.

    The duration (:func:`format_duration`) is left out when it is not a
    finite, non-negative number (also a bool). The token part is left out
    when ``usage`` is not a :class:`Usage`, a count is not a non-negative
    int, or both counts are 0 (the provider reported no usage). None when
    both parts are left out. Only formatted numbers: ASCII, one line, at most
    :data:`MAX_LINE_CHARS` characters.
    """
    try:
        parts = []
        duration = format_duration(seconds)
        if duration is not None:
            parts.append(f"{STATS_LAST_LABEL}: {duration}")
        if isinstance(usage, Usage):
            tokens_in = _token_count(usage.input_tokens)
            tokens_out = _token_count(usage.output_tokens)
            if tokens_in is not None and tokens_out is not None and (tokens_in or tokens_out):
                parts.append(f"{STATS_TOKENS_LABEL}: {tokens_in:d} in / {tokens_out:d} out")
        if not parts:
            return None
        line = STATS_SEPARATOR.join(parts)
        if not line.isascii() or not line.isprintable():
            return None
        return line[:MAX_LINE_CHARS]
    except Exception:  # e.g. an int too long to convert: never break the status bar
        return None


def _os_show_header(rest: str) -> bool:
    """True when ``rest`` (a header without its prefix) is ``ostack os <resource...> show ...``."""
    if any(char in SHELL_CHARS for char in rest):
        return False
    tokens = rest.split(" ")
    if tuple(tokens[:2]) != OS_SHOW_COMMAND or OS_JSON_OPTION in tokens:
        return False
    for index, token in enumerate(tokens[2:], start=2):
        if token == OS_SHOW_ACTION:
            # At least one resource word before the action.
            return index > 2
        if not token or token.startswith("-") or token == OS_LIST_ACTION:
            return False
    return False


def os_show_status(header_rest: Any, output: Any, secrets: Sequence[str] = ()) -> Optional[str]:
    """The resource status of an ``ostack os <resource> show`` output, else None.

    ``header_rest`` is the shown tool block header without
    :data:`HEADER_PREFIX`; ``output`` the successful tool output. The value
    of the first ``status: <value>`` line (key case-insensitive, ASCII) is
    kept only when it is one token of :data:`OS_STATUS_RE` with a letter or
    digit, holds none of ``secrets`` and is not changed by redaction.
    Never raises.
    """
    if not isinstance(header_rest, str) or not isinstance(output, str):
        return None
    if not _os_show_header(header_rest):
        return None
    for line in output.split("\n"):
        key, sep, value = line.partition(":")
        if not sep or not key.isascii() or key.lower() != OS_STATUS_KEY:
            continue
        value = value.rstrip("\r").strip(" ")
        if not OS_STATUS_RE.fullmatch(value) or not any(c.isalnum() for c in value):
            return None
        if any(secret in value for secret in secrets) or redact_text(value) != value:
            return None
        return value
    return None


def _line_count(output: Any) -> int:
    return len(output.splitlines()) if isinstance(output, str) else 0


def _scrub(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, SCRUBBED)
    return text


def _shown(line: str, secrets: Sequence[str]) -> str:
    """A display line without tabs or line breaks, scrubbed once more."""
    if "\t" in line:
        line = line.replace("\t", TAB)
    if "\n" in line or "\r" in line:  # never expected after the pipelines
        line = line.replace("\n", " ").replace("\r", " ")
    return _scrub(line, secrets)


@dataclass
class _UserBlock:
    line: str


@dataclass
class _AnswerBlock:
    live: LiveText
    lines: List[str] = field(default_factory=list)
    replaced: bool = False


@dataclass
class _ToolBlock:
    call_id: Optional[str]
    header: str
    # clock() at the tool call (None: unknown).
    started: Optional[float] = None
    # None while running; then the one shown line and its style class.
    status: Optional[str] = None
    line: str = ""
    style: str = STYLE_TOOL
    body: List[str] = field(default_factory=list)
    expanded: bool = False


@dataclass
class _NoteBlock:
    line: str


_Block = Union[_UserBlock, _AnswerBlock, _ToolBlock, _NoteBlock]


@dataclass(frozen=True)
class Command:
    """One parsed input line: ``kind`` (``CMD_*``) and its ``argument``.

    ``argument`` is the export path (possibly empty) for ``CMD_EXPORT`` and
    the file path (possibly empty) for ``CMD_COPY``, the
    stripped model name (possibly empty) for ``CMD_MODEL`` and
    the stripped question for ``CMD_QUESTION`` (still to be checked with
    :func:`ostack_agent.cli.question_problem`); empty otherwise.
    """

    kind: str
    argument: str = ""


def parse_command(text: str) -> Command:
    """Parse one input line with the exact rules of the line-based chat.

    The line is stripped; a blank line is ``CMD_EMPTY``. A line starting
    with ``/`` is a command only when it equals one exactly (``/HELP``,
    ``/exit now`` and ``/export<TAB>x`` are ``CMD_UNKNOWN``); ``/export``
    alone or followed by a space carries the stripped rest as the path,
    ``/model`` likewise the model name and ``/copy`` (full-screen chat
    only) likewise its optional file path.
    Any other line is ``CMD_QUESTION``.
    """
    if not isinstance(text, str):
        raise TypeError(INPUT_NOT_TEXT)
    text = text.strip()
    if not text:
        return Command(CMD_EMPTY)
    if not text.startswith("/"):
        return Command(CMD_QUESTION, text)
    if text in EXIT_COMMANDS:
        return Command(CMD_EXIT)
    if text == HELP_COMMAND:
        return Command(CMD_HELP)
    if text == CLEAR_COMMAND:
        return Command(CMD_CLEAR)
    if text == EXPORT_COMMAND or text.startswith(EXPORT_COMMAND + " "):
        return Command(CMD_EXPORT, text[len(EXPORT_COMMAND) + 1 :].strip())
    if text == COPY_COMMAND or text.startswith(COPY_COMMAND + " "):
        return Command(CMD_COPY, text[len(COPY_COMMAND) + 1 :].strip())
    if text == MODEL_COMMAND or text.startswith(MODEL_COMMAND + " "):
        return Command(CMD_MODEL, text[len(MODEL_COMMAND) + 1 :].strip())
    return Command(CMD_UNKNOWN)


def status_line(
    platform: Optional[str],
    cloud: Optional[str],
    provider: Optional[str],
    model: Optional[str],
    secrets: Sequence[str] = (),
) -> str:
    """``platform: X | cloud: Y | provider: Z | model: W`` on one line.

    Every value goes through :func:`display_line` (``None`` or blank ->
    ``-``); the line is at most :data:`MAX_LINE_CHARS` characters.
    """
    scrub = checked_secrets(secrets)
    parts = []
    for name, value in (
        ("platform", platform),
        ("cloud", cloud),
        ("provider", provider),
        ("model", model),
    ):
        shown = display_line(value, secrets=scrub) if isinstance(value, str) else ""
        parts.append(f"{name}: {shown or EMPTY_VALUE}")
    return _scrub(" | ".join(parts), scrub)[:MAX_LINE_CHARS]


class ChatView:
    """Blocks of one chat session as redacted display lines (see module doc)."""

    def __init__(
        self,
        secrets: Sequence[str] = (),
        aliases: PathAliases = (),
        *,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise TypeError(CLOCK_NOT_CALLABLE)
        self._secrets = checked_secrets(secrets)
        self._aliases = checked_aliases(aliases)
        self._clock = clock
        self._blocks: List[_Block] = []
        self._active = False
        self._segment: Optional[_AnswerBlock] = None
        self._turn_answers: List[_AnswerBlock] = []
        self._turn_tools: List[_ToolBlock] = []
        self._phase: Optional[str] = None

    @property
    def phase(self) -> Optional[str]:
        """What the running turn does (one redacted line); None outside a turn."""
        return self._phase if self._active else None

    @property
    def turn_active(self) -> bool:
        """True between :meth:`begin_turn` and :meth:`end_turn`."""
        return self._active

    @property
    def tool_count(self) -> int:
        """Number of tool blocks (the valid :meth:`toggle_tool` indexes)."""
        return len(self._tools())

    def begin_turn(self, question: str) -> None:
        """Start a turn: add the user block (RuntimeError if one is active)."""
        if self._active:
            raise RuntimeError(TURN_ACTIVE)
        if not isinstance(question, str):
            raise TypeError(QUESTION_NOT_TEXT)
        line = _shown(display_line(question, secrets=self._secrets), self._secrets)
        self._blocks.append(_UserBlock(line))
        self._active = True
        self._phase = PHASE_THINKING
        self._segment = None
        self._turn_answers = []
        self._turn_tools = []

    def on_event(self, event: Any) -> None:
        """Take one ``run_turn`` event; never raises for an unexpected one."""
        if not self._active:
            return
        if isinstance(event, TextDelta):
            self._text(event.text)
        elif isinstance(event, ToolCall):
            self._tool_call(event)
        elif isinstance(event, ToolOutput):
            self._tool_output(event)
        elif isinstance(event, ToolUseView):
            self._tool_use(event)
        elif isinstance(event, ToolResultView):
            self._tool_result(event)
        # Usage and anything else: nothing to show.

    def end_turn(self, result: TurnResult, answer: Optional[str] = None) -> None:
        """Finish the turn: final answer lines and the stop line, if any.

        With ``answer``, the turn's answer segments are replaced by one
        block of the final lines of ``answer`` (see module doc).
        """
        if not self._active:
            raise RuntimeError(NO_TURN)
        if not isinstance(result, TurnResult):
            raise TypeError(NOT_A_RESULT)
        if answer is not None and not isinstance(answer, str):
            raise TypeError(ANSWER_NOT_TEXT)
        self._close_segment()
        if answer is not None:
            self._replace_answers(answer)
        # Every segment was closed (lines = final lines) by _close_segment.
        for block in self._turn_answers:
            block.replaced = block.live.diverged
        if result.stop_reason == STOP_CANCELLED:
            self._blocks.append(_NoteBlock(TURN_CANCELLED))
        elif result.stop_reason != STOP_DONE:
            reason = display_line(str(result.stop_reason), secrets=self._secrets)
            line = TURN_STOPPED.format(reason=reason)
            if result.error:
                line += ": " + display_line(str(result.error), secrets=self._secrets)
            self._blocks.append(_NoteBlock(_shown(line, self._secrets)))
        self._active = False
        self._phase = None
        self._segment = None
        self._turn_answers = []
        self._turn_tools = []

    def add_note(self, text: str) -> None:
        """Add one static note line (cleaned, redacted, scrubbed, bounded)."""
        if not isinstance(text, str):
            raise TypeError(NOTE_NOT_TEXT)
        line = _shown(display_line(text, secrets=self._secrets), self._secrets)
        self._blocks.append(_NoteBlock(line))

    def clear(self) -> None:
        """Remove every block (RuntimeError while a turn is active)."""
        if self._active:
            raise RuntimeError(TURN_ACTIVE)
        self._blocks = []
        self._phase = None

    def last_answer_text(self) -> Optional[str]:
        """The text of the last finished answer block, for ``/copy``; None when there is none.

        Built from the stored display lines of that block (cleaned,
        redacted and scrubbed like every shown line; the raw markdown, not
        the styled render), joined with line breaks, redacted and scrubbed
        once more. None while a turn is active (a partial answer is never
        copied), before any answer, after :meth:`clear` or when the text is
        blank.
        """
        if self._active:
            return None
        for block in reversed(self._blocks):
            if isinstance(block, _AnswerBlock):
                lines = [_shown(line, self._secrets) for line in block.lines]
                text = _scrub(redact_text("\n".join(lines)), self._secrets)
                return text if text.strip() else None
        return None

    def toggle_tool(self, index: int) -> bool:
        """Expand or collapse tool block ``index`` (0 = first); the new state.

        IndexError when ``index`` is not in ``range(tool_count)`` (negative
        indexes are refused too).
        """
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError(INDEX_NOT_INT)
        tools = self._tools()
        if not 0 <= index < len(tools):
            raise IndexError(NO_SUCH_TOOL)
        tools[index].expanded = not tools[index].expanded
        return tools[index].expanded

    def toggle_last_tool(self) -> Optional[bool]:
        """Toggle the last tool block; None (no-op) when there is none."""
        count = self.tool_count
        if count == 0:
            return None
        return self.toggle_tool(count - 1)

    def render(self) -> List[Tuple[str, str]]:
        """``(style class, text)`` per display line, in block order."""
        out: List[Tuple[str, str]] = []
        for block in self._blocks:
            if isinstance(block, _UserBlock):
                out.append((STYLE_USER, block.line))
            elif isinstance(block, _AnswerBlock):
                # Block markdown styling per answer block (fence state never
                # crosses blocks); every styled text is scrubbed once more.
                out.extend(
                    (style, _shown(text, self._secrets)[:MAX_LINE_CHARS])
                    for style, text in style_lines(block.lines, MAX_LINE_CHARS)
                )
                if block.replaced:
                    out.append((STYLE_NOTE, LIVE_REPLACED))
            elif isinstance(block, _ToolBlock):
                if block.status is None:
                    out.append((STYLE_TOOL, block.header))
                else:
                    out.append((block.style, block.line))
                    if block.expanded:
                        out.extend((STYLE_TOOL_BODY, line) for line in block.body)
            else:
                out.append((STYLE_NOTE, block.line))
        return out

    # -- events -------------------------------------------------------------

    def _tools(self) -> List[_ToolBlock]:
        return [block for block in self._blocks if isinstance(block, _ToolBlock)]

    def _text(self, delta: Any) -> None:
        if not isinstance(delta, str) or not delta:
            return
        if self._segment is None:
            self._segment = _AnswerBlock(LiveText(self._secrets))
            self._blocks.append(self._segment)
            self._turn_answers.append(self._segment)
        segment = self._segment
        segment.lines.extend(_shown(line, self._secrets) for line in segment.live.feed(delta))
        self._phase = PHASE_WRITING

    def _close_segment(self) -> None:
        segment = self._segment
        if segment is None:
            return
        segment.live.finish()
        # The whole final redaction (also when the live view diverged).
        segment.lines = [_shown(line, self._secrets) for line in segment.live.final_lines]
        self._segment = None

    def _replace_answers(self, answer: str) -> None:
        segments = {id(block) for block in self._turn_answers}
        self._blocks = [block for block in self._blocks if id(block) not in segments]
        live = LiveText(self._secrets)
        live.feed(answer)
        live.finish()
        block = _AnswerBlock(live, [_shown(line, self._secrets) for line in live.final_lines])
        # One whole final answer: nothing was shown live from this buffer.
        self._turn_answers = []
        if block.lines:
            self._blocks.append(block)

    def _tool_call(self, call: ToolCall) -> None:
        self._close_segment()
        call_id = call.id if isinstance(call.id, str) else None
        header = _shown(tool_call_line(call, self._secrets), self._secrets)
        block = _ToolBlock(call_id=call_id, header=header, started=clock_value(self._clock))
        self._blocks.append(block)
        self._turn_tools.append(block)
        name = call.name if isinstance(call.name, str) else None
        self._phase = self._tool_phase(header, name)

    def _tool_output(self, output: ToolOutput) -> None:
        if not isinstance(output.tool_call_id, str):
            return
        code = output.exit_code
        if isinstance(code, bool) or not isinstance(code, int):
            return
        for block in reversed(self._turn_tools):
            if block.status is None and block.call_id == output.tool_call_id:
                text = output.output
                if code == 0:
                    style = STYLE_TOOL
                elif isinstance(text, str) and text.startswith(REFUSED_PREFIX):
                    style = STYLE_TOOL_DENIED
                else:
                    style = STYLE_TOOL_FAILED
                status = TOOL_STATUS_CODE.format(code=int(code), count=_line_count(text))
                resource = self._resource_status(block, text) if code == 0 else None
                self._finish_tool(block, status, style, resource)
                block.body = self._tool_body(text)
                self._phase = PHASE_THINKING
                return

    def _tool_use(self, view: ToolUseView) -> None:
        if not isinstance(view.name, str) or not isinstance(view.summary, str):
            return
        self._close_segment()
        call_id = view.id if isinstance(view.id, str) else None
        header = _shown(tool_use_line(view, self._secrets, self._aliases), self._secrets)
        block = _ToolBlock(call_id=call_id, header=header, started=clock_value(self._clock))
        self._blocks.append(block)
        self._turn_tools.append(block)
        self._phase = self._tool_phase(header, None)

    def _tool_result(self, view: ToolResultView) -> None:
        if not isinstance(view.tool_use_id, str) or not isinstance(view.is_error, bool):
            return
        for block in reversed(self._turn_tools):
            if block.status is None and block.call_id == view.tool_use_id:
                template = TOOL_STATUS_ERROR if view.is_error else TOOL_STATUS_OK
                status = template.format(count=_line_count(view.output))
                resource = None if view.is_error else self._resource_status(block, view.output)
                style = STYLE_TOOL_FAILED if view.is_error else STYLE_TOOL
                self._finish_tool(block, status, style, resource)
                output = view.output
                if isinstance(output, str):
                    output = alias_paths(output, self._aliases)
                block.body = self._tool_body(output)
                self._phase = PHASE_THINKING
                return

    def _resource_status(self, block: _ToolBlock, output: Any) -> Optional[str]:
        header = block.header
        rest = header[len(HEADER_PREFIX) :] if header.startswith(HEADER_PREFIX) else None
        return os_show_status(rest, output, self._secrets)

    def _finish_tool(
        self, block: _ToolBlock, status: str, style: str, resource: Optional[str] = None
    ) -> None:
        """Set the one shown line of a finished tool block (see module doc)."""
        now = clock_value(self._clock)
        duration = None
        if now is not None and block.started is not None:
            duration = format_duration(now - block.started)
        suffix = TOOL_SEP
        for part in (resource, duration):
            if part:
                suffix += part + TOOL_SEP
        suffix += status
        room = max(MAX_LINE_CHARS - len(suffix), 0)
        line = _shown(block.header[:room] + suffix, self._secrets)
        block.status = status
        block.style = style
        block.line = line[:MAX_LINE_CHARS]

    def _tool_phase(self, header: str, name: Optional[str]) -> str:
        """The phase of a tool block from its shown ``header`` (never raw arguments).

        ``name`` is the tool name of an openai-compat call (None for a
        claude-code tool use): only it selects the skill/reference wording.
        """
        rest = header[len(HEADER_PREFIX) :] if header.startswith(HEADER_PREFIX) else header
        phase = PHASE_RUNNING.format(command=rest)
        for tool, template, key in (
            (LOAD_SKILL_TOOL_NAME, PHASE_SKILL, "name"),
            (READ_REFERENCE_TOOL_NAME, PHASE_REFERENCE, "path"),
        ):
            start = tool + " "
            if name == tool and rest.startswith(start):
                phase = template.format(**{key: rest[len(start) :]})
        return _shown(display_line(phase, secrets=self._secrets), self._secrets)

    def _tool_body(self, output: Any) -> List[str]:
        if not isinstance(output, str):
            return []
        secrets = self._secrets
        text = _scrub(redact_text(clean_text(_scrub(output, secrets))), secrets)
        text = text.rstrip("\n")
        if not text.strip():
            return []
        lines = text.split("\n")
        body = [
            _shown(line[:MAX_LINE_CHARS], secrets)[:MAX_LINE_CHARS]
            for line in lines[:MAX_TOOL_BODY_LINES]
        ]
        if len(lines) > MAX_TOOL_BODY_LINES:
            body.append(MORE_LINES.format(count=len(lines) - MAX_TOOL_BODY_LINES))
        return body
