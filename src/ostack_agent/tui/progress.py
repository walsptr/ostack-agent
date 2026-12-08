"""Progress line of the full-screen ``ostack-agent`` chat (spinner, elapsed time, phase).

While a turn runs the chat pane ends with one line
``<frame> <elapsed>  <phase>`` (:func:`progress_line`): an ASCII spinner
frame chosen from the elapsed time alone (:func:`spinner_frame`, no state,
so every redraw of the same instant shows the same frame), the elapsed time
(:func:`format_elapsed`: ``12s``, ``1m05s``, ``1h02m03s``) and the phase of
:attr:`ostack_agent.tui.view.ChatView.phase` (already cleaned, redacted and
scrubbed there).

Pure module: no I/O, no threads, no UI library, standard library only. The
line never holds a control character and is cut to the width; it builds no
ANSI escape sequence (colors are the business of the application style).
"""

import math
from typing import Any

# ASCII only: every terminal and font shows them.
SPINNER_FRAMES = ("|", "/", "-", "\\")
# Seconds per spinner frame (the application redraws at least this often).
FRAME_SECONDS = 0.25
# The width used when the given one is not a positive int.
DEFAULT_COLUMNS = 80
ZERO_ELAPSED = "0s"
# Larger finite values (also ints too big for a float) are shown as this
# (about 31 years): no arithmetic below can overflow.
MAX_SECONDS = 10**9


def _seconds(value: Any) -> float:
    """``value`` as seconds in ``[0, MAX_SECONDS]``; never raises.

    0.0 for a negative, NaN, infinite or non-numeric value (also a bool);
    a finite value above :data:`MAX_SECONDS` (also an int too big for a
    float) counts as :data:`MAX_SECONDS`.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    if isinstance(value, int):
        # Compared as ints first: float() of a huge int raises OverflowError.
        if value < 0:
            return 0.0
        return float(min(value, MAX_SECONDS))
    if not math.isfinite(value) or value < 0:
        return 0.0
    return min(value, float(MAX_SECONDS))


def spinner_frame(elapsed: Any) -> str:
    """The spinner frame for ``elapsed`` seconds (invalid -> the first frame)."""
    step = int(_seconds(elapsed) / FRAME_SECONDS)
    return SPINNER_FRAMES[step % len(SPINNER_FRAMES)]


def format_elapsed(seconds: Any) -> str:
    """``0s``, ``12s``, ``1m05s``, ``1h02m03s`` (whole seconds, rounded down).

    Negative, NaN, infinite, non-numeric values and bools give ``0s``.
    """
    total = int(_seconds(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def clean(text: str) -> str:
    """``text`` with every non-printable character (line breaks, tabs, ESC ...) as a space."""
    return "".join(ch if ch.isprintable() else " " for ch in text)


def progress_line(phase: Any, elapsed: Any, columns: Any) -> str:
    """``"<frame> <elapsed>  <phase>"`` on one line of at most ``columns`` characters.

    A ``phase`` that is not a string shows nothing after the time; ``columns``
    that is not a positive int (also a bool) counts as :data:`DEFAULT_COLUMNS`.
    """
    if not isinstance(columns, int) or isinstance(columns, bool) or columns <= 0:
        columns = DEFAULT_COLUMNS
    shown = phase if isinstance(phase, str) else ""
    line = f"{spinner_frame(elapsed)} {format_elapsed(elapsed)}  {clean(shown)}".rstrip()
    return line[:columns]
