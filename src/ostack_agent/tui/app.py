"""Full-screen ``ostack-agent`` chat on top of :class:`ChatController`.

The only module of the package that imports ``prompt_toolkit`` (optional
extra ``[tui]``), and only inside functions: importing this module never
needs it, and :func:`tui_available` tells whether it can be used.

Screen: the chat pane (the lines of :meth:`ChatController.lines`, each one
a plain text fragment with a fixed style per ``class:*``, never parsed as
HTML or ANSI, following the bottom line), one status bar line and one input
line. The status is a string (shown as is) or a callable without arguments
evaluated at every redraw (:func:`status_source`: line breaks flattened; when
it raises, the last text it gave, ``-`` before any, never a traceback).

Keys (the pure ``*_action`` functions below, testable without
``prompt_toolkit``):

- Enter: :meth:`ChatController.submit`; ``/exit``/``/quit`` cancel the
  active turn, wait for it (bounded) and exit 0; the input is always
  cleared;
- Ctrl-C: cancels the running turn (the application stays open); when idle
  exits 130, like Ctrl-C at the prompt of the line-based chat;
- Ctrl-D on an empty input: exits 0 like EOF (an active turn is cancelled
  and waited for first); otherwise deletes the character under the cursor;
- Ctrl-T: expands or collapses the last tool block.

Every change of the view (also from the turn thread) asks for a redraw
with ``Application.invalidate``. No child process, no network access, no
file access.
"""

from dataclasses import dataclass
from typing import Any, Callable, List, Optional, Tuple, Union

from ostack_agent.tui.controller import RESULT_EXIT, ChatController
from ostack_agent.tui.view import (
    STYLE_ANSWER,
    STYLE_NOTE,
    STYLE_TOOL,
    STYLE_TOOL_BODY,
    STYLE_TOOL_STATUS,
    STYLE_USER,
)

EXIT_OK = 0
EXIT_INTERRUPTED = 130
# Bounded wait for a cancelled turn when the application exits.
EXIT_WAIT_S = 10.0

STYLE_STATUS = "class:status"
STYLE_INPUT = "class:input"
STYLE_PLAIN = ""

# Fixed style per view class; anything else is shown unstyled.
_KNOWN_STYLES = frozenset(
    (STYLE_USER, STYLE_ANSWER, STYLE_TOOL, STYLE_TOOL_STATUS, STYLE_TOOL_BODY, STYLE_NOTE)
)
STYLE_RULES = {
    "user": "bold",
    "answer": "",
    "tool": "ansicyan",
    "tool-status": "ansiyellow",
    "tool-body": "ansibrightblack",
    "note": "italic ansibrightblack",
    "status": "reverse",
    "input": "",
}

_LINE_BREAKS = str.maketrans({"\n": " ", "\r": " "})
# Status bar text before a callable status has ever succeeded.
STATUS_UNKNOWN = "-"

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


def enter_action(controller: ChatController, text: str) -> Action:
    """Enter: submit the input line; the input is always cleared."""
    if controller.submit(text) == RESULT_EXIT:
        finish(controller)
        return Action(exit_code=EXIT_OK, clear_input=True)
    return Action(clear_input=True)


def interrupt_action(controller: ChatController) -> Action:
    """Ctrl-C: cancel the running turn, or exit 130 when idle."""
    if controller.cancel():
        return Action()
    return Action(exit_code=EXIT_INTERRUPTED)


def eof_action(controller: ChatController, text: str) -> Optional[Action]:
    """Ctrl-D: exit 0 on an empty input (turn cancelled first); else None."""
    if text:
        return None
    finish(controller)
    return Action(exit_code=EXIT_OK)


def toggle_action(controller: ChatController) -> Action:
    """Ctrl-T: expand or collapse the last tool block."""
    controller.toggle_last_tool()
    return Action()


def chat_fragments(lines: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Plain ``(style, text)`` fragments of the chat pane, one line each."""
    out: List[Tuple[str, str]] = []
    for index, (style, text) in enumerate(lines):
        if index:
            out.append((STYLE_PLAIN, "\n"))
        shown = style if style in _KNOWN_STYLES else STYLE_PLAIN
        out.append((shown, str(text).translate(_LINE_BREAKS)))
    return out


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


# -- prompt_toolkit application -------------------------------------------------


def build_application(
    controller: ChatController,
    status: Status,
    *,
    input: Any = None,  # noqa: A002  # prompt_toolkit's own parameter name
    output: Any = None,
) -> Any:
    """Build the full-screen ``Application`` (needs ``prompt_toolkit``)."""
    from prompt_toolkit.application import Application
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.layout import HSplit, Layout, Window
    from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
    from prompt_toolkit.styles import Style

    status_text = status_source(status)
    state = {"rows": 0}

    def chat_text() -> List[Tuple[str, str]]:
        lines = controller.lines()
        state["rows"] = len(lines)
        return chat_fragments(lines)

    def chat_cursor() -> Point:
        # The cursor on the last line keeps the pane scrolled to the bottom.
        return Point(x=0, y=max(state["rows"] - 1, 0))

    chat = Window(
        FormattedTextControl(chat_text, focusable=False, get_cursor_position=chat_cursor),
        wrap_lines=True,
        always_hide_cursor=True,
    )
    status_bar = Window(
        FormattedTextControl(lambda: [(STYLE_STATUS, status_text())], focusable=False),
        height=1,
        style=STYLE_STATUS,
    )
    buffer = Buffer(multiline=False)
    input_line = Window(BufferControl(buffer=buffer), height=1, style=STYLE_INPUT)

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
        apply(event, enter_action(controller, text))

    @bindings.add("c-c", eager=True)
    @bindings.add(Keys.SIGINT, eager=True)
    def _interrupt(event: Any) -> None:
        apply(event, interrupt_action(controller))

    @bindings.add("c-d", eager=True)
    def _eof(event: Any) -> None:
        action = eof_action(controller, buffer.text)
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
        style=Style.from_dict(STYLE_RULES),
        full_screen=True,
        mouse_support=False,
        input=input,
        output=output,
    )
    controller.set_on_change(app.invalidate)
    return app


def run_app(
    controller: ChatController,
    status: Status,
    *,
    input: Any = None,  # noqa: A002  # prompt_toolkit's own parameter name
    output: Any = None,
) -> int:
    """Run the application; the exit code (0 or 130).

    On every exit path the active turn is cancelled and waited for
    (bounded by :data:`EXIT_WAIT_S`) and the redraw callback is removed.
    """
    app = build_application(controller, status, input=input, output=output)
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
