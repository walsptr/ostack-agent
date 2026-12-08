"""Spinner of the line-based ``ostack-agent`` chat (stderr on a terminal only).

While a line-mode chat turn runs, stderr ends with one line
``\\r<frame> <elapsed>  working`` built by
:func:`ostack_agent.tui.progress.progress_line`. The phase is the fixed
ASCII constant :data:`PHASE`: no model or tool text is ever shown, so no
secret can reach the spinner line. No ANSI escape sequence is written: the
line is erased with ``\\r`` + spaces as wide as the last drawn line + ``\\r``,
and it is never wider than the terminal minus one column.

:class:`LineSpinner` redraws from a daemon thread every :data:`FRAME_SECONDS`
(clock, interval and thread maker are injectable, so tests call
:meth:`LineSpinner.tick` by hand). Every other write of the chat runs inside
:meth:`LineSpinner.hold`, under the same lock as the redraw: the spinner line
is erased first and redrawn only by the next tick, so it never mixes with
other output. Any ``OSError`` while writing turns the spinner off silently.

:func:`make_line_spinner` returns a spinner only when stderr is a terminal and
``TERM`` is not ``dumb``; otherwise None and nothing extra is written.

Standard library only, no UI library.
"""

import contextlib
import math
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Optional

from ostack_agent.tui.progress import DEFAULT_COLUMNS, FRAME_SECONDS, _seconds, progress_line

# Fixed ASCII phase: never text of the model or of a tool.
PHASE = "working"
# Upper bound for joining the spinner thread when a turn ends.
JOIN_SECONDS = 1.0
DUMB_TERM = "dumb"

Writer = Callable[[str], None]
Columns = Callable[[], int]
ThreadFactory = Callable[..., Any]


def _interval(value: Any) -> float:
    """``value`` when it is a positive finite number, else :data:`FRAME_SECONDS`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return FRAME_SECONDS
    if isinstance(value, float) and not math.isfinite(value):
        return FRAME_SECONDS
    return float(value) if value > 0 else FRAME_SECONDS


class LineSpinner:
    """One spinner line on stderr for the duration of one chat turn.

    ``write(text)`` writes raw text to stderr (no newline added) and flushes;
    ``columns()`` gives the terminal width; ``clock()`` is monotonic seconds.
    """

    def __init__(
        self,
        write: Writer,
        columns: Columns,
        *,
        clock: Callable[[], float] = time.monotonic,
        interval: float = FRAME_SECONDS,
        thread_factory: ThreadFactory = threading.Thread,
    ) -> None:
        self._write = write
        self._columns = columns
        self._clock = clock
        self._interval = _interval(interval)
        self._thread_factory = thread_factory
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Any = None
        self._start: Optional[float] = None
        self._shown = 0  # width of the line on screen (0: nothing drawn)
        self.active = False

    # -- helpers (called with the lock held) ---------------------------------

    def _now(self) -> Optional[float]:
        try:
            value = self._clock()
        except Exception:  # an injected clock that fails: elapsed is 0s
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return float(value)

    def _elapsed(self) -> float:
        now = self._now()
        if now is None or self._start is None:
            return 0.0
        return _seconds(now - self._start)

    def _width(self) -> int:
        """The widest line allowed: the terminal width minus one (0: draw nothing)."""
        try:
            cols = self._columns()
        except Exception:  # an unknown width: the default
            cols = DEFAULT_COLUMNS
        if not isinstance(cols, int) or isinstance(cols, bool) or cols <= 0:
            cols = DEFAULT_COLUMNS
        return cols - 1

    def _emit(self, text: str) -> bool:
        """Write ``text``; an ``OSError`` turns the spinner off. True when written."""
        try:
            self._write(text)
        except OSError:
            self.active = False
            self._shown = 0
            self._stop.set()
            return False
        return True

    def _erase(self) -> None:
        if self._shown:
            shown, self._shown = self._shown, 0
            self._emit("\r" + " " * shown + "\r")

    def _draw(self) -> None:
        width = self._width()
        if width <= 0:
            self._erase()
            return
        line = progress_line(PHASE, self._elapsed(), width)
        if len(line) < self._shown:
            self._erase()
            if not self.active:
                return
        if self._emit("\r" + line):
            self._shown = len(line)

    # -- public interface -----------------------------------------------------

    def start(self) -> None:
        """Draw the first frame and start the redraw thread (never raises)."""
        with self._lock:
            if self.active:
                return
            self._start = self._now()
            self._stop.clear()
            self.active = True
            self._draw()
            if not self.active:
                return
            try:
                thread = self._thread_factory(target=self._run, daemon=True)
                thread.start()
            except (RuntimeError, OSError):  # no thread: no spinner
                self._erase()
                self.active = False
                return
            self._thread = thread

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if not self.tick():
                return

    def tick(self) -> bool:
        """Redraw the line once; False when the spinner is off."""
        with self._lock:
            if not self.active:
                return False
            self._draw()
            return self.active

    @contextlib.contextmanager
    def hold(self) -> Iterator[None]:
        """Erase the spinner line and keep the redraw lock for another write."""
        with self._lock:
            if self.active:
                self._erase()
            yield

    def stop(self) -> None:
        """Erase the line, stop the thread and join it with a time limit (never raises)."""
        with self._lock:
            self._stop.set()
            if self.active:
                self._erase()
            self.active = False
            self._shown = 0
            thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            try:
                thread.join(JOIN_SECONDS)
            except RuntimeError:  # never started
                return


def make_line_spinner(
    write: Writer,
    columns: Columns,
    *,
    isatty: Callable[[], bool],
    environ: Mapping[str, str],
    clock: Callable[[], float] = time.monotonic,
    interval: float = FRAME_SECONDS,
    thread_factory: ThreadFactory = threading.Thread,
) -> Optional[LineSpinner]:
    """A :class:`LineSpinner` when stderr is a terminal and ``TERM`` is not ``dumb``."""
    try:
        tty = isatty() is True
    except (OSError, ValueError, AttributeError):  # closed or no stderr
        tty = False
    if not tty or environ.get("TERM") == DUMB_TERM:
        return None
    return LineSpinner(
        write, columns, clock=clock, interval=interval, thread_factory=thread_factory
    )
