"""Scroll state of the full-screen chat pane (keyboard scroll, "new messages" marker).

:class:`ChatScroll` keeps which logical row of the chat pane (banner, its
empty line and the lines of the conversation; never the progress line nor
the marker) is the bottom row of the view:

- ``follow`` True (the default): the view sticks to the last row, so new
  rows (streaming answer, tool blocks) scroll it, as before;
- ``follow`` False (the operator scrolled up): :attr:`ChatScroll.position`
  stays where the operator left it while rows are added; once rows were
  added since the operator left the bottom :attr:`ChatScroll.has_new` is
  True and the application shows :func:`marker_line`.

Moving down to the last row (or :meth:`ChatScroll.bottom`) sticks to it
again. :meth:`ChatScroll.update` is called at every render with the number
of rows (and the rows the pane shows, so the top view is a full page).

The mouse wheel moves :data:`WHEEL_ROWS` rows per notch
(:meth:`ChatScroll.wheel_up`/:meth:`ChatScroll.wheel_down`);
:func:`chat_mouse_action` maps a mouse event of the chat pane to one of
:data:`MOUSE_ACTIONS` (a click on the marker goes back to the bottom) and
:func:`apply_mouse_action` applies it.

Pure module: no I/O, no threads, no UI library, standard library only.
Every argument that is not a plain int (also a bool) is handled without
raising (see each method). The marker is ASCII only.
"""

from typing import Any, Optional

# The marker shown while scrolled up with rows added below (ASCII only).
SCROLL_MARKER = "v new messages - End to jump"
# Rows per page when the height of the pane is unknown (before a render).
PAGE_ROWS_FALLBACK = 10
DEFAULT_COLUMNS = 80
# Rows per notch of the mouse wheel (like most terminals and editors).
WHEEL_ROWS = 3

# Actions of a mouse event on the chat pane (see chat_mouse_action).
MOUSE_WHEEL_UP = "wheel-up"
MOUSE_WHEEL_DOWN = "wheel-down"
MOUSE_BOTTOM = "bottom"
MOUSE_ACTIONS = (MOUSE_WHEEL_UP, MOUSE_WHEEL_DOWN, MOUSE_BOTTOM)

# Names of the event types (the values of the MouseEventType enum of the UI library).
_EVENT_SCROLL_UP = "SCROLL_UP"
_EVENT_SCROLL_DOWN = "SCROLL_DOWN"
_EVENT_MOUSE_UP = "MOUSE_UP"


def _plain_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _step(value: Any) -> int:
    """A positive number of rows; 1 for anything else (also negative, 0 or a bool)."""
    return value if _plain_int(value) and value > 0 else 1


def marker_line(columns: Any) -> str:
    """:data:`SCROLL_MARKER` cut to ``columns`` (not a positive int: :data:`DEFAULT_COLUMNS`)."""
    if not _plain_int(columns) or columns <= 0:
        columns = DEFAULT_COLUMNS
    return SCROLL_MARKER[:columns]


class ChatScroll:
    """Keyboard scroll of the chat pane: follow the bottom or keep a row.

    ``position`` is always in ``[0, total - 1]`` (0 when there is no row);
    while scrolled up it is at least the last row of the top page (see
    :meth:`update`), so every move shows a change.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Back to the initial state: follow, no rows (``/clear``)."""
        self._follow = True
        self._position = 0
        self._total = 0
        # The rows when the operator left the bottom (for has_new).
        self._seen = 0
        # The lowest position while scrolled up: the last row of the top page.
        self._floor = 0

    @property
    def follow(self) -> bool:
        """True while the view sticks to the last row."""
        return self._follow

    @property
    def position(self) -> int:
        """The logical row kept at the bottom of the view."""
        return self._position

    @property
    def total(self) -> int:
        """The number of rows of the last :meth:`update`."""
        return self._total

    @property
    def has_new(self) -> bool:
        """True when scrolled up and rows were added since leaving the bottom."""
        return not self._follow and self._total > self._seen

    @property
    def at_top(self) -> bool:
        """True when scrolled up to the top page (the view starts at row 0)."""
        return not self._follow and self._position <= self._floor

    def _last(self) -> int:
        return max(self._total - 1, 0)

    def _stick(self) -> None:
        self._follow = True
        self._position = self._last()
        self._seen = self._total

    def _leave(self) -> None:
        if self._follow:
            self._follow = False
            self._position = self._last()
            self._seen = self._total

    def _settle(self) -> None:
        """Clamp to ``[floor, last]``; on the last row follow again."""
        self._position = min(max(self._position, self._floor), self._last())
        if self._position >= self._last():
            self._stick()

    def update(self, total_rows: Any, page: Any = 1) -> None:
        """Called at every render with the number of rows and the rows of one page.

        An invalid ``total_rows`` (not an int, a bool or negative) keeps the
        last total; an invalid ``page`` counts as 1. While following, the
        position is the last row. Scrolled up, added rows never move the
        position; fewer rows (``/clear``, a collapsed tool block) clamp it,
        and reaching the last row that way follows again.
        """
        if _plain_int(total_rows) and total_rows >= 0:
            self._total = total_rows
        self._floor = max(min(_step(page), self._total) - 1, 0)
        if self._follow:
            self._stick()
            return
        self._seen = min(self._seen, self._total)
        self._settle()

    def page_up(self, page: Any) -> None:
        """Up by ``page`` rows (invalid: 1)."""
        if self._total <= 0:
            return
        self._leave()
        self._position -= _step(page)
        self._settle()

    def page_down(self, page: Any) -> None:
        """Down by ``page`` rows (invalid: 1); the last row follows again."""
        if self._follow:
            return
        self._position += _step(page)
        self._settle()

    def line_up(self) -> None:
        """Up by one row."""
        self.page_up(1)

    def line_down(self) -> None:
        """Down by one row."""
        self.page_down(1)

    def top(self) -> None:
        """To the top page of the chat."""
        if self._total <= 0:
            return
        self._leave()
        self._position = self._floor
        self._settle()

    def bottom(self) -> None:
        """To the last row and follow it again (removes the marker)."""
        self._stick()

    def wheel_up(self) -> None:
        """Mouse wheel up: up by :data:`WHEEL_ROWS` rows (stops at the top page)."""
        self.page_up(WHEEL_ROWS)

    def wheel_down(self) -> None:
        """Mouse wheel down: down by :data:`WHEEL_ROWS` rows; the last row follows again."""
        self.page_down(WHEEL_ROWS)


def _event_name(event_type: Any) -> Any:
    """The name of an event type: the ``value`` of an enum member, else the value itself."""
    try:
        value = getattr(event_type, "value", event_type)
    except Exception:  # a broken attribute is no known event
        return None
    return value if isinstance(value, str) else None


def chat_mouse_action(event_type: Any, on_marker: Any = False) -> Optional[str]:
    """The action of a mouse event on the chat pane; None when it is not handled.

    ``event_type`` is a ``MouseEventType`` member of the UI library (its
    ``value`` is used) or its name.
    Wheel up/down give :data:`MOUSE_WHEEL_UP`/:data:`MOUSE_WHEEL_DOWN`; a
    click (button released, ``MOUSE_UP``) on the marker line (``on_marker``
    exactly True) gives :data:`MOUSE_BOTTOM`. Anything else (a click
    elsewhere, button down, mouse move, an unknown type) gives None. Never
    raises.
    """
    name = _event_name(event_type)
    if name == _EVENT_SCROLL_UP:
        return MOUSE_WHEEL_UP
    if name == _EVENT_SCROLL_DOWN:
        return MOUSE_WHEEL_DOWN
    if name == _EVENT_MOUSE_UP and on_marker is True:
        return MOUSE_BOTTOM
    return None


def apply_mouse_action(scroll: ChatScroll, action: Any) -> bool:
    """Apply one of :data:`MOUSE_ACTIONS` to ``scroll``; False (nothing done) for anything else."""
    if not isinstance(action, str):
        return False
    if action == MOUSE_WHEEL_UP:
        scroll.wheel_up()
    elif action == MOUSE_WHEEL_DOWN:
        scroll.wheel_down()
    elif action == MOUSE_BOTTOM:
        scroll.bottom()
    else:
        return False
    return True
