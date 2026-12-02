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
- every error is a :class:`~ostack_agent.agent.provider.ProviderError` with
  a fixed message (no question, no output, no path, no environment value),
  raised outside ``except`` blocks so no exception is chained.

The generator should be exhausted or closed (``contextlib.closing``) by the
caller; process cleanup runs in its ``finally``.

This module lives outside ``providers/`` and ``agent/`` (both are kept free
of ``os``/``subprocess``). Read tool modules, ``agent/`` and ``providers/``
never import it.
"""

import math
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
        """Trip now if the deadline passed or cancel is set; return the reason."""
        if self._reason is None:
            if self._cancel is not None and self._cancel.is_set():
                self.trip(CANCELLED)
            elif self._clock() >= self._deadline:
                self.trip(TIMED_OUT)
        return self._reason

    def trip(self, reason: str) -> None:
        """Record ``reason`` (first one wins) and kill the process."""
        with self._lock:
            if self._reason is None:
                self._reason = reason
        with suppress(OSError):
            self._proc.kill()

    def _run(self) -> None:
        while not self._stop.wait(POLL_S):
            if self.check() is not None:
                return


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
    if any(name in env for name in SECRET_ENV_VARS):
        raise ValueError(ENV_REFUSED)
    clean = dict(env)
    if not all(type(k) is str and type(v) is str for k, v in clean.items()):
        raise TypeError("env must map str to str")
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
    remaining = deadline - clock()
    if remaining <= 0:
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
    """Stop the watchdog, end and reap the process, close the pipes."""
    watchdog.stop()
    try:
        if proc.poll() is None:
            with suppress(OSError):
                proc.terminate()
            try:
                proc.wait(timeout=TERMINATE_WAIT_S)
            except subprocess.TimeoutExpired:
                with suppress(OSError):
                    proc.kill()
                with suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=KILL_WAIT_S)
    finally:
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                with suppress(OSError, ValueError):
                    pipe.close()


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
    deadline = clock() + timeout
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
