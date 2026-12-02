"""``claude-code`` provider, part 3b: run ``claude`` and stream its items.

:func:`run_stream` starts ``claude -p --output-format stream-json --verbose``
(argv exactly :func:`~ostack_agent.providers.claude_code.stream_argv`) in the
deploy root, sends the question on stdin only, and yields the items of
:class:`~ostack_agent.providers.claude_code.ClaudeStreamState` as soon as each
output line arrives.

Security and robustness properties:

- argv is the fixed list of ``stream_argv`` (no shell, ``close_fds``); the
  question is never an argv element, so ``-...`` text cannot become an option;
- the caller's environment must already be clean: any
  :data:`~ostack_agent.launcher.SECRET_ENV_VARS` entry is refused;
- stderr of ``claude`` is discarded (never shown, never in an error);
- one total deadline and an optional cancel event: a watchdog thread kills
  the process, so a ``claude`` that hangs without output still ends;
- every exit path (success, error, timeout, cancel, ``close()`` of the
  generator, an exception in the consumer, ``KeyboardInterrupt``) ends the
  process (terminate, short wait, kill), reaps it, closes the pipes and stops
  the watchdog;
- ``claude`` runs in a new session (``start_new_session=True``), so it is the
  leader of its own process group: timeout, cancel, ``close()`` and
  ``KeyboardInterrupt`` signal the whole group, which also ends the tools it
  started (``ostack``, ``ssh``). A group is only signalled while its leader
  is not yet reaped (``returncode is None``), so the group id can never name
  a reused pid; a normal exit sends no group signal. If ``killpg`` fails, the
  leader alone is signalled as before. A terminal Ctrl-C no longer reaches
  ``claude`` directly: the caller gets ``KeyboardInterrupt`` and the cleanup
  ends the group. Nor does the terminal's SIGHUP: ``ostack-agent`` turns
  SIGHUP/SIGTERM into a ``KeyboardInterrupt`` while a run is active
  (:mod:`ostack_agent.exit_signals`), so the same cleanup runs;
- every error is a :class:`~ostack_agent.agent.provider.ProviderError` with
  a fixed message (no question, no output, no path, no environment value),
  raised outside ``except`` blocks so no exception is chained.

The generator should be exhausted or closed (``contextlib.closing``) by the
caller; process cleanup runs in its ``finally``.

:class:`ClaudeCodeSession` keeps one conversation across turns: the first
turn runs without ``--resume``, every later turn resumes the session id of
the last turn that completed (in memory only, never written to disk).

This module lives outside ``providers/`` and ``agent/`` (both are kept free
of ``os``/``subprocess``). Read tool modules, ``agent/`` and ``providers/``
never import it.
"""

import math
import os
import signal
import subprocess  # nosec B404  # fixed argv list, no shell (see run_stream)
import threading
import time
from contextlib import suppress
from typing import Any, Callable, Iterator, List, Mapping, Optional

from ostack_agent.agent.provider import ProviderError
from ostack_agent.launcher import SECRET_ENV_VARS, Preflight
from ostack_agent.providers.claude_code import (
    MAX_LINE_BYTES,
    ClaudeStreamState,
    SessionInfo,
    StreamItem,
    stream_argv,
)

# 4 UTF-8 bytes per character at most: the byte form of the longest
# question ``ostack ask`` accepts (cli.MAX_QUESTION_LEN = 8000 characters).
# tests/test_claude_runner.py binds the two values.
MAX_QUESTION_BYTES = 4 * 8000
MAX_TIMEOUT_S = 1800.0
# Watchdog poll interval and process shutdown waits, in seconds.
POLL_S = 0.05
TERMINATE_WAIT_S = 2.0
KILL_WAIT_S = 5.0
WATCHDOG_THREAD_NAME = "ostack-claude-watchdog"

TIMED_OUT = "claude-code: timed out"
CANCELLED = "claude-code: cancelled"
INVALID_QUESTION = "claude-code: invalid question"
QUESTION_TOO_LONG = "claude-code: question is too long"
INVALID_TIMEOUT = "claude-code: invalid timeout"
ENV_REFUSED = "claude-code: OpenStack secret variables must not be passed to claude"
TURN_ACTIVE = "claude-code: a turn is already running"

# Injection point for tests; resolved at call time. Only ever called with the
# pid of a process this module started (never with input).
killpg: Callable[[int, int], None] = os.killpg


def _signal_group(proc: Any, sig: int) -> bool:
    """Send ``sig`` to the process group led by ``proc``; ``True`` if sent.

    Only while ``proc`` is not reaped (``returncode is None``, the same guard
    as ``Popen.send_signal``): until it is reaped its pid, and so the group
    id, cannot be reused. ``False`` (nothing sent) for a reaped process, a
    process object without a valid pid, or an ``OSError`` from ``killpg``
    (``ProcessLookupError``, ``PermissionError``, ...).
    """
    if getattr(proc, "returncode", None) is not None:
        return False
    pid = getattr(proc, "pid", None)
    if type(pid) is not int or pid <= 1:
        return False
    try:
        killpg(pid, sig)
    except OSError:
        return False
    return True


def _terminate(proc: Any) -> None:
    """SIGTERM to the group, else ``proc.terminate()``."""
    if not _signal_group(proc, signal.SIGTERM):
        with suppress(OSError):
            proc.terminate()


def _kill(proc: Any) -> None:
    """SIGKILL to the group, else ``proc.kill()``."""
    if not _signal_group(proc, signal.SIGKILL):
        with suppress(OSError):
            proc.kill()


class _Watchdog:
    """Kills the process once the deadline passes or ``cancel`` is set."""

    def __init__(
        self,
        proc: Any,
        deadline: float,
        clock: Callable[[], float],
        cancel: Optional[threading.Event],
    ) -> None:
        self._proc = proc
        self._deadline = deadline
        self._clock = clock
        self._cancel = cancel
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._reason: Optional[str] = None
        self._thread = threading.Thread(target=self._run, name=WATCHDOG_THREAD_NAME, daemon=True)

    @property
    def reason(self) -> Optional[str]:
        """``TIMED_OUT`` or ``CANCELLED`` once tripped, else ``None``."""
        return self._reason

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join()

    def check(self) -> Optional[str]:
        """Trip now if the deadline passed or cancel is set; return the reason.

        A clock that fails or returns a bad value counts as an expired
        deadline (see :func:`_now`), so the process never outlives a broken
        clock.
        """
        if self._reason is None:
            if self._cancel is not None and self._cancel.is_set():
                self.trip(CANCELLED)
            elif _now(self._clock) >= self._deadline:
                self.trip(TIMED_OUT)
        return self._reason

    def trip(self, reason: str) -> None:
        """Record ``reason`` (first one wins) and kill the process group."""
        with self._lock:
            if self._reason is None:
                self._reason = reason
        _kill(self._proc)

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            if self.check() is not None:
                return


def _now(clock: Callable[[], float]) -> float:
    """``clock()``, or ``inf`` (deadline passed) if it raises or is not a finite number."""
    try:
        value = clock()
    except Exception:  # an injected clock must never stop the watchdog
        return math.inf
    if type(value) not in (int, float) or not math.isfinite(value):
        return math.inf
    return float(value)


def _validate_question(question: Any) -> None:
    if type(question) is not bytes or not question.strip():
        raise ValueError(INVALID_QUESTION)
    if len(question) > MAX_QUESTION_BYTES:
        raise ValueError(QUESTION_TOO_LONG)
    try:
        question.decode("utf-8")
    except UnicodeDecodeError:
        valid = False
    else:
        valid = True
    if not valid:
        raise ValueError(INVALID_QUESTION)


def _validate_timeout(timeout_s: Any) -> float:
    if type(timeout_s) not in (int, float):
        raise ValueError(INVALID_TIMEOUT)
    value = float(timeout_s)
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_S:
        raise ValueError(INVALID_TIMEOUT)
    return value


def _validate_env(env: Any) -> dict:
    if not isinstance(env, Mapping):
        raise TypeError("env must be a mapping")
    # Copy once, then check only the copy: a Mapping that answers
    # differently on a later access cannot slip a secret past the check.
    clean = dict(env)
    if not all(type(k) is str and type(v) is str for k, v in clean.items()):
        raise TypeError("env must map str to str")
    if any(name in clean for name in SECRET_ENV_VARS):
        raise ValueError(ENV_REFUSED)
    return clean


def run_stream(
    pre: Preflight,
    question: bytes,
    env: Mapping[str, str],
    *,
    resume: Optional[str] = None,
    timeout_s: float,
    cancel: Optional[threading.Event] = None,
    popen: Callable[..., Any] = subprocess.Popen,
    clock: Callable[[], float] = time.monotonic,
) -> Iterator[StreamItem]:
    """Run one ``claude`` stream-json turn; return a generator of its items.

    The arguments are checked at once (before any process exists):
    ``TypeError`` for a ``pre`` that is not a :class:`Preflight`, a bad
    ``env`` or ``cancel``; ``ValueError`` with a fixed message for an empty,
    non-UTF-8 or too long question, a timeout outside ``(0, 1800]`` seconds,
    a secret variable in ``env`` or an invalid ``resume`` id. The process
    starts on the first ``next()``; ``timeout_s`` counts from there.
    """
    if not isinstance(pre, Preflight):
        raise TypeError("pre must be a launcher.Preflight")
    _validate_question(question)
    timeout = _validate_timeout(timeout_s)
    clean_env = _validate_env(env)
    if cancel is not None and not isinstance(cancel, threading.Event):
        raise TypeError("cancel must be a threading.Event")
    argv = stream_argv(pre, resume)
    return _stream(argv, pre.deploy_root, clean_env, question, timeout, cancel, popen, clock)


class ClaudeCodeSession:
    """One ``claude`` conversation; each :meth:`turn` is one ``run_stream``.

    ``pre``, ``env`` and ``timeout_s`` are checked here, before any process
    (same rules as :func:`run_stream`; ``env`` is copied once). The session
    id is kept in memory and only updated by a turn whose iterator ended
    without an error and reported a :class:`SessionInfo`; a failed, timed
    out, cancelled or early-closed turn leaves it unchanged. If a resumed
    turn reports another id (the CLI may fork the session on resume), the
    new id is used from then on. One turn at a time per session.
    """

    def __init__(
        self,
        pre: Preflight,
        env: Mapping[str, str],
        *,
        timeout_s: float,
        popen: Callable[..., Any] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not isinstance(pre, Preflight):
            raise TypeError("pre must be a launcher.Preflight")
        self._timeout = _validate_timeout(timeout_s)
        self._env = _validate_env(env)
        self._pre = pre
        self._popen = popen
        self._clock = clock
        # Reentrant: a dropped turn's ``__del__`` (-> ``_finish``) may run from
        # the garbage collector in a thread that already holds this lock.
        self._lock = threading.RLock()
        # A token, not the turn itself: a turn the caller drops can still be
        # garbage collected (its ``__del__`` closes it and frees the session).
        self._active: Optional[object] = None
        self._session_id: Optional[str] = None

    @property
    def session_id(self) -> Optional[str]:
        """Id the next turn resumes, ``None`` before the first completed turn."""
        return self._session_id

    def reset(self) -> None:
        """Forget the session id: the next turn starts a new conversation.

        ``RuntimeError`` while a turn is running (close it first).
        """
        with self._lock:
            if self._active is not None:
                raise RuntimeError(TURN_ACTIVE)
            self._session_id = None

    def turn(
        self, question: str, *, cancel: Optional[threading.Event] = None
    ) -> Iterator[StreamItem]:
        """Run one turn; return an iterator of its items (as :func:`run_stream`).

        ``question`` must be a ``str`` (sent UTF-8 encoded on stdin);
        ``ValueError`` with a fixed message for an empty, too long or
        non-encodable question, ``RuntimeError`` while the previous turn's
        iterator is neither exhausted nor closed. The iterator should be
        exhausted or closed (``contextlib.closing``).
        """
        if type(question) is not str:
            raise ValueError(INVALID_QUESTION)
        encoded = None
        with suppress(UnicodeEncodeError):
            encoded = question.encode("utf-8")
        if encoded is None:
            raise ValueError(INVALID_QUESTION)
        _validate_question(encoded)
        with self._lock:
            if self._active is not None:
                raise RuntimeError(TURN_ACTIVE)
            inner = run_stream(
                self._pre,
                encoded,
                self._env,
                resume=self._session_id,
                timeout_s=self._timeout,
                cancel=cancel,
                popen=self._popen,
                clock=self._clock,
            )
            token = object()
            self._active = token
        return _Turn(self, token, inner)

    def _finish(self, token: object, session_id: Optional[str]) -> None:
        with self._lock:
            if self._active is token:
                self._active = None
                if session_id is not None:
                    self._session_id = session_id


class _Turn:
    """Iterator of one session turn; releases the session when it ends."""

    def __init__(
        self, session: ClaudeCodeSession, token: object, inner: Iterator[StreamItem]
    ) -> None:
        self._session = session
        self._token = token
        self._inner = inner
        self._seen: Optional[str] = None
        self._done = False

    def __iter__(self) -> "_Turn":
        return self

    def __next__(self) -> StreamItem:
        if self._done:
            raise StopIteration
        ok = False
        exhausted = False
        try:
            try:
                item = next(self._inner)
            except StopIteration:
                exhausted = True
            ok = True
        finally:
            if not ok:  # ProviderError, KeyboardInterrupt, ...: keep the old id
                self._end(None)
        if exhausted:
            self._end(self._seen)
            raise StopIteration
        if isinstance(item, SessionInfo):
            self._seen = item.session_id
        return item

    def close(self) -> None:
        """Stop the turn early: the process is killed and reaped, the id kept."""
        if self._done:
            return
        try:
            self._inner.close()  # type: ignore[attr-defined]
        finally:
            self._end(None)

    def __del__(self) -> None:
        with suppress(Exception):
            self.close()

    def _end(self, session_id: Optional[str]) -> None:
        if not self._done:
            self._done = True
            self._session._finish(self._token, session_id)


def _start(popen: Callable[..., Any], argv: List[str], cwd: str, env: dict) -> Any:
    error = None
    try:
        # Fixed argv from stream_argv, no shell; popen is subprocess.Popen.
        return popen(
            argv,
            cwd=cwd,
            env=env,
            shell=False,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
        )
    except OSError as exc:
        error = type(exc).__name__
    raise ProviderError(f"claude-code: cannot start claude ({error})")


def _send(proc: Any, question: bytes) -> None:
    """Write the question and close stdin; a closed pipe is not an error here.

    If ``claude`` exits before reading, the outcome comes from its output
    and exit status instead.
    """
    with suppress(OSError, ValueError):
        proc.stdin.write(question)
    with suppress(OSError, ValueError):
        proc.stdin.close()


def _wait_exit(proc: Any, watchdog: _Watchdog, deadline: float, clock: Callable[[], float]) -> None:
    """Wait for the exit after EOF, within the rest of the deadline."""
    remaining = deadline - _now(clock)
    if not remaining > 0:
        watchdog.trip(TIMED_OUT)
        remaining = KILL_WAIT_S
    expired = False
    try:
        proc.wait(timeout=remaining)
    except subprocess.TimeoutExpired:
        expired = True
    if expired:
        watchdog.trip(TIMED_OUT)


def _status_error(returncode: Any) -> Optional[str]:
    if type(returncode) is not int or returncode == 0:
        return None
    if returncode < 0:
        return f"claude-code: terminated by signal {-returncode}"
    return f"claude-code: exited with status {returncode}"


def _cleanup(proc: Any, watchdog: _Watchdog) -> None:
    """Stop the watchdog, end and reap the process, close the pipes.

    Nested ``try``/``finally``: an exception in one step (e.g. a
    ``KeyboardInterrupt`` during a wait) still runs the kill and the pipe
    closing after it, then propagates.
    """
    try:
        watchdog.stop()
    finally:
        try:
            _end_process(proc)
        finally:
            for pipe in (proc.stdin, proc.stdout):
                if pipe is not None:
                    with suppress(OSError, ValueError):
                        pipe.close()


def _end_process(proc: Any) -> None:
    """Terminate the group, wait briefly, then kill and reap if still running."""
    if proc.poll() is not None:
        return
    try:
        _terminate(proc)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=TERMINATE_WAIT_S)
    finally:
        if proc.poll() is None:
            _kill(proc)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=KILL_WAIT_S)


def _stream(
    argv: List[str],
    cwd: str,
    env: dict,
    question: bytes,
    timeout: float,
    cancel: Optional[threading.Event],
    popen: Callable[..., Any],
    clock: Callable[[], float],
) -> Iterator[StreamItem]:
    start = _now(clock)
    if start == math.inf:
        raise ProviderError(TIMED_OUT)
    deadline = start + timeout
    proc = _start(popen, argv, cwd, env)
    watchdog = _Watchdog(proc, deadline, clock, cancel)
    try:
        watchdog.start()
        _send(proc, question)
        state = ClaudeStreamState()
        while True:
            reason = watchdog.check()
            if reason is not None:
                raise ProviderError(reason)
            line = proc.stdout.readline(MAX_LINE_BYTES + 1)
            reason = watchdog.reason
            if reason is not None:
                raise ProviderError(reason)
            if not line:
                break
            parse_error = None
            try:
                items = state.feed(line)
            except ProviderError as exc:
                parse_error = str(exc)  # static parser message
            if parse_error is not None:
                raise ProviderError(parse_error)
            for item in items:
                yield item
        _wait_exit(proc, watchdog, deadline, clock)
        reason = watchdog.reason
        if reason is not None:
            raise ProviderError(reason)
        status = _status_error(proc.returncode)
        if status is not None:
            raise ProviderError(status)
        parse_error = None
        try:
            items = state.finish()
        except ProviderError as exc:
            parse_error = str(exc)
        if parse_error is not None:
            raise ProviderError(parse_error)
        for item in items:
            yield item
    finally:
        _cleanup(proc, watchdog)
