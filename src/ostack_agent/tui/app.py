"""Full-screen ``ostack-agent`` chat on top of :class:`ChatController`.

The only module of the package that imports ``prompt_toolkit`` (optional
extra ``[tui]``), and only inside functions: importing this module never
needs it, and :func:`tui_available` tells whether it can be used.

Screen: the chat pane (the launch banner of
:func:`ostack_agent.tui.banner.banner_lines` for the width of the output at
each redraw, with :data:`TUI_TIPS` and the status text, then an empty line,
then the lines of :meth:`ChatController.lines`; each line a plain text
fragment with a fixed style per ``class:*``, never parsed as HTML or ANSI,
following the bottom line; ``/clear`` keeps the banner; while a turn runs
the pane ends with one progress line styled :data:`STYLE_PROGRESS`:
:func:`ostack_agent.tui.progress.progress_line` of
:meth:`ChatController.progress`, spinner frame, elapsed time and phase, cut
to the width), one status bar
line and the input window (one row per line, at most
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
- Tab: completes a slash command (:func:`complete_action`);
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
- Ctrl-T: expands or collapses the last tool block.

Every change of the view (also from the turn thread) asks for a redraw
with ``Application.invalidate``; the application also redraws every
:data:`REFRESH_INTERVAL_S` seconds so the spinner and the elapsed time move
without any event. No child process, no network access, no
file access.
"""

from dataclasses import dataclass
from os import environ as _process_environ
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from ostack_agent import __version__
from ostack_agent.agent_app import MAX_LINE_CHARS
from ostack_agent.tui.banner import DEFAULT_COLUMNS, banner_lines
from ostack_agent.tui.controller import RESULT_EXIT, ChatController
from ostack_agent.tui.input import INPUT_PLACEHOLDER, InputHistory, input_rows, tab_completion
from ostack_agent.tui.progress import progress_line
from ostack_agent.tui.view import (
    ANSWER_STYLES,
    STYLE_NOTE,
    STYLE_TOOL,
    STYLE_TOOL_BODY,
    STYLE_TOOL_DENIED,
    STYLE_TOOL_FAILED,
    STYLE_USER,
    LastTurn,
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
    "status": "reverse",
    "input": "",
    "placeholder": "italic ansibrightblack",
}

TUI_TIPS = "/help for commands, Esc or Ctrl-C cancels a turn, Ctrl-D twice exits"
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
) -> List[Tuple[str, str]]:
    """Plain ``(style, text)`` fragments of the chat pane, one line each.

    ``banner`` lines (styled :data:`STYLE_BANNER`) and one empty line come
    first when given; a ``progress`` line (styled :data:`STYLE_PROGRESS`)
    comes last when it is not None; :func:`chat_rows` counts the lines.
    """
    rows: List[Tuple[str, str]] = [(STYLE_BANNER, str(text)) for text in banner]
    if rows:
        rows.append((STYLE_PLAIN, ""))
    for style, text in lines:
        rows.append((style if style in _KNOWN_STYLES else STYLE_PLAIN, str(text)))
    if progress is not None:
        rows.append((STYLE_PROGRESS, str(progress)))
    out: List[Tuple[str, str]] = []
    for index, (style, text) in enumerate(rows):
        if index:
            out.append((STYLE_PLAIN, "\n"))
        out.append((style, text.translate(_LINE_BREAKS)))
    return out


def chat_rows(
    lines: List[Tuple[str, str]], banner: Sequence[str] = (), progress: Optional[str] = None
) -> int:
    """Number of lines :func:`chat_fragments` shows (banner, empty line, progress)."""
    return len(lines) + (len(banner) + 1 if banner else 0) + (1 if progress is not None else 0)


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


def status_bar_text(controller: Any, status_text: str) -> str:
    """The status bar: ``status_text``, then the last-turn statistics once known.

    Before any finished turn (or after ``/clear``) this is ``status_text``
    unchanged. Otherwise ``status_text`` + :data:`STATUS_STATS_SEPARATOR` +
    :func:`~ostack_agent.tui.view.turn_stats` of
    ``controller.last_turn``, flattened to one line and cut to
    :data:`~ostack_agent.agent_app.MAX_LINE_CHARS`. Never raises: a missing
    or failing ``last_turn``, a value that is not a
    :class:`~ostack_agent.tui.view.LastTurn` or no statistics give
    ``status_text``.
    """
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
) -> Any:
    """Build the full-screen ``Application`` (needs ``prompt_toolkit``).

    ``environ`` (default: the process environment) only decides
    :func:`style_rules` (``NO_COLOR``).
    """
    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.document import Document
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import Dimension, HSplit, Layout, Window
    from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
    from prompt_toolkit.layout.processors import AfterInput, ConditionalProcessor
    from prompt_toolkit.styles import Style

    status_text = status_source(status)
    state = {"rows": 0}
    holder: List[Any] = []

    def chat_text() -> List[Tuple[str, str]]:
        lines = controller.lines()
        columns = output_columns(holder[0].output) if holder else DEFAULT_COLUMNS
        banner = banner_lines(__version__, status_text(), columns, TUI_TIPS)
        progress = progress_text(controller, columns)
        state["rows"] = chat_rows(lines, banner, progress)
        return chat_fragments(lines, banner, progress)

    def chat_cursor() -> Point:
        # The cursor on the last line keeps the pane scrolled to the bottom.
        return Point(x=0, y=max(state["rows"] - 1, 0))

    chat = Window(
        FormattedTextControl(chat_text, focusable=False, get_cursor_position=chat_cursor),
        wrap_lines=True,
        always_hide_cursor=True,
    )
    status_bar = Window(
        FormattedTextControl(
            lambda: [(STYLE_STATUS, status_bar_text(controller, status_text()))],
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
        apply(event, enter_action(controller, text, history))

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

    app = Application(
        layout=Layout(HSplit([chat, status_bar, input_line]), focused_element=input_line),
        key_bindings=bindings,
        style=Style.from_dict(style_rules(_process_environ if environ is None else environ)),
        full_screen=True,
        mouse_support=False,
        refresh_interval=REFRESH_INTERVAL_S,
        input=input,
        output=output,
    )
    # Runs after every key press (also typed text): any key but a confirming
    # Ctrl-D disarms the exit confirmation.
    app.key_processor.after_key_press += lambda _sender: confirm.key_done()
    holder.append(app)
    controller.set_on_change(app.invalidate)
    return app


def run_app(
    controller: ChatController,
    status: Status,
    *,
    input: Any = None,  # noqa: A002  # prompt_toolkit's own parameter name
    output: Any = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    """Run the application; the exit code (0 or 130).

    On every exit path the active turn is cancelled and waited for
    (bounded by :data:`EXIT_WAIT_S`) and the redraw callback is removed.
    """
    app = build_application(controller, status, input=input, output=output, environ=environ)
    try:
        result = app.run()
    except KeyboardInterrupt:
        result = EXIT_INTERRUPTED
    finally:
        finish(controller)
        controller.set_on_change(None)
    if isinstance(result, int) and not isinstance(result, bool):
        return result
    return EXIT_OK
