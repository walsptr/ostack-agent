"""Full-screen and inline ``ostack-agent`` chat on top of :class:`ChatController`.

Full screen by default (R5-7, like Claude Code: alternate screen, the
mouse wheel scrolls the chat pane and a drag selects and copies text, see
"Mouse" below). ``OSTACK_AGENT_TUI=inline`` picks the inline chat
(R5-6, :func:`run_app`, :func:`~ostack_agent.tui.inline.chat_mode`): no
alternate screen, no mouse capture; the banner (tips
:data:`~ostack_agent.tui.inline.INLINE_TIPS`) and the finished conversation
are printed once into the terminal's scrollback
(:class:`~ostack_agent.tui.inline.Transcript`), and only the live lines of
the running turn (:func:`~ostack_agent.tui.inline.live_tail`), the progress
line, the input box, the slash menu and the status line are drawn (see
:func:`build_application`). The rest of this text describes the
full-screen mode; the keys are the same except the scroll keys.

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
to the width; a question line starts with :data:`INPUT_PROMPT`), then the
input box: a line of :data:`INPUT_RULE_CHAR` (styled
:data:`STYLE_INPUT_RULE`), the input window (:data:`INPUT_PROMPT` before
its first line, :data:`INPUT_INDENT` before the others; one row per line,
at most :data:`~ostack_agent.tui.input.INPUT_MAX_ROWS`; on an empty input
the example question :data:`~ostack_agent.tui.input.INPUT_PLACEHOLDER`
styled :data:`STYLE_PLACEHOLDER`, never sent) and another line; then the
slash menu (only while the input is a ``/`` word:
:func:`~ostack_agent.tui.input.slash_menu` for the width, one row per
matching command, the selected one styled :data:`STYLE_MENU_SELECTED`, the
others :data:`STYLE_MENU`; gone on any other input), the status line and
an empty filler. The chat pane is only as high as its lines
(``dont_extend_height``), so the input box follows the conversation like
Claude Code's and sits at the bottom only once the conversation fills the
screen; the page of the scroll keys is the screen height less the input
box, the menu and the status line (:data:`FIXED_ROWS`). With a non-empty
``NO_COLOR`` environment variable the style has no colors
(:func:`style_rules`). The status is a string (shown as is) or a
callable without arguments evaluated at every redraw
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
- Up/Down: while the slash menu has a candidate, move its selection
  (:func:`~ostack_agent.tui.input.menu_move`, wrapping; reset to the first
  row on every change of the input); otherwise move between the lines of a
  multi-line input; on its first (Up) or last (Down) line walk the input
  history, newest first, Down ending on the draft that was being typed;
- Tab: puts the selected command of the slash menu in the input
  (:func:`menu_text`); Enter with the menu open runs the selected command
  when it is the only one or was chosen with Up/Down, else only puts it in
  the input (:func:`menu_enter`). While the input shows a history entry,
  Up/Down keep walking the history (also for a slash command);
- Ctrl-C: cancels the running turn (the application stays open); when idle
  exits 130, like Ctrl-C at the prompt of the line-based chat;
- Esc: cancels the running turn; when idle does nothing (never exits, the
  input is kept); an open slash menu is closed (the input is cleared),
  and a running turn is cancelled as well. Not eager, so the ``escape`` ``enter`` sequence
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
Mouse (R5-7, always captured in the full-screen mode, like Claude Code):
the wheel over the chat pane scrolls it by
:data:`~ostack_agent.tui.scroll.WHEEL_ROWS` lines through the same
:class:`~ostack_agent.tui.scroll.ChatScroll` (never the built-in scroll of
the ``Window``); a click on the marker line goes back to the bottom
(:func:`~ostack_agent.tui.scroll.chat_mouse_action`). A left-button drag
over the chat pane selects text
(:class:`~ostack_agent.tui.selection.TextSelection`, drawn reversed by
:func:`~ostack_agent.tui.selection.highlight`); on release the selected
plain text (:func:`~ostack_agent.tui.selection.selected_text`) is sent to
the terminal clipboard as one OSC 52 sequence through the same writer as
``/copy`` and the status bar starts with :func:`copy_notice` for
:data:`NOTICE_S` seconds. A plain click clears the selection; it stays
(also while scrolling) until the next click, ``/clear`` or a collapsed
tool block. Shift+drag is left to the
terminal (most terminals select natively then). A mouse event counts as a
key press (it disarms the Ctrl-D exit confirmation).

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

import time
from dataclasses import dataclass
from os import environ as _process_environ
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ostack_agent import __version__
from ostack_agent.agent_app import MAX_LINE_CHARS
from ostack_agent.tui.banner import DEFAULT_COLUMNS, NOT_TEXT, banner_lines
from ostack_agent.tui.clipboard import osc52_sequence
from ostack_agent.tui.controller import RESULT_EXIT, ChatController
from ostack_agent.tui.inline import (
    CHAT_MODE_INLINE,
    INLINE_TIPS,
    Transcript,
    chat_mode,
    live_tail,
)
from ostack_agent.tui.input import (
    INPUT_PLACEHOLDER,
    InputHistory,
    input_rows,
    menu_choice,
    menu_move,
    slash_completions,
    slash_menu,
)
from ostack_agent.tui.progress import progress_line
from ostack_agent.tui.scroll import (
    PAGE_ROWS_FALLBACK,
    ChatScroll,
    apply_mouse_action,
    chat_mouse_action,
    marker_line,
)
from ostack_agent.tui.selection import (
    SELECT_END,
    SELECT_EXTEND,
    SELECT_START,
    TextSelection,
    highlight,
    pad_empty_lines,
    selected_text,
    selection_event,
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
STYLE_INPUT_RULE = "class:input-rule"
STYLE_PROMPT = "class:prompt"
STYLE_MENU = "class:menu"
STYLE_MENU_SELECTED = "class:menu-selected"
# The prompt before the first input line, and the indent of the others.
INPUT_PROMPT = "> "
INPUT_INDENT = "  "
# The rows under the chat pane besides the input and the slash menu: the
# two lines of the input box and the status bar.
FIXED_ROWS = 3
# The character of the lines above and below the input.
INPUT_RULE_CHAR = "\u2500"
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
    # The footer under the input box: dim, no bar.
    "status": "ansibrightblack",
    "input": "",
    "placeholder": "italic ansibrightblack",
    # The lines above and below the input and the "> " prompt.
    "input-rule": "ansibrightblack",
    "prompt": "bold ansicyan",
    # The slash menu under the input box: the selected row stands out
    # (bold also without color).
    "menu": "ansibrightblack",
    "menu-selected": "bold ansicyan",
    # Mouse selection of the chat pane (reverse also without color).
    "selected": "reverse",
}

# One line of at most 80 columns (the width of the full banner).
TUI_TIPS = "/help, Esc or Ctrl-C cancels, Ctrl-D twice exits, PgUp/PgDn scrolls, drag copies"
# The start of the status bar right after a mouse selection was copied (or
# could not be), for NOTICE_S seconds.
COPIED_NOTICE = "copied {count} characters"
COPY_TOO_LARGE_NOTICE = "selection too large to copy, use /copy FILE.md"
COPY_FAILED_NOTICE = "copy failed, use /copy FILE.md"
NOTICE_S = 3.0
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


def menu_text(text: str, selected: int) -> Optional[str]:
    """Tab/Enter on the slash menu: the selected command, or None (no menu).

    Only while the input is a ``/`` word with at least one matching
    command (:func:`~ostack_agent.tui.input.menu_choice`); any other input
    gives None and is used as typed.
    """
    if slash_menu(text, DEFAULT_COLUMNS) is None:
        return None
    return menu_choice(text, selected)


def menu_enter(text: str, selected: int, moved: bool) -> Tuple[Optional[str], bool]:
    """Enter on the slash menu: ``(command, run)``; ``(None, True)`` without a menu.

    The selected command runs when it is the only candidate or the
    selection was moved with Up/Down; with several candidates and an
    untouched selection (``/e``) it is only put in the input (``run``
    False), so Enter never runs a command that was not chosen.
    """
    chosen = menu_text(text, selected)
    if chosen is None:
        return None, True
    if moved is True or len(slash_completions(text)) == 1:
        return chosen, True
    return chosen, False


def toggle_action(controller: ChatController) -> Action:
    """Ctrl-T: expand or collapse the last tool block."""
    controller.toggle_last_tool()
    return Action()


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


def copy_notice(text: str, write: Optional[Callable[[str], None]]) -> str:
    """Copy ``text`` (a mouse selection) through ``write``; the status notice.

    ``write`` is the ``/copy`` writer (:func:`clipboard_writer`); it gets
    the one OSC 52 sequence of
    :func:`~ostack_agent.tui.clipboard.osc52_sequence`. Too large:
    :data:`COPY_TOO_LARGE_NOTICE`, nothing written; no writer or a failing
    one: :data:`COPY_FAILED_NOTICE`. Never raises.
    """
    try:
        sequence = osc52_sequence(text)
    except Exception:  # not a str: nothing to copy
        return COPY_FAILED_NOTICE
    if sequence is None:
        return COPY_TOO_LARGE_NOTICE if text else COPY_FAILED_NOTICE
    if write is None:
        return COPY_FAILED_NOTICE
    try:
        write(sequence)
    except Exception:  # a broken output must never break the screen
        return COPY_FAILED_NOTICE
    return COPIED_NOTICE.format(count=len(text))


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
    first when given, then ``lines`` (a question line, :data:`STYLE_USER`,
    starts with :data:`INPUT_PROMPT` styled :data:`STYLE_PROMPT`, or
    :data:`INPUT_INDENT` when it follows another question line; the row
    count stays the same); with ``last_row`` only these rows up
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
    previous = None
    for index, (style, text) in enumerate(rows):
        if index:
            out.append((STYLE_PLAIN, "\n"))
        if style == STYLE_USER:
            # A question reads like the input it was typed in: "> " on its
            # first line, the indent on the next ones.
            prefix = INPUT_INDENT if previous == STYLE_USER else INPUT_PROMPT
            out.append((STYLE_PROMPT, prefix))
        out.append((style, text.translate(_LINE_BREAKS)))
        previous = style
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


def status_bar_text(controller: Any, status_text: str, notice: Optional[str] = None) -> str:
    """The status bar: ``status_text``, then the last-turn statistics once known.

    With a ``notice`` (a non-empty str: the copy notice of a mouse
    selection) the line starts with it + :data:`STATUS_STATS_SEPARATOR`
    (first, so the cut never hides it), flattened to one line and cut to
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
    if not isinstance(notice, str) or not notice:
        return text
    line = f"{notice}{STATUS_STATS_SEPARATOR}{text}"
    return line.translate(_LINE_BREAKS)[:MAX_LINE_CHARS]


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
    inline: bool = False,
) -> Any:
    """Build the full-screen ``Application`` (needs ``prompt_toolkit``).

    The full-screen chat (the default of :func:`run_app`) always captures
    the mouse: wheel scroll and drag selection of the chat pane (see the
    module text). With ``inline`` (R5-6, ``OSTACK_AGENT_TUI=inline``) it is the inline
    chat instead: no alternate screen and no mouse capture, so the terminal
    scrolls and selects text itself. The banner, then every finished part of
    the conversation, is printed once above the application into the
    terminal's scrollback (:class:`~ostack_agent.tui.inline.Transcript`,
    after a render, only while no turn runs, through ``run_in_terminal``);
    the application only draws the lines of the running turn not printed
    yet (their last screen rows, :func:`~ostack_agent.tui.inline.live_tail`),
    the progress line, the input box, the slash menu and the status line,
    and erases them on exit. The scroll keys are not bound (Home/End
    move the cursor of the input); :func:`run_app` prints what is left after
    the turn ended. Every other key works as in the full-screen chat.

    ``environ`` (default: the process environment) only decides
    :func:`style_rules` (``NO_COLOR``); ``scroll`` (default: a new
    :class:`~ostack_agent.tui.scroll.ChatScroll`) is the scroll state of
    the chat pane. ``credential`` (None: no such line) is the banner line
    shown right after the status text; anything but None or a string is a
    ``TypeError`` before the application is built.
    """
    if credential is not None and not isinstance(credential, str):
        raise TypeError(NOT_TEXT.format(name="credential"))
    from prompt_toolkit.application import Application, run_in_terminal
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
    selection = TextSelection()
    # The copy notice of the status bar and when it goes away (monotonic).
    notice: Dict[str, Any] = {"text": None, "until": 0.0}
    state: Dict[str, Any] = {
        # The plain fragments of the last render (the text a selection copies).
        "fragments": [],
        # The conversation rows (banner included, no cut) of the last render.
        "total": 0,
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

    def pane_budget() -> int:
        # The rows the chat pane can get: the screen less the input box, the
        # slash menu and the status bar (exact even before the pane grew to
        # it); the last rendered height when the screen size is unknown.
        try:
            rows = holder[0].output.get_size().rows
            if isinstance(rows, bool) or not isinstance(rows, int) or rows < 1:
                raise ValueError(rows)
        except Exception:  # no application yet or a broken output
            return pane_rows(chat_window[0] if chat_window else None)
        menu_height = len(menu_rows() or [])
        return max(rows - FIXED_ROWS - input_rows(buffer.text) - menu_height, 1)

    def chat_text() -> List[Tuple[str, str]]:
        lines = controller.lines()
        columns = output_columns(holder[0].output) if holder else DEFAULT_COLUMNS
        banner = banner_lines(__version__, status_text(), columns, TUI_TIPS, credential)
        progress = progress_text(controller, columns)
        total = chat_rows(lines, banner)
        free = pane_budget()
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
        # Every empty line gets one space: the UI library maps a mouse
        # position only onto drawn characters (an empty line would be
        # reported as row 0, column 0).
        fragments = pad_empty_lines(chat_fragments(lines, banner, progress, marker, last_row))
        state["fragments"] = fragments
        # /clear or a collapsed tool block (fewer rows than before): the rows
        # under a selection changed, so it is gone. Scrolling up never drops it.
        if total < state["total"]:
            selection.clear()
        state["total"] = total
        return highlight(fragments, selection.span)

    def chat_cursor() -> Point:
        # The cursor on the last shown line keeps that line at the bottom of
        # the pane (rows below the scroll position are not given at all); at
        # the top page it is on the first line so row 0 is always shown.
        if state["top"]:
            return Point(x=0, y=0)
        return Point(x=0, y=max(state["rows"] - 1, 0))

    def copy_selection(span: Any) -> None:
        text = selected_text(state["fragments"], span)
        if not text:
            return
        notice["text"] = copy_notice(text, clipboard_writer(holder[0].output) if holder else None)
        notice["until"] = time.monotonic() + NOTICE_S

    def current_notice() -> Optional[str]:
        if notice["text"] is not None and time.monotonic() >= notice["until"]:
            notice["text"] = None
        return notice["text"]

    class ChatControl(FormattedTextControl):  # type: ignore[misc]
        """The chat pane: wheel scroll, a click on the marker, drag selection."""

        def mouse_handler(self, mouse_event: Any) -> Any:
            # position is (character, line) of the content (the Window maps
            # the screen cell of a wrapped line back to it).
            position = mouse_event.position
            event = selection_event(mouse_event.event_type, getattr(mouse_event, "button", None))
            if event == SELECT_START:
                selection.start(position)
                return None
            if event == SELECT_EXTEND:
                selection.extend(position)
                return None
            if event == SELECT_END and selection.dragging:
                span = selection.end(position)
                if span is not None:
                    copy_selection(span)
                    return None
            on_marker = state["marker"] is not None and position.y == state["marker"]
            action = chat_mouse_action(mouse_event.event_type, on_marker)
            if not apply_mouse_action(scroll, action):
                return NotImplemented
            return None  # handled: redraw

    # Only as high as its lines: the input box follows the conversation
    # (the empty filler at the bottom takes the rest) until the screen is
    # full, then the pane takes every free row and scrolls as before.
    chat = Window(
        ChatControl(chat_text, focusable=False, get_cursor_position=chat_cursor),
        wrap_lines=True,
        always_hide_cursor=True,
        dont_extend_height=True,
    )
    chat_window.append(chat)
    status_bar = Window(
        FormattedTextControl(
            lambda: [(STYLE_STATUS, status_bar_text(controller, status_text(), current_notice()))],
            focusable=False,
        ),
        height=1,
        style=STYLE_STATUS,
    )
    transcript = Transcript()
    printed = {"banner": False}

    def screen_rows() -> int:
        try:
            rows = holder[0].output.get_size().rows
        except Exception:  # no application yet or a broken output
            return PAGE_ROWS_FALLBACK
        if isinstance(rows, bool) or not isinstance(rows, int) or rows < 1:
            return PAGE_ROWS_FALLBACK
        return rows

    def live_fragments() -> List[Tuple[str, str]]:
        # The running turn's lines not printed yet, cut to the free rows.
        columns = output_columns(holder[0].output) if holder else DEFAULT_COLUMNS
        progress = progress_text(controller, columns)
        free = screen_rows() - FIXED_ROWS - input_rows(buffer.text) - len(menu_rows() or [])
        free -= 2 if progress is not None else 1
        lines = live_tail(transcript.live(controller.lines()), columns, max(free, 1))
        return chat_fragments(lines, (), progress)

    def printable(lines: List[Tuple[str, str]], banner: Sequence[str] = ()) -> Any:
        from prompt_toolkit.formatted_text import FormattedText

        fragments = chat_fragments(lines, banner)
        return FormattedText(fragments + [(STYLE_PLAIN, "\n")]) if fragments else None

    def print_pending() -> None:
        # After a render, in the event loop: print the banner once, then the
        # finished lines (never while a turn runs: its lines may still change).
        if not holder:
            return
        application = holder[0]
        if application.is_done:
            return  # the exit redraw: print_rest prints what is left
        banner: Sequence[str] = ()
        if not printed["banner"]:
            printed["banner"] = True
            columns = output_columns(application.output)
            banner = banner_lines(__version__, status_text(), columns, INLINE_TIPS, credential)
        lines: List[Tuple[str, str]] = []
        if not controller.busy:  # busy first: lines read after it are final
            lines = transcript.commit(controller.lines())
        text = printable(lines, banner)
        if text is not None:
            run_in_terminal(lambda: application.print_text(text))

    def print_rest() -> None:
        # After the application ended (the turn already finished): what is
        # left, straight to the output.
        from prompt_toolkit.shortcuts import print_formatted_text

        if not holder or controller.busy:
            return
        text = printable(transcript.commit(controller.lines()))
        if text is not None:
            application = holder[0]
            print_formatted_text(text, style=application.style, output=application.output)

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
        get_line_prefix=lambda line, wrap: [
            (STYLE_PROMPT, INPUT_PROMPT if line == 0 and not wrap else INPUT_INDENT)
        ],
    )

    # index: the selected row; moved: Up/Down moved it; browsing: the input
    # shows a history entry (Up/Down then keep walking the history).
    menu_state: Dict[str, Any] = {"index": 0, "moved": False, "browsing": False}

    def _menu_reset(_buffer: Any) -> None:
        menu_state["index"] = 0
        menu_state["moved"] = False
        menu_state["browsing"] = False

    buffer.on_text_changed += _menu_reset

    def menu_rows() -> Optional[List[Tuple[bool, str]]]:
        columns = output_columns(holder[0].output) if holder else DEFAULT_COLUMNS
        return slash_menu(buffer.text, columns, menu_state["index"])

    def menu_fragments() -> List[Tuple[str, str]]:
        out: List[Tuple[str, str]] = []
        for index, (chosen, line) in enumerate(menu_rows() or []):
            if index:
                out.append((STYLE_PLAIN, "\n"))
            out.append((STYLE_MENU_SELECTED if chosen else STYLE_MENU, line))
        return out

    menu_open = Condition(lambda: menu_rows() is not None)
    menu_choosing = Condition(
        lambda: (
            not menu_state["browsing"] and menu_text(buffer.text, menu_state["index"]) is not None
        )
    )
    # Shown only while the input is a "/" word; built from fixed text only.
    menu = ConditionalContainer(
        Window(
            FormattedTextControl(menu_fragments, focusable=False),
            height=lambda: Dimension.exact(max(len(menu_rows() or []), 1)),
            style=STYLE_MENU,
        ),
        filter=menu_open,
    )

    def rule() -> Any:
        return Window(char=INPUT_RULE_CHAR, height=1, style=STYLE_INPUT_RULE)

    bindings = KeyBindings()

    def apply(event: Any, action: Action) -> None:
        if action.clear_input:
            buffer.reset()
        if action.exit_code is not None:
            event.app.exit(result=action.exit_code)

    @bindings.add("enter", eager=True)
    def _enter(event: Any) -> None:
        chosen, run = menu_enter(buffer.text, menu_state["index"], menu_state["moved"])
        if not run and chosen is not None:
            show(chosen)  # several candidates, none chosen: complete only
            return
        text = buffer.text if chosen is None else chosen
        buffer.reset()  # cleared even if submit raises
        action = enter_action(controller, text, history)
        scroll_after_enter(scroll, text)
        apply(event, action)

    @bindings.add("escape", "enter")
    def _newline(event: Any) -> None:
        buffer.insert_text("\n")

    def show(text: str) -> None:
        buffer.document = Document(text, cursor_position=len(text))

    def show_history(text: str) -> None:
        show(text)
        # After the reset of the text change: Up/Down keep walking the
        # history even when the entry is a slash command.
        menu_state["browsing"] = True

    @bindings.add("up", filter=menu_choosing)
    def _menu_up(event: Any) -> None:
        menu_state["index"] = menu_move(buffer.text, menu_state["index"], -1)
        menu_state["moved"] = True

    @bindings.add("down", filter=menu_choosing)
    def _menu_down(event: Any) -> None:
        menu_state["index"] = menu_move(buffer.text, menu_state["index"], 1)
        menu_state["moved"] = True

    @bindings.add("up", filter=~menu_choosing)
    def _up(event: Any) -> None:
        if buffer.document.cursor_position_row > 0:
            buffer.cursor_up()
            return
        text = history.previous(buffer.text)
        if text is not None:
            show_history(text)

    @bindings.add("down", filter=~menu_choosing)
    def _down(event: Any) -> None:
        if buffer.document.cursor_position_row < buffer.document.line_count - 1:
            buffer.cursor_down()
            return
        text = history.following()
        if text is not None:
            show_history(text)

    full = Condition(lambda: not inline)

    # Scroll of the chat pane. Up/Down without Shift stay the input keys.
    @bindings.add("pageup", filter=full)
    def _page_up(event: Any) -> None:
        scroll.page_up(state["page"])

    @bindings.add("pagedown", filter=full)
    def _page_down(event: Any) -> None:
        scroll.page_down(state["page"])

    @bindings.add("s-up", filter=full)
    def _line_up(event: Any) -> None:
        scroll.line_up()

    @bindings.add("s-down", filter=full)
    def _line_down(event: Any) -> None:
        scroll.line_down()

    # Home/End scroll only on an empty input; else the default bindings
    # move the cursor of the input as before.
    input_empty = Condition(lambda: buffer.text == "") & full

    @bindings.add("home", filter=input_empty)
    def _top(event: Any) -> None:
        scroll.top()

    @bindings.add("end", filter=input_empty)
    def _bottom(event: Any) -> None:
        scroll.bottom()

    @bindings.add("tab")
    def _complete(event: Any) -> None:
        text = menu_text(buffer.text, menu_state["index"])
        if text is not None:
            show(text)

    @bindings.add("c-c", eager=True)
    @bindings.add(Keys.SIGINT, eager=True)
    def _interrupt(event: Any) -> None:
        apply(event, interrupt_action(controller))

    # Not eager: an ``escape`` sequence (Alt+Enter) can still be bound later.
    @bindings.add("escape")
    def _escape(event: Any) -> None:
        if menu_open():
            buffer.reset()  # closes the slash menu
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

    if inline:
        live = Window(
            FormattedTextControl(live_fragments, focusable=False),
            wrap_lines=True,
            always_hide_cursor=True,
            dont_extend_height=True,
        )
        body = [live, rule(), input_line, rule(), menu, status_bar]
    else:
        body = [chat, rule(), input_line, rule(), menu, status_bar, Window()]
    app = Application(
        layout=Layout(HSplit(body), focused_element=input_line),
        key_bindings=bindings,
        style=Style.from_dict(style_rules(_process_environ if environ is None else environ)),
        full_screen=not inline,
        mouse_support=not inline,
        erase_when_done=inline,
        refresh_interval=REFRESH_INTERVAL_S,
        input=input,
        output=output,
    )
    if inline:
        app.after_render += lambda _sender: print_pending()
        # Called by run_app once the application ended.
        app.ostack_print_rest = print_rest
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
    inline: Optional[bool] = None,
) -> int:
    """Run the application; the exit code (0 or 130).

    ``credential`` is the banner line of :func:`build_application`.
    ``inline`` None (the default) is the full-screen chat unless the
    environment (``environ``, default the process environment) asks for the
    inline one (:func:`~ostack_agent.tui.inline.chat_mode`). On every exit path the
    active turn is cancelled and waited for (bounded by
    :data:`EXIT_WAIT_S`), the inline chat prints what is left of the
    conversation and the redraw callback is removed.
    """
    if inline is None:
        env = _process_environ if environ is None else environ
        inline = chat_mode(env) == CHAT_MODE_INLINE
    app = build_application(
        controller,
        status,
        input=input,
        output=output,
        environ=environ,
        credential=credential,
        inline=inline,
    )
    try:
        result = app.run()
    except KeyboardInterrupt:
        result = EXIT_INTERRUPTED
    finally:
        finish(controller)
        try:
            rest = getattr(app, "ostack_print_rest", None)
            if rest is not None:
                rest()
        except Exception:  # noqa: S110  # nosec B110  # a broken output must not hide the exit code
            pass
        controller.set_on_change(None)
        controller.set_clipboard_writer(None)
    if isinstance(result, int) and not isinstance(result, bool):
        return result
    return EXIT_OK
