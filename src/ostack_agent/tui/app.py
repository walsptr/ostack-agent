"""Full-screen ``ostack-agent`` chat on top of :class:`ChatController`.

The only module of the package that imports ``prompt_toolkit`` (optional
extra ``[tui]``), and only inside functions: importing this module never
needs it, and :func:`tui_available` tells whether it can be used.

Screen: the chat pane (the launch banner of
:func:`ostack_agent.tui.banner.banner_lines` for the width of the output at
each redraw, with :data:`TUI_TIPS`, the status text and the optional
``credential:`` line right after it (one fixed line of
:func:`ostack_agent.agent_app.credential_line`, given by the caller), then
an empty line,
then the lines of :meth:`ChatController.lines`; each line a plain text
fragment with a fixed style per ``class:*``, never parsed as HTML or ANSI,
following the bottom line unless scrolled up with the keys below
(:class:`~ostack_agent.tui.scroll.ChatScroll`: while scrolled up, added
lines never move the view, and once lines were added below the pane shows
one :func:`~ostack_agent.tui.scroll.marker_line` styled
:data:`STYLE_SCROLL_MARKER`); ``/clear`` keeps the banner; while a turn runs
the pane ends with one progress line styled :data:`STYLE_PROGRESS`:
:func:`ostack_agent.tui.progress.progress_line` of
:meth:`ChatController.progress`, spinner frame, elapsed time and phase, cut
to the width), one status bar
line, the slash hint line (only while the input is a ``/`` word:
:func:`~ostack_agent.tui.input.slash_hint` for the width, styled
:data:`STYLE_PLACEHOLDER`; gone on any other input) and the input window (one row per line, at most
:data:`~ostack_agent.tui.input.INPUT_MAX_ROWS`; on an empty input the
example question :data:`~ostack_agent.tui.input.INPUT_PLACEHOLDER` styled
:data:`STYLE_PLACEHOLDER`, never sent). With a non-empty ``NO_COLOR`` environment variable
the style has no colors (:func:`style_rules`). The status is a string
(shown as is) or a callable without arguments evaluated at every redraw
(:func:`status_source`: line breaks flattened; when it raises, the last
text it gave, ``-`` before any, never a traceback). Once a turn has
finished, the status bar (never the banner) adds the duration and token
counts of the last turn (:func:`status_bar_text`; formatted numbers only,
the tokens only when the provider reported usage; ``/clear`` removes them).

Keys (the pure ``*_action`` functions below, testable without
``prompt_toolkit``):

- Enter: :meth:`ChatController.submit` of the whole input (all its
  lines); ``/exit``/``/quit`` cancel the active turn, wait for it
  (bounded) and exit 0; the input is always cleared and kept in the
  session's :class:`~ostack_agent.tui.input.InputHistory` (memory only,
  ``/clear`` keeps it);
- Alt+Enter (``escape`` then ``enter``): inserts a line break;
- Up/Down: move between the lines of a multi-line input; on its first
  (Up) or last (Down) line walk the input history, newest first, Down
  ending on the draft that was being typed;
- Tab: completes a slash command (:func:`complete_action`); typing a ``/``
  word shows the matching commands on the hint line above the input;
- Ctrl-C: cancels the running turn (the application stays open); when idle
  exits 130, like Ctrl-C at the prompt of the line-based chat;
- Esc: cancels the running turn; when idle does nothing (never exits, the
  input is kept). Not eager, so the ``escape`` ``enter`` sequence
  (Alt+Enter) is still recognised;
- Ctrl-D on an empty input: the first press adds the note
  :data:`EXIT_CONFIRM_NOTE` and arms :class:`ExitConfirm`; a second Ctrl-D
  right after it (still an empty input) exits 0 (an active turn is
  cancelled and waited for first). Any other key in between disarms it.
  On a non-empty input Ctrl-D deletes the character under the cursor;
- Ctrl-T: expands or collapses the last tool block;
- PageUp/PageDown: scroll the chat pane by one page (the rows of the pane
  at its last render, :data:`~ostack_agent.tui.scroll.PAGE_ROWS_FALLBACK`
  before any); Shift+Up/Shift+Down: by one line; Home/End: to the top /
  back to the bottom (following again, the marker gone), only on an empty
  input (else they move the cursor of the input). Reaching the last line
  follows again. Enter with a non-blank input goes back to the bottom;
  ``/clear`` resets the scroll (:func:`scroll_after_enter`);
- F2: turns the selection mode on or off (:class:`SelectionMode`, off when
  the application opens). While it is on, ``Application.mouse_support``
  (a filter evaluated at every render) is False, so prompt_toolkit turns
  the mouse capture of the terminal off and the terminal itself can select
  and copy text; the status bar starts with :data:`SELECTION_MODE_MARKER`.
  F2 never calls the controller (a running turn goes on, the input is
  kept); every other key works as with the mode off.

Mouse (mouse support on, selection mode off): the wheel over the chat pane scrolls it by
:data:`~ostack_agent.tui.scroll.WHEEL_ROWS` lines through the same
:class:`~ostack_agent.tui.scroll.ChatScroll` (never the built-in scroll of
the ``Window``); a click on the marker line goes back to the bottom
(:func:`~ostack_agent.tui.scroll.chat_mouse_action`); every other mouse
event on the chat pane does nothing. A mouse event counts as a key press
(it disarms the Ctrl-D exit confirmation).

``/copy`` without a file: the controller gets :func:`clipboard_writer` of
the application's own prompt_toolkit output (never ``sys.stdout``
directly); it is called only from ``submit`` in the Enter handler (the UI
thread), never from the turn thread, and removed again on exit.

Every change of the view (also from the turn thread) asks for a redraw
with ``Application.invalidate``; the application also redraws every
:data:`REFRESH_INTERVAL_S` seconds so the spinner and the elapsed time move
without any event. No child process, no network access, no
file access (``/copy FILE.md`` and ``/export`` write through the controller).
"""

from dataclasses import dataclass
from os import environ as _process_environ
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ostack_agent import __version__
from ostack_agent.agent_app import MAX_LINE_CHARS
from ostack_agent.tui.banner import DEFAULT_COLUMNS, NOT_TEXT, banner_lines
from ostack_agent.tui.controller import RESULT_EXIT, ChatController
from ostack_agent.tui.input import (
    INPUT_PLACEHOLDER,
    InputHistory,
    input_rows,
    slash_hint,
    tab_completion,
)
from ostack_agent.tui.progress import progress_line
from ostack_agent.tui.scroll import (
    PAGE_ROWS_FALLBACK,
    ChatScroll,
    apply_mouse_action,
    chat_mouse_action,
    marker_line,
)
from ostack_agent.tui.view import (
    ANSWER_STYLES,
    CMD_CLEAR,
    CMD_EMPTY,
    STYLE_NOTE,
    STYLE_TOOL,
    STYLE_TOOL_BODY,
    STYLE_TOOL_DENIED,
    STYLE_TOOL_FAILED,
    STYLE_USER,
    LastTurn,
    parse_command,
    turn_stats,
)

EXIT_OK = 0
EXIT_INTERRUPTED = 130
# Bounded wait for a cancelled turn when the application exits.
EXIT_WAIT_S = 10.0
# Periodic redraw: the spinner and the elapsed time move without events.
REFRESH_INTERVAL_S = 0.25

STYLE_STATUS = "class:status"
STYLE_BANNER = "class:banner"
STYLE_INPUT = "class:input"
STYLE_PROGRESS = "class:progress"
STYLE_PLACEHOLDER = "class:placeholder"
STYLE_SCROLL_MARKER = "class:scroll-marker"
STYLE_PLAIN = ""

# Fixed style per view class; anything else is shown unstyled.
_KNOWN_STYLES = frozenset(
    (
        STYLE_USER,
        STYLE_TOOL,
        STYLE_TOOL_FAILED,
        STYLE_TOOL_DENIED,
        STYLE_TOOL_BODY,
        STYLE_NOTE,
    )
    + ANSWER_STYLES
)
STYLE_RULES = {
    "banner": "bold ansicyan",
    "user": "bold",
    "answer": "",
    # Markdown blocks of an answer (tui.markdown). Monochrome: the heading
    # stays bold, code is italic, the fence/quote/rule keep their ASCII
    # markers (```, "| ", "----"), the table header stays bold.
    "md-heading": "bold ansimagenta",
    "md-code": "italic ansigreen",
    "md-code-fence": "ansibrightblack",
    "md-quote": "ansiyellow",
    "md-rule": "ansibrightblack",
    # Tables: the header is bold (also without color), the delimiter and
    # body rows stay plain (their "|" and "-" keep them apart).
    "md-table-head": "bold ansicyan",
    "md-table": "",
    "tool": "ansicyan",
    # Monochrome (NO_COLOR) keeps the three tool states apart: plain, bold,
    # bold underline.
    "tool-failed": "bold ansired",
    "tool-denied": "bold underline ansiyellow",
    "tool-body": "ansibrightblack",
    "note": "italic ansibrightblack",
    "progress": "bold ansigreen",
    # Bold also without color: the marker stands out from the conversation.
    "scroll-marker": "bold ansiyellow",
    "status": "reverse",
    "input": "",
    "placeholder": "italic ansibrightblack",
}

# One line of at most 80 columns (the width of the full banner).
TUI_TIPS = "/help, Esc or Ctrl-C cancels, Ctrl-D twice exits, F2 or Shift+drag selects text"
# The start of the status bar while the selection mode is on (F2).
SELECTION_MODE_MARKER = "selection mode (F2: back to mouse scroll)"
# The note of the first Ctrl-D on an empty input (ExitConfirm armed).
EXIT_CONFIRM_NOTE = "press Ctrl-D again to exit"
NO_COLOR_ENV = "NO_COLOR"
# Style words of a color (prompt_toolkit names, fg:/bg: and #rrggbb).
_COLOR_PREFIXES = ("ansi", "fg:", "bg:", "#")

_LINE_BREAKS = str.maketrans({"\n": " ", "\r": " "})
# Status bar text before a callable status has ever succeeded.
STATUS_UNKNOWN = "-"
# Between the status text and the last-turn statistics in the status bar.
STATUS_STATS_SEPARATOR = "  |  "

Status = Union[str, Callable[[], str]]


def tui_available() -> bool:
    """True when ``prompt_toolkit`` can be imported; never raises."""
    try:
        import prompt_toolkit  # noqa: F401
    except Exception:  # ImportError, or a broken installation
        return False
    return True


# -- pure key actions ---------------------------------------------------------


@dataclass(frozen=True)
class Action:
    """What the UI does after a key: exit with a code (None: keep running)."""

    exit_code: Optional[int] = None
    clear_input: bool = False


def finish(controller: ChatController, timeout: float = EXIT_WAIT_S) -> bool:
    """Cancel the active turn and wait for it (bounded); True when done."""
    controller.cancel()
    return controller.wait(timeout)


# The note of a Tab with several slash commands and nothing to add.
COMPLETIONS_NOTE = "commands: {names}"


def enter_action(
    controller: ChatController, text: str, history: Optional[InputHistory] = None
) -> Action:
    """Enter: submit the whole input (kept in ``history``); the input is always cleared."""
    if history is not None:
        history.add(text)
    if controller.submit(text) == RESULT_EXIT:
        finish(controller)
        return Action(exit_code=EXIT_OK, clear_input=True)
    return Action(clear_input=True)


def interrupt_action(controller: ChatController) -> Action:
    """Ctrl-C: cancel the running turn, or exit 130 when idle."""
    if controller.cancel():
        return Action()
    return Action(exit_code=EXIT_INTERRUPTED)


def escape_action(controller: ChatController) -> Action:
    """Esc: cancel the running turn; nothing at all when idle (never exits)."""
    controller.cancel()
    return Action()


class ExitConfirm:
    """The Ctrl-D exit confirmation: two Ctrl-D in a row on an empty input.

    Pure state, no clock: :meth:`eof` is called for a Ctrl-D on an empty
    input, :meth:`key_done` after every key press (the Ctrl-D ones too);
    any key press other than such a Ctrl-D disarms it.
    """

    def __init__(self) -> None:
        self.armed = False
        self._eof_pressed = False

    def eof(self) -> bool:
        """Ctrl-D on an empty input: True to exit (armed), else arm and False."""
        self._eof_pressed = True
        if self.armed:
            self.armed = False
            return True
        self.armed = True
        return False

    def key_done(self) -> None:
        """After one key press: disarm unless it was a Ctrl-D on an empty input."""
        if not self._eof_pressed:
            self.armed = False
        self._eof_pressed = False

    def disarm(self) -> None:
        """Forget a first Ctrl-D (the next one asks for confirmation again)."""
        self.armed = False
        self._eof_pressed = False


def eof_action(controller: ChatController, text: str, confirm: ExitConfirm) -> Optional[Action]:
    """Ctrl-D: None on a non-empty input (disarmed); else ask, or exit 0 when confirmed.

    The first Ctrl-D on an empty input adds :data:`EXIT_CONFIRM_NOTE`; the
    confirmed one cancels the active turn, waits for it (bounded) and exits 0.
    """
    if text:
        confirm.disarm()
        return None
    if not confirm.eof():
        controller.add_note(EXIT_CONFIRM_NOTE)
        return Action()
    finish(controller)
    return Action(exit_code=EXIT_OK)


def complete_action(controller: ChatController, text: str) -> Optional[str]:
    """Tab: the completed slash command, or None (input unchanged).

    Several candidates with nothing more in common add one
    :data:`COMPLETIONS_NOTE` listing them.
    """
    completed, candidates = tab_completion(text)
    if completed is None and len(candidates) > 1:
        controller.add_note(COMPLETIONS_NOTE.format(names=" ".join(candidates)))
    return completed


def toggle_action(controller: ChatController) -> Action:
    """Ctrl-T: expand or collapse the last tool block."""
    controller.toggle_last_tool()
    return Action()


class SelectionMode:
    """The selection mode of F2: pure state, no I/O, no terminal escape.

    Off by default. :meth:`mouse_enabled` is what the application's
    ``mouse_support`` filter asks at every render; prompt_toolkit itself
    turns the terminal's mouse capture on or off from it.
    """

    def __init__(self) -> None:
        self.active = False

    def toggle(self) -> bool:
        """Turn the mode on or off; True when it is now on."""
        self.active = not self.active
        return self.active

    def mouse_enabled(self) -> bool:
        """True while the mode is off (the mouse drives the chat pane)."""
        return not self.active


def clipboard_writer(output: Any) -> Callable[[str], None]:
    """The ``/copy`` writer: ``output.write_raw(sequence)`` then ``output.flush()``.

    ``output`` is the prompt_toolkit output of the application; the
    sequence is the OSC 52 string of
    :func:`~ostack_agent.tui.clipboard.osc52_sequence` (base64 between a
    fixed prefix and terminator), written as is. Its errors reach the
    controller, which shows one fixed note.
    """

    def write(sequence: str) -> None:
        output.write_raw(sequence)
        output.flush()

    return write


def style_rules(environ: Mapping[str, str]) -> Dict[str, str]:
    """The style rules; without any color when ``NO_COLOR`` is set and not empty.

    Monochrome keeps the attributes (bold, italic, reverse) and drops every
    color word, so a rule may become empty.
    """
    if not environ.get(NO_COLOR_ENV):
        return dict(STYLE_RULES)
    return {
        name: " ".join(w for w in rule.split() if not w.lower().startswith(_COLOR_PREFIXES))
        for name, rule in STYLE_RULES.items()
    }


def output_columns(output: Any) -> int:
    """The width of ``output`` (a prompt_toolkit output); :data:`DEFAULT_COLUMNS` on error."""
    try:
        columns = output.get_size().columns
    except Exception:  # a broken or closed output must never break the screen
        return DEFAULT_COLUMNS
    if isinstance(columns, int) and not isinstance(columns, bool) and columns > 0:
        return columns
    return DEFAULT_COLUMNS


def chat_fragments(
    lines: List[Tuple[str, str]],
    banner: Sequence[str] = (),
    progress: Optional[str] = None,
    marker: Optional[str] = None,
    last_row: Optional[int] = None,
) -> List[Tuple[str, str]]:
    """Plain ``(style, text)`` fragments of the chat pane, one line each.

    ``banner`` lines (styled :data:`STYLE_BANNER`) and one empty line come
    first when given, then ``lines``; with ``last_row`` only these rows up
    to that index are kept (the view of a scrolled-up pane). A ``marker``
    line (styled :data:`STYLE_SCROLL_MARKER`) and then a ``progress`` line
    (styled :data:`STYLE_PROGRESS`) come last when not None;
    :func:`chat_rows` counts the lines.
    """
    rows: List[Tuple[str, str]] = [(STYLE_BANNER, str(text)) for text in banner]
    if rows:
        rows.append((STYLE_PLAIN, ""))
    for style, text in lines:
        rows.append((style if style in _KNOWN_STYLES else STYLE_PLAIN, str(text)))
    if last_row is not None:
        rows = rows[: max(last_row, 0) + 1]
    if marker is not None:
        rows.append((STYLE_SCROLL_MARKER, str(marker)))
    if progress is not None:
        rows.append((STYLE_PROGRESS, str(progress)))
    out: List[Tuple[str, str]] = []
    for index, (style, text) in enumerate(rows):
        if index:
            out.append((STYLE_PLAIN, "\n"))
        out.append((style, text.translate(_LINE_BREAKS)))
    return out


def chat_rows(
    lines: List[Tuple[str, str]],
    banner: Sequence[str] = (),
    progress: Optional[str] = None,
    marker: Optional[str] = None,
    last_row: Optional[int] = None,
) -> int:
    """Number of lines :func:`chat_fragments` shows for the same arguments."""
    body = len(lines) + (len(banner) + 1 if banner else 0)
    if last_row is not None:
        body = min(body, max(last_row, 0) + 1)
    return body + (1 if marker is not None else 0) + (1 if progress is not None else 0)


def progress_text(controller: Any, columns: int) -> Optional[str]:
    """The progress line of the running turn for ``columns`` columns; None when idle.

    Never raises: a controller without ``progress`` or a failing one shows
    no progress line.
    """
    try:
        current = controller.progress()
        if not isinstance(current, tuple) or len(current) != 2:
            return None
        phase, elapsed = current
        if not isinstance(phase, str):
            return None
        return progress_line(phase, elapsed, columns)
    except Exception:  # a broken progress source must never break the screen
        return None


def pane_rows(window: Any) -> int:
    """Rows of the chat pane at its last render; :data:`PAGE_ROWS_FALLBACK` when unknown.

    Never raises: no window, no render yet or a broken value give the fallback.
    """
    try:
        rows = window.render_info.window_height
    except Exception:  # not rendered yet (render_info None) or not a window
        return PAGE_ROWS_FALLBACK
    if isinstance(rows, int) and not isinstance(rows, bool) and rows > 0:
        return rows
    return PAGE_ROWS_FALLBACK


def scroll_after_enter(scroll: ChatScroll, text: str) -> None:
    """Enter: ``/clear`` resets the scroll, any other non-blank input goes to the bottom.

    A blank input keeps the view where it is.
    """
    kind = parse_command(text).kind if isinstance(text, str) else CMD_EMPTY
    if kind == CMD_CLEAR:
        scroll.reset()
    elif kind != CMD_EMPTY:
        scroll.bottom()


def status_source(status: Status) -> Callable[[], str]:
    """A ``() -> str`` giving the one-line status bar text.

    A string is flattened once. A callable is called at every use; its
    result is flattened, and any exception gives the last text that
    succeeded (:data:`STATUS_UNKNOWN` before any), never its message.
    """
    if not callable(status):
        fixed = str(status).translate(_LINE_BREAKS)
        return lambda: fixed
    last = [STATUS_UNKNOWN]

    def current() -> str:
        try:
            text = str(status()).translate(_LINE_BREAKS)
        except Exception:  # a broken status must never break the screen
            return last[0]
        last[0] = text
        return text

    return current


def status_bar_text(controller: Any, status_text: str, selection: bool = False) -> str:
    """The status bar: ``status_text``, then the last-turn statistics once known.

    With ``selection`` (the F2 selection mode is on) the line starts with
    :data:`SELECTION_MODE_MARKER` + :data:`STATUS_STATS_SEPARATOR` (first,
    so the cut never hides it), flattened to one line and cut to
    :data:`~ostack_agent.agent_app.MAX_LINE_CHARS`; without it the text is
    exactly the one described below.

    Before any finished turn (or after ``/clear``) the text is ``status_text``
    unchanged. Otherwise ``status_text`` + :data:`STATUS_STATS_SEPARATOR` +
    :func:`~ostack_agent.tui.view.turn_stats` of
    ``controller.last_turn``, flattened to one line and cut to
    :data:`~ostack_agent.agent_app.MAX_LINE_CHARS`. Never raises: a missing
    or failing ``last_turn``, a value that is not a
    :class:`~ostack_agent.tui.view.LastTurn` or no statistics give
    ``status_text``.
    """
    text = _status_with_stats(controller, status_text)
    if selection is not True:
        return text
    try:
        line = f"{SELECTION_MODE_MARKER}{STATUS_STATS_SEPARATOR}{text}"
        return line.translate(_LINE_BREAKS)[:MAX_LINE_CHARS]
    except Exception:  # never break the screen: the marker alone
        return SELECTION_MODE_MARKER


def _status_with_stats(controller: Any, status_text: str) -> str:
    """``status_text`` + the last-turn statistics (see :func:`status_bar_text`)."""
    try:
        last = controller.last_turn
        if not isinstance(last, LastTurn):
            return status_text
        stats = turn_stats(last.seconds, last.usage)
        if stats is None:
            return status_text
        line = f"{status_text}{STATUS_STATS_SEPARATOR}{stats}"
        return line.translate(_LINE_BREAKS)[:MAX_LINE_CHARS]
    except Exception:  # broken statistics must never break the screen
        return status_text


# -- prompt_toolkit application -------------------------------------------------


def build_application(
    controller: ChatController,
    status: Status,
    *,
    input: Any = None,  # noqa: A002  # prompt_toolkit's own parameter name
    output: Any = None,
    environ: Optional[Mapping[str, str]] = None,
    scroll: Optional[ChatScroll] = None,
    credential: Optional[str] = None,
) -> Any:
    """Build the full-screen ``Application`` (needs ``prompt_toolkit``).

    ``environ`` (default: the process environment) only decides
    :func:`style_rules` (``NO_COLOR``); ``scroll`` (default: a new
    :class:`~ostack_agent.tui.scroll.ChatScroll`) is the scroll state of
    the chat pane. ``credential`` (None: no such line) is the banner line
    shown right after the status text; anything but None or a string is a
    ``TypeError`` before the application is built.
    """
    if credential is not None and not isinstance(credential, str):
        raise TypeError(NOT_TEXT.format(name="credential"))
    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.document import Document
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import ConditionalContainer, Dimension, HSplit, Layout, Window
    from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
    from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
    from prompt_toolkit.styles import Style

    status_text = status_source(status)
    selection = SelectionMode()
    state: Dict[str, Any] = {
        "rows": 0,
        "page": PAGE_ROWS_FALLBACK,
        "top": False,
        # The index of the marker line in the last render; None without it.
        "marker": None,
    }
    holder: List[Any] = []
    # Only changed from the event loop (render and key handlers), never
    # from the turn thread: no lock needed.
    if scroll is None:
        scroll = ChatScroll()
    chat_window: List[Any] = []

    def chat_text() -> List[Tuple[str, str]]:
        lines = controller.lines()
        columns = output_columns(holder[0].output) if holder else DEFAULT_COLUMNS
        banner = banner_lines(__version__, status_text(), columns, TUI_TIPS, credential)
        progress = progress_text(controller, columns)
        total = chat_rows(lines, banner)
        free = pane_rows(chat_window[0] if chat_window else None)
        free -= 1 if progress is not None else 0
        scroll.update(total, max(free, 1))
        if scroll.has_new:
            # One row less for the conversation: the marker takes it.
            free -= 1
            scroll.update(total, max(free, 1))
        marker = marker_line(columns) if scroll.has_new else None
        last_row = None if scroll.follow else scroll.position
        state["page"] = max(free, 1)
        state["top"] = scroll.at_top
        state["rows"] = chat_rows(lines, banner, progress, marker, last_row)
        state["marker"] = None if marker is None else chat_rows(lines, banner, None, None, last_row)
        return chat_fragments(lines, banner, progress, marker, last_row)

    def chat_cursor() -> Point:
        # The cursor on the last shown line keeps that line at the bottom of
        # the pane (rows below the scroll position are not given at all); at
        # the top page it is on the first line so row 0 is always shown.
        if state["top"]:
            return Point(x=0, y=0)
        return Point(x=0, y=max(state["rows"] - 1, 0))

    class ChatControl(FormattedTextControl):  # type: ignore[misc]
        """The chat pane: the wheel and a click on the marker drive ``scroll``."""

        def mouse_handler(self, mouse_event: Any) -> Any:
            # position.y is the line of the content (the Window maps the
            # screen row of a wrapped line back to it).
            row = mouse_event.position.y
            on_marker = state["marker"] is not None and row == state["marker"]
            action = chat_mouse_action(mouse_event.event_type, on_marker)
            if not apply_mouse_action(scroll, action):
                return NotImplemented
            return None  # handled: redraw

    chat = Window(
        ChatControl(chat_text, focusable=False, get_cursor_position=chat_cursor),
        wrap_lines=True,
        always_hide_cursor=True,
    )
    chat_window.append(chat)
    status_bar = Window(
        FormattedTextControl(
            lambda: [(STYLE_STATUS, status_bar_text(controller, status_text(), selection.active))],
            focusable=False,
        ),
        height=1,
        style=STYLE_STATUS,
    )
    # Enter is bound below (submit); multiline lets Alt+Enter add a line.
    buffer = Buffer(multiline=True)
    history = InputHistory()
    confirm = ExitConfirm()
    placeholder = ConditionalProcessor(
        AfterInput([(STYLE_PLACEHOLDER, INPUT_PLACEHOLDER)]),
        filter=Condition(lambda: buffer.text == ""),
    )
    input_line = Window(
        BufferControl(buffer=buffer, input_processors=[placeholder]),
        height=lambda: Dimension.exact(input_rows(buffer.text)),
        style=STYLE_INPUT,
    )

    def hint_text() -> Optional[str]:
        columns = output_columns(holder[0].output) if holder else DEFAULT_COLUMNS
        return slash_hint(buffer.text, columns)

    # Shown only while the input is a "/" word; built from fixed text only.
    hint_line = ConditionalContainer(
        Window(
            FormattedTextControl(
                lambda: [(STYLE_PLACEHOLDER, hint_text() or "")],
                focusable=False,
            ),
            height=1,
            style=STYLE_PLACEHOLDER,
        ),
        filter=Condition(lambda: hint_text() is not None),
    )

    bindings = KeyBindings()

    def apply(event: Any, action: Action) -> None:
        if action.clear_input:
            buffer.reset()
        if action.exit_code is not None:
            event.app.exit(result=action.exit_code)

    @bindings.add("enter", eager=True)
    def _enter(event: Any) -> None:
        text = buffer.text
        buffer.reset()  # cleared even if submit raises
        action = enter_action(controller, text, history)
        scroll_after_enter(scroll, text)
        apply(event, action)

    @bindings.add("escape", "enter")
    def _newline(event: Any) -> None:
        buffer.insert_text("\n")

    def show(text: str) -> None:
        buffer.document = Document(text, cursor_position=len(text))

    @bindings.add("up")
    def _up(event: Any) -> None:
        if buffer.document.cursor_position_row > 0:
            buffer.cursor_up()
            return
        text = history.previous(buffer.text)
        if text is not None:
            show(text)

    @bindings.add("down")
    def _down(event: Any) -> None:
        if buffer.document.cursor_position_row < buffer.document.line_count - 1:
            buffer.cursor_down()
            return
        text = history.following()
        if text is not None:
            show(text)

    # Scroll of the chat pane. Up/Down without Shift stay the input keys.
    @bindings.add("pageup")
    def _page_up(event: Any) -> None:
        scroll.page_up(state["page"])

    @bindings.add("pagedown")
    def _page_down(event: Any) -> None:
        scroll.page_down(state["page"])

    @bindings.add("s-up")
    def _line_up(event: Any) -> None:
        scroll.line_up()

    @bindings.add("s-down")
    def _line_down(event: Any) -> None:
        scroll.line_down()

    # Home/End scroll only on an empty input; else the default bindings
    # move the cursor of the input as before.
    input_empty = Condition(lambda: buffer.text == "")

    @bindings.add("home", filter=input_empty)
    def _top(event: Any) -> None:
        scroll.top()

    @bindings.add("end", filter=input_empty)
    def _bottom(event: Any) -> None:
        scroll.bottom()

    @bindings.add("tab")
    def _complete(event: Any) -> None:
        text = complete_action(controller, buffer.text)
        if text is not None:
            show(text)

    @bindings.add("c-c", eager=True)
    @bindings.add(Keys.SIGINT, eager=True)
    def _interrupt(event: Any) -> None:
        apply(event, interrupt_action(controller))

    # Not eager: an ``escape`` sequence (Alt+Enter) can still be bound later.
    @bindings.add("escape")
    def _escape(event: Any) -> None:
        apply(event, escape_action(controller))

    @bindings.add("c-d", eager=True)
    def _eof(event: Any) -> None:
        action = eof_action(controller, buffer.text, confirm)
        if action is None:
            buffer.delete()
            return
        apply(event, action)

    @bindings.add("c-t", eager=True)
    def _toggle(event: Any) -> None:
        apply(event, toggle_action(controller))

    # F2: the selection mode. Only the state changes; the mouse_support
    # filter below reads it at the next render (the key press redraws).
    @bindings.add("f2", eager=True)
    def _selection(event: Any) -> None:
        selection.toggle()

    app = Application(
        layout=Layout(
            HSplit([chat, status_bar, hint_line, input_line]), focused_element=input_line
        ),
        key_bindings=bindings,
        style=Style.from_dict(style_rules(_process_environ if environ is None else environ)),
        full_screen=True,
        mouse_support=Condition(selection.mouse_enabled),
        refresh_interval=REFRESH_INTERVAL_S,
        input=input,
        output=output,
    )
    # Runs after every key press (also typed text): any key but a confirming
    # Ctrl-D disarms the exit confirmation.
    app.key_processor.after_key_press += lambda _sender: confirm.key_done()
    holder.append(app)
    controller.set_on_change(app.invalidate)
    controller.set_clipboard_writer(clipboard_writer(app.output))
    return app


def run_app(
    controller: ChatController,
    status: Status,
    *,
    input: Any = None,  # noqa: A002  # prompt_toolkit's own parameter name
    output: Any = None,
    environ: Optional[Mapping[str, str]] = None,
    credential: Optional[str] = None,
) -> int:
    """Run the application; the exit code (0 or 130).

    ``credential`` is the banner line of :func:`build_application`. On
    every exit path the active turn is cancelled and waited for (bounded by
    :data:`EXIT_WAIT_S`) and the redraw callback is removed.
    """
    app = build_application(
        controller, status, input=input, output=output, environ=environ, credential=credential
    )
    try:
        result = app.run()
    except KeyboardInterrupt:
        result = EXIT_INTERRUPTED
    finally:
        finish(controller)
        controller.set_on_change(None)
        controller.set_clipboard_writer(None)
    if isinstance(result, int) and not isinstance(result, bool):
        return result
    return EXIT_OK
