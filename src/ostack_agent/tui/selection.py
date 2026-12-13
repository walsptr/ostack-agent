"""Mouse text selection of the full-screen chat pane (R5-7, like Claude Code).

The full-screen chat keeps the terminal's mouse capture on (the wheel
scrolls the pane), so the terminal cannot select text itself. Instead the
pane does it, like Claude Code: a left-button drag over the conversation
selects (:class:`TextSelection`, positions are ``(row, column)`` of the
pane's content: the logical line and the character index in it), the
selection is drawn reversed (:func:`highlight`) and, when the button is
released, :func:`selected_text` is copied to the clipboard by the
application (OSC 52, :func:`~ostack_agent.tui.clipboard.osc52_sequence`).

:func:`selection_event` maps a mouse event of the UI library to one of
:data:`SELECTION_EVENTS`.

Pure module: no I/O, no threads, no UI library, standard library only.
Nothing here raises for a malformed argument (see each function).
"""

from typing import Any, List, Optional, Tuple

# The style class of selected text (drawn reversed).
STYLE_SELECTED = "class:selected"

# Events of the selection (see selection_event).
SELECT_START = "start"
SELECT_EXTEND = "extend"
SELECT_END = "end"
SELECTION_EVENTS = (SELECT_START, SELECT_EXTEND, SELECT_END)

# Names of the event types and of the left button (the values of the
# MouseEventType and MouseButton enums of the UI library).
_EVENT_DOWN = "MOUSE_DOWN"
_EVENT_MOVE = "MOUSE_MOVE"
_EVENT_UP = "MOUSE_UP"
_BUTTON_LEFT = "LEFT"

Position = Tuple[int, int]
Span = Tuple[Position, Position]


def _name(value: Any) -> Optional[str]:
    """The ``value`` of an enum member (or the value itself) when it is a str."""
    try:
        value = getattr(value, "value", value)
    except Exception:  # a broken attribute is no known name
        return None
    return value if isinstance(value, str) else None


def _position(value: Any) -> Optional[Position]:
    """``(row, column)`` of a point-like value; None when invalid.

    A value with ``.y``/``.x`` (the UI library's ``Point``, itself a
    ``(x, y)`` tuple) is read by name first; else a ``(row, column)`` pair.
    """
    try:
        if hasattr(value, "x") and hasattr(value, "y"):
            row, column = value.y, value.x
        else:
            row, column = value
    except Exception:  # not a point
        return None
    for number in (row, column):
        if not isinstance(number, int) or isinstance(number, bool) or number < 0:
            return None
    return (row, column)


def selection_event(event_type: Any, button: Any) -> Optional[str]:
    """The selection event of one mouse event of the pane; None when it is none.

    Left button down: :data:`SELECT_START`; a move with the left button
    held (a drag): :data:`SELECT_EXTEND`; any button up (some terminals
    report no button on release): :data:`SELECT_END`. Everything else (the
    wheel, other buttons, a move without a button) is None. Never raises.
    """
    name = _name(event_type)
    if name == _EVENT_UP:
        return SELECT_END
    if _name(button) != _BUTTON_LEFT:
        return None
    if name == _EVENT_DOWN:
        return SELECT_START
    if name == _EVENT_MOVE:
        return SELECT_EXTEND
    return None


class TextSelection:
    """The selection state: an anchor (where the drag started) and a head.

    Changed only from the UI's event loop (no lock). :attr:`span` is None
    while nothing is selected (no drag yet, or a plain click).
    """

    def __init__(self) -> None:
        self.clear()

    def clear(self) -> None:
        """Nothing selected, no drag."""
        self._anchor: Optional[Position] = None
        self._head: Optional[Position] = None
        self._dragging = False

    @property
    def dragging(self) -> bool:
        """True between the button press and its release."""
        return self._dragging

    def start(self, position: Any) -> None:
        """Button down at ``position``: a new drag (the old selection is gone)."""
        point = _position(position)
        self.clear()
        if point is not None:
            self._anchor = point
            self._head = point
            self._dragging = True

    def extend(self, position: Any) -> None:
        """Drag to ``position`` (ignored without a drag or for an invalid position)."""
        point = _position(position)
        if self._dragging and point is not None:
            self._head = point

    def end(self, position: Any = None) -> Optional[Span]:
        """Button up (at ``position`` when valid): the drag ends; the span (None: a click)."""
        if not self._dragging:
            return None
        self.extend(position)
        self._dragging = False
        span = self.span
        if span is None:
            self.clear()
        return span

    @property
    def span(self) -> Optional[Span]:
        """``(first, last)`` in reading order, both included; None when empty."""
        if self._anchor is None or self._head is None or self._anchor == self._head:
            return None
        return (min(self._anchor, self._head), max(self._anchor, self._head))


def _lines(fragments: Any) -> List[List[Tuple[str, str]]]:
    """``(style, text)`` fragments split into lines (at every ``\\n``)."""
    lines: List[List[Tuple[str, str]]] = [[]]
    for fragment in fragments:
        style, text = str(fragment[0]), str(fragment[1])
        parts = text.split("\n")
        for index, part in enumerate(parts):
            if index:
                lines.append([])
            if part:
                lines[-1].append((style, part))
    return lines


def _valid(span: Any) -> Optional[Span]:
    try:
        first, last = _position(span[0]), _position(span[1])
    except Exception:  # not a pair
        return None
    if first is None or last is None or first > last:
        return None
    return (first, last)


def _cut(row: int, span: Span, length: int) -> Tuple[int, int]:
    """The selected ``[begin, end)`` character range of line ``row``."""
    (first_row, first_col), (last_row, last_col) = span
    begin = first_col if row == first_row else 0
    end = last_col + 1 if row == last_row else length
    return min(begin, length), min(max(end, 0), length)


def pad_empty_lines(fragments: Any) -> List[Tuple[str, str]]:
    """``fragments`` with one space on every empty line.

    The UI library maps a mouse position only onto a drawn character, so a
    press on an empty line would be reported at row 0, column 0. The space
    is never copied (:func:`selected_text` removes trailing spaces).
    """
    out: List[Tuple[str, str]] = []
    for row, line in enumerate(_lines(fragments)):
        if row:
            out.append(("", "\n"))
        out.extend(line if line else [("", " ")])
    return out


def highlight(fragments: Any, span: Any, style: str = STYLE_SELECTED) -> List[Tuple[str, str]]:
    """``fragments`` with the characters of ``span`` styled ``style`` added.

    The text is the same, only the selected characters get ``style``
    appended to their style (use :func:`pad_empty_lines` first so an empty
    line shows). An invalid ``span`` (None, unordered,
    negative) gives the fragments unchanged (as a list).
    """
    fragments = list(fragments)
    span = _valid(span)
    if span is None:
        return fragments
    out: List[Tuple[str, str]] = []
    for row, line in enumerate(_lines(fragments)):
        if row:
            out.append(("", "\n"))
        inside = span[0][0] <= row <= span[1][0]
        if not inside:
            out.extend(line)
            continue
        length = sum(len(text) for _style, text in line)
        begin, end = _cut(row, span, length)
        column = 0
        for frag_style, text in line:
            stop = column + len(text)
            low, high = max(begin - column, 0), max(end - column, 0)
            pieces = (
                (frag_style, text[:low]),
                (f"{frag_style} {style}".strip(), text[low:high]),
                (frag_style, text[high:]),
            )
            out.extend(piece for piece in pieces if piece[1])
            column = stop
    return out


def selected_text(fragments: Any, span: Any) -> str:
    """The plain text of ``span`` in ``fragments``: lines joined by ``\\n``.

    Trailing spaces of each line are removed (they are padding, never
    typed); an invalid ``span`` gives ``""``.
    """
    span = _valid(span)
    if span is None:
        return ""
    picked: List[str] = []
    for row, line in enumerate(_lines(fragments)):
        if row < span[0][0]:
            continue
        if row > span[1][0]:
            break
        text = "".join(part for _style, part in line)
        begin, end = _cut(row, span, len(text))
        picked.append(text[begin:end].rstrip())
    return "\n".join(picked)
