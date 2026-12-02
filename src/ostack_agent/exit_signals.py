"""Hangup and terminate signals end a ``claude-code`` run like Ctrl-C.

``claude`` runs in its own session (``start_new_session=True``, see the
claude-code process runner), so it no longer gets the terminal's
SIGHUP when the operator's terminal or SSH connection closes. With the
default action a SIGHUP or SIGTERM to the agent ends Python without any
``finally`` block, and ``claude`` with the tools it started (``ostack``,
``ssh``) would be left running.

:class:`ExitSignals` is a context manager for the main thread: while it is
active the first SIGHUP or SIGTERM is recorded and raised as
:class:`SignalInterrupt` (a ``KeyboardInterrupt``), so the existing Ctrl-C
cleanup (end the process group, reap ``claude``) runs. Later signals while
it is active are recorded only (the cleanup must not be interrupted). On
exit the previous handlers are always restored. Outside the main thread it
does nothing. A signal that is ignored when the guard starts (for example
SIGHUP under ``nohup``) stays ignored.

Used only by the agent application (its entry point and its run
functions); no read tool module imports this module. Standard library only.
"""

import signal
import threading
from types import FrameType, TracebackType
from typing import Any, Dict, Optional, Tuple, Type

# SIGHUP is POSIX only; the guard simply skips a signal the platform lacks.
SIGNALS: Tuple[int, ...] = tuple(
    int(sig) for sig in (getattr(signal, "SIGHUP", None), signal.SIGTERM) if sig is not None
)
# Shell convention: a command ended by signal N exits with 128 + N.
SIGNAL_EXIT_BASE = 128


def signal_exit_code(signum: int) -> int:
    """Exit code of a command ended by ``signum`` (SIGHUP 129, SIGTERM 143)."""
    return SIGNAL_EXIT_BASE + signum


class SignalInterrupt(KeyboardInterrupt):
    """SIGHUP or SIGTERM received while :class:`ExitSignals` was active."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum

    @property
    def exit_code(self) -> int:
        return signal_exit_code(self.signum)


class ExitSignals:
    """Turn the first SIGHUP/SIGTERM into :class:`SignalInterrupt` (main thread only)."""

    def __init__(self) -> None:
        self.signum: Optional[int] = None
        self._previous: Dict[int, Any] = {}
        self._closing = False

    @property
    def installed(self) -> Tuple[int, ...]:
        """The signals whose handler this guard replaced (empty when inactive)."""
        return tuple(self._previous)

    def exit_code(self, code: int) -> int:
        """``code``, or ``128 + signum`` once a signal was received."""
        return code if self.signum is None else signal_exit_code(self.signum)

    def _handle(self, signum: int, frame: Optional[FrameType]) -> None:
        if self.signum is not None:
            return  # a cleanup is already running: never interrupt it
        self.signum = signum
        if not self._closing:
            raise SignalInterrupt(signum)

    def __enter__(self) -> "ExitSignals":
        if self._previous:
            raise RuntimeError("ExitSignals is not reentrant")
        if threading.current_thread() is not threading.main_thread():
            return self  # signal.signal() only works in the main thread
        self._closing = False
        try:
            for sig in SIGNALS:
                previous = signal.getsignal(sig)
                if previous == signal.SIG_IGN:
                    continue  # nohup: the operator asked to ignore it
                signal.signal(sig, self._handle)
                self._previous[sig] = previous
        except BaseException:
            self._restore()
            raise
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        self._restore()

    def _restore(self) -> None:
        # A signal arriving now is recorded, never raised half way through.
        self._closing = True
        while self._previous:
            sig, previous = self._previous.popitem()
            # None: the handler was not set from Python; use the default.
            signal.signal(sig, signal.SIG_DFL if previous is None else previous)
