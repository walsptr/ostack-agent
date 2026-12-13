"""Pure parts of the inline chat screen (R5-6, opt-in since R5-7).

The inline chat does not take the whole screen: the finished conversation is
printed once into the terminal's own scrollback, so the terminal scrolls it
(mouse wheel, scroll bar, Shift+PageUp) and selects and copies its text
with a plain drag at the same time. Only the live part is redrawn under it:
the lines of the running turn, the progress line, the input box, the slash
menu and the status line.

:class:`Transcript` remembers what was printed and gives what to print next;
:func:`live_tail` cuts the live lines to the rows left on the screen;
:func:`chat_mode` picks the full-screen (default since R5-7) or the inline
chat from the environment. No UI library, no I/O.
"""

from typing import List, Mapping, Sequence, Tuple

# The environment variable that picks the inline chat (``inline``) instead
# of the full-screen one (the default since R5-7: alternate screen, wheel
# scroll and drag selection of its own, like Claude Code).
CHAT_MODE_ENV = "OSTACK_AGENT_TUI"
CHAT_MODE_FULL_SCREEN = "fullscreen"
CHAT_MODE_INLINE = "inline"
# The banner tips of the inline chat: the terminal scrolls and selects itself.
INLINE_TIPS = "/help, Esc or Ctrl-C cancels, Ctrl-D twice exits"

Line = Tuple[str, str]


def chat_mode(environ: Mapping[str, str]) -> str:
    """:data:`CHAT_MODE_INLINE` when the environment asks for it, else full screen.

    Only the exact value ``inline`` (case and surrounding blanks ignored)
    of :data:`CHAT_MODE_ENV` picks the inline chat; anything else (also
    ``fullscreen``), a missing variable or a broken mapping is the
    full-screen chat.
    """
    try:
        value = environ.get(CHAT_MODE_ENV, "")
        if isinstance(value, str) and value.strip().lower() == CHAT_MODE_INLINE:
            return CHAT_MODE_INLINE
    except Exception:  # noqa: S110  # nosec B110  # a broken environment: the default
        pass
    return CHAT_MODE_FULL_SCREEN


def _common_prefix(old: Sequence[Line], new: Sequence[Line]) -> int:
    count = 0
    for left, right in zip(old, new):
        if left != right:
            break
        count += 1
    return count


class Transcript:
    """The lines already printed into the scrollback, and what to print next.

    Pure state, used from the UI thread only. :meth:`commit` takes the whole
    rendered view and returns only the lines to print: the part between the
    longest common start and the longest common end of the printed view and
    the new one (new lines at the end, a tool block expanded with Ctrl-T, a
    note after ``/clear``). Removed lines (a collapsed block, ``/clear``)
    are never printed; what was printed stays in the scrollback.
    """

    def __init__(self) -> None:
        self._printed: List[Line] = []

    def live(self, lines: Sequence[Line]) -> List[Line]:
        """The lines of ``lines`` after the printed start (the live part)."""
        return list(lines[_common_prefix(self._printed, lines) :])

    def commit(self, lines: Sequence[Line]) -> List[Line]:
        """Remember ``lines`` as printed; the lines to print for that."""
        new = list(lines)
        start = _common_prefix(self._printed, new)
        room = min(len(self._printed), len(new)) - start
        end = 0
        while end < room and self._printed[-1 - end] == new[-1 - end]:
            end += 1
        self._printed = new
        return new[start : len(new) - end]


def _rows(text: str, columns: int) -> int:
    width = len(text)
    if width <= columns:
        return 1
    return -(-width // columns)


def live_tail(lines: Sequence[Line], columns: int, rows: int, indent: int = 2) -> List[Line]:
    """The last lines of ``lines`` that fit ``rows`` screen rows of ``columns``.

    A line takes as many rows as it wraps to (``indent`` columns of the
    question prefix counted for every line); at least the last line is
    kept when there is one, so the live part never vanishes.
    """
    columns = max(int(columns), 1)
    budget = max(int(rows), 1)
    out: List[Line] = []
    used = 0
    for line in reversed(list(lines)):
        need = _rows(str(line[1]), max(columns - indent, 1))
        if out and used + need > budget:
            break
        out.append(line)
        used += need
    out.reverse()
    return out
