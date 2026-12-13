"""Run ``claude setup-token`` on a pseudo terminal and return its token.

Used by the one-step ``ostack-agent login`` (:func:`ostack_agent.agent_cli.login`,
through its ``setup_token_run`` hook). :func:`run_setup_token` starts
``[claude_path, "setup-token"]`` on a pty of its own, waits until the pure
parser :mod:`ostack_agent.setup_token` finds the login URL in the output,
hands the URL to ``on_url``, asks ``read_code`` for the authorization code
the operator pastes, writes that code (followed by ``\\r``, the Enter key)
to the pty and then waits for the parser to find the one token. The token
is only returned to the caller in a :class:`SetupTokenResult`; it is never
printed, logged, written to a file or put in an exception.

The output is replayed on a virtual terminal of the pty size
(:func:`ostack_agent.setup_token.screen_text`: the Claude CLI draws its
screen with cursor moves, not plain lines) and the URL and the token are
taken from that screen text. A token is only accepted when it is the one
token on the screen and the last word of its row
(:func:`~ostack_agent.setup_token.find_screen_token`), was not on the
screen before the code was written (output already waiting on the pty is
read first), is not part of the code, and every token piece of the raw
output is a prefix of it (:func:`~ostack_agent.setup_token.stream_agrees`:
a different token printed and erased again still refuses). When a fixed
refusal text of the CLI (:data:`CODE_REFUSED_TEXTS`) appears after the
code, the run ends at once with ``code_refused``; after the code the CLI
has at most :data:`AFTER_CODE_TIMEOUT_S` seconds. A code that contains
:data:`ostack_agent.setup_token.TOKEN_PREFIX` is refused
before anything is written, and a token that is part of the code is never
returned, so an echo of a pasted token is not taken for the program's
token. The output is scanned again only when new bytes arrived (plus once
at end of output and once after the exit grace time).

Security and robustness properties:

- argv is exactly ``[claude_path, "setup-token"]`` with an absolute path, no
  shell, ``close_fds``, ``cwd="/"``; the code is only written to the pty,
  never an argv element or an environment value;
- the environment is one checked copy of the caller's
  (:func:`ostack_agent.launcher.child_env_copy`); any
  :data:`~ostack_agent.launcher.SECRET_ENV_VARS` entry is refused, the same
  check as the claude-code process runner;
- the pty is fixed at :data:`WINDOW_ROWS` x :data:`WINDOW_COLS` so a long URL
  or token is not wrapped by the program; local echo is off, so the code is
  not echoed back by the terminal driver;
- ``claude`` runs in a new session (its own process group); the leader is
  never reaped while the run is going on: its exit is seen with
  ``waitid(..., WNOWAIT)``, which leaves it a zombie, so its pid (the
  process group id) cannot be reused. Every exit path (token, unexpected
  output, timeout, ``KeyboardInterrupt``, an exception in a callback) then
  sends SIGTERM to the whole group, waits briefly, sends SIGKILL to the
  group, and only then reaps the leader and closes both pty fds; the group
  is signalled also when the leader already exited on its own, so a
  process it left behind in the group does not survive the run, and never
  after the leader is reaped;
- one total deadline (``timeout_s``, injected ``clock``); waiting for the
  exit status after the end of output is bounded by it too; output larger than
  :data:`ostack_agent.setup_token.MAX_SCAN_BYTES` ends the run
  (``too_much_output``), it is never truncated;
- the output buffer (a ``bytearray``) is overwritten with zero bytes and
  emptied before the function returns.

The function never raises for anything the child or the callbacks do; only
invalid arguments of the caller raise ``TypeError``/``ValueError`` with a
fixed message that echoes nothing. Read tool modules never import this
module.
"""

import fcntl
import math
import os
import select
import signal
import struct
import subprocess  # nosec B404  # fixed argv list, no shell (see _spawn)
import termios
import time
from contextlib import suppress
from typing import Any, Callable, Mapping, Optional, Tuple

from ostack_agent import setup_token
from ostack_agent.launcher import child_env_copy, secret_env_names

OK = "ok"
NO_URL = "no_url"
NO_TOKEN = "no_token"  # noqa: S105  # nosec B105  # an outcome name, not a secret
INVALID_CODE = "invalid_code"
TIMEOUT = "timeout"
CANCELLED = "cancelled"
FAILED = "failed"
TOO_MUCH_OUTPUT = "too_much_output"
CODE_REFUSED = "code_refused"
OUTCOMES = frozenset(
    {OK, NO_URL, NO_TOKEN, INVALID_CODE, CODE_REFUSED, TIMEOUT, CANCELLED, FAILED, TOO_MUCH_OUTPUT}
)

DEFAULT_TIMEOUT_S = 600.0
MAX_TIMEOUT_S = 1800.0
MAX_CODE_CHARS = 512
# Fixed pty size: wide enough that a URL or token is never wrapped.
WINDOW_ROWS = 50
WINDOW_COLS = 1000
READ_CHUNK = 4096
# select() poll interval, in seconds.
POLL_S = 0.05
# After the token: time the child gets to exit on its own.
EXIT_GRACE_S = 3.0
# After the code was written: time the CLI gets to print the token (it only
# exchanges the code once; a few seconds is normal). Bounded by the total
# deadline too.
AFTER_CODE_TIMEOUT_S = 120.0
# Fixed texts the CLI shows when it refuses the code; it then waits for
# Enter ("Press Enter to retry") instead of exiting, so the run ends at once
# with ``code_refused`` when one of them appears after the code.
CODE_REFUSED_TEXTS = (
    "OAuth error",
    "Press Enter to retry",
    "Couldn't finish signing in",
    "Sign-in request failed",
)
# Process shutdown waits, in seconds.
TERMINATE_WAIT_S = 2.0
KILL_WAIT_S = 5.0

INVALID_PATH = "setup-token: claude path must be an absolute path"
INVALID_TIMEOUT = "setup-token: invalid timeout"
INVALID_CALLBACK = "setup-token: on_url, read_code and clock must be callable"
ENV_REFUSED = "setup-token: OpenStack secret variables must not be passed to claude"

# Injection points for tests; resolved at call time. Only ever called with the
# pid of a process this module started and has not reaped.
killpg: Callable[[int, int], None] = os.killpg
waitid: Callable[..., Any] = os.waitid

# State of the process group leader, seen without reaping it.
_RUNNING = "running"
_EXITED = "exited"  # exited, not reaped yet (a zombie): its pid is still held
_GONE = "gone"  # reaped (or not ours): its pid must never be signalled


class SetupTokenResult:
    """Outcome of one run; ``token`` is set only when ``outcome`` is ``ok``.

    ``repr``/``str`` show the outcome only, never the token.
    """

    __slots__ = ("_outcome", "_token")

    def __init__(self, outcome: str, token: Optional[str] = None) -> None:
        if outcome not in OUTCOMES:
            raise ValueError("setup-token: unknown outcome")
        self._outcome = outcome
        self._token = token if outcome == OK else None

    @property
    def outcome(self) -> str:
        return self._outcome

    @property
    def token(self) -> Optional[str]:
        return self._token

    def __repr__(self) -> str:
        return f"SetupTokenResult(outcome={self._outcome!r})"

    __str__ = __repr__


class _Cancelled(Exception):
    """Internal: the run was interrupted (``KeyboardInterrupt``)."""


def _now(clock: Callable[[], float]) -> float:
    """``clock()``, or ``inf`` (deadline passed) if it raises or is not finite."""
    try:
        value = clock()
    except KeyboardInterrupt:
        raise
    except Exception:  # an injected clock must never break the run
        return math.inf
    if type(value) not in (int, float) or not math.isfinite(value):
        return math.inf
    return float(value)


def _validate(claude_path: Any, timeout_s: Any, callbacks: tuple) -> float:
    if type(claude_path) is not str or "\0" in claude_path or not os.path.isabs(claude_path):
        raise ValueError(INVALID_PATH)
    if type(timeout_s) not in (int, float):
        raise ValueError(INVALID_TIMEOUT)
    value = float(timeout_s)
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT_S:
        raise ValueError(INVALID_TIMEOUT)
    if not all(callable(cb) for cb in callbacks):
        raise TypeError(INVALID_CALLBACK)
    return value


def _valid_code(code: object) -> bool:
    """A code is 1..MAX_CODE_CHARS printable ASCII characters, no space.

    A code that contains the token prefix is refused: an echo of it could
    otherwise be read back as the program's token.
    """
    return (
        type(code) is str
        and 0 < len(code) <= MAX_CODE_CHARS
        and all("!" <= ch <= "~" for ch in code)
        and setup_token.TOKEN_PREFIX not in code
    )


def _wipe(buf: bytearray) -> None:
    buf[:] = bytes(len(buf))
    del buf[:]


def _prepare_slave(slave: int) -> None:
    """Fixed window size and no local echo on the pty."""
    size = struct.pack("HHHH", WINDOW_ROWS, WINDOW_COLS, 0, 0)
    fcntl.ioctl(slave, termios.TIOCSWINSZ, size)
    attrs = termios.tcgetattr(slave)
    attrs[3] &= ~(termios.ECHO | termios.ECHONL)
    termios.tcsetattr(slave, termios.TCSANOW, attrs)


def _spawn(popen: Callable[..., Any], claude_path: str, env: dict, slave: int) -> Any:
    # Fixed two-element argv with an absolute path, no shell.
    return popen(  # fixed argv list, shell=False
        [claude_path, "setup-token"],
        cwd="/",
        env=env,
        shell=False,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        start_new_session=True,
    )


def _leader(proc: Any) -> Tuple[str, bool]:
    """``(state, clean_exit)`` of the leader, without reaping it.

    ``clean_exit`` is ``True`` only for an exit with status 0. An unknown
    status (a pid that is not ours any more) is never a clean exit.
    """
    if getattr(proc, "returncode", None) is not None:
        return _GONE, proc.returncode == 0
    pid = getattr(proc, "pid", None)
    if type(pid) is not int or pid <= 1:
        return _GONE, False
    try:
        info = waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:  # reaped elsewhere: never signal that pid
        return _GONE, False
    except OSError:
        return _RUNNING, False
    if info is None:
        return _RUNNING, False
    clean = info.si_code == os.CLD_EXITED and info.si_status == 0
    return _EXITED, clean


def _signal(proc: Any, sig: int) -> None:
    """Send ``sig`` to the group led by ``proc`` while the leader is not reaped.

    The group is signalled also after the leader exited (it is a zombie
    then, its pid still held), so processes it left in the group get the
    signal too. If the group cannot be signalled (``ESRCH``/``EPERM``) and
    the leader still runs, the leader alone is signalled.
    """
    state, _ = _leader(proc)
    if state == _GONE:
        return
    try:
        killpg(proc.pid, sig)
        return
    except OSError:
        pass
    if state == _RUNNING:
        with suppress(OSError):
            os.kill(proc.pid, sig)


def _wait_exit(proc: Any, timeout: float) -> bool:
    """Wait at most ``timeout`` seconds for the leader to exit, without
    reaping it; ``True`` once it exited (or is gone)."""
    end = time.monotonic() + max(0.0, timeout)
    while True:
        if _leader(proc)[0] != _RUNNING:
            return True
        left = end - time.monotonic()
        if not left > 0:
            return False
        time.sleep(min(POLL_S, left))


def _reap(proc: Any) -> None:
    """Reap the leader once it exited; a leader that still runs after
    SIGKILL and the kill wait is left (bounded, like before)."""
    if _leader(proc)[0] == _EXITED:
        proc.wait()
    elif proc.returncode is None:
        with suppress(OSError):
            proc.poll()


def _end_process(proc: Any) -> None:
    """SIGTERM the group, wait, SIGKILL the group, wait, then reap.

    Both signals go to the group before the leader is reaped, also when the
    leader already exited on its own. A ``KeyboardInterrupt`` during the
    polite part skips straight to the kill; the process is always reaped
    (when it exited) before this returns.
    """
    interrupted = False
    try:
        _signal(proc, signal.SIGTERM)
        _wait_exit(proc, TERMINATE_WAIT_S)
    except KeyboardInterrupt:
        interrupted = True
    while True:
        try:
            _signal(proc, signal.SIGKILL)
            _wait_exit(proc, KILL_WAIT_S)
            _reap(proc)
            break
        except KeyboardInterrupt:
            interrupted = True
    if interrupted:
        raise _Cancelled()


def _write_all(fd: int, data: bytes) -> bool:
    view = memoryview(data)
    try:
        while view:
            written = os.write(fd, view)
            view = view[written:]
    except OSError:
        return False
    return True


class _Run:
    """State of one run; all child output stays in ``buf``."""

    def __init__(self, proc: Any, master: int, clock: Callable[[], float], deadline: float):
        self.proc = proc
        self.master = master
        self.clock = clock
        self.deadline = deadline
        self.buf = bytearray()
        self.eof = False
        # Length of ``buf`` at the last scan.
        self.scanned = 0

    def read(self, until: float) -> Optional[str]:
        """Read what is available before ``until``.

        Returns ``TOO_MUCH_OUTPUT`` when the buffer passes the scan limit,
        else ``None``. Sets ``eof`` when the pty is closed on the child side.
        """
        remaining = until - _now(self.clock)
        if not remaining > 0:
            return None
        ready, _, _ = select.select([self.master], [], [], min(POLL_S, remaining))
        if not ready:
            if _leader(self.proc)[0] != _RUNNING:
                # Exited and nothing left to read (a leftover holder of the
                # slave side does not keep the run alive).
                self.eof = True
            return None
        return self._read_chunk()

    def drain(self) -> Optional[str]:
        """Read, without waiting, everything already waiting on the pty."""
        while not self.eof:
            ready, _, _ = select.select([self.master], [], [], 0)
            if not ready:
                return None
            problem = self._read_chunk()
            if problem:
                return problem
        return None

    def _read_chunk(self) -> Optional[str]:
        try:
            data = os.read(self.master, READ_CHUNK)
        except OSError:  # EIO: every slave fd is closed
            data = b""
        if not data:
            self.eof = True
            return None
        self.buf += data
        if len(self.buf) > setup_token.MAX_SCAN_BYTES:
            return TOO_MUCH_OUTPUT
        return None

    def text(self) -> Optional[str]:
        """Visible text of the virtual screen after all output so far."""
        return setup_token.screen_text(self.buf, WINDOW_ROWS, WINDOW_COLS)

    def text_before(self, offset: int) -> Optional[str]:
        """Visible text of the screen after the first ``offset`` bytes."""
        head = self.buf[:offset]
        try:
            return setup_token.screen_text(head, WINDOW_ROWS, WINDOW_COLS)
        finally:
            _wipe(head)

    def should_scan(self) -> bool:
        """True when bytes arrived since the last scan, or at end of output."""
        if len(self.buf) == self.scanned and not self.eof:
            return False
        self.scanned = len(self.buf)
        return True

    def token_after(self, before: Optional[str], code: str, screen: Optional[str]) -> Optional[str]:
        """The one token on ``screen`` (the screen text now), when it was not
        on the screen before the code was written (``before``) and is not
        part of ``code``, else ``None``."""
        if before is None or screen is None:
            return None
        token = setup_token.find_screen_token(screen)
        if token is None or token in code or token in before:
            return None
        if not setup_token.stream_agrees(setup_token.clean_output(self.buf), token):
            return None
        return token

    def code_refused(self, before: Optional[str], text: Optional[str]) -> bool:
        """True when a :data:`CODE_REFUSED_TEXTS` text appears on the screen
        ``text`` more often than before the code was written."""
        if text is None or before is None:
            return False
        return any(text.count(item) > before.count(item) for item in CODE_REFUSED_TEXTS)

    def expired(self) -> bool:
        return not _now(self.clock) < self.deadline

    def exit_outcome(self, empty: str) -> str:
        """``empty`` after a normal exit, ``failed`` after a failed one.

        Waits (without reaping) at most ``min(KILL_WAIT_S, time left before
        the deadline)`` for the exit; a leader still running then gives
        ``timeout``.
        """
        left = self.deadline - _now(self.clock)
        budget = min(KILL_WAIT_S, left) if left > 0 else 0.0
        if not _wait_exit(self.proc, budget):
            return TIMEOUT
        _, clean = _leader(self.proc)
        return empty if clean else FAILED

    def wipe(self) -> None:
        _wipe(self.buf)


def _wait_url(run: _Run) -> Tuple[Optional[str], Optional[str]]:
    while True:
        if run.expired():
            return TIMEOUT, None
        problem = run.read(run.deadline)
        if problem:
            return problem, None
        if run.should_scan():
            url = setup_token.find_login_url(run.text())
            if url is not None:
                return None, url
        if run.eof:
            return run.exit_outcome(NO_URL), None


def _wait_token(run: _Run, before: Optional[str], code: str) -> Tuple[Optional[str], Optional[str]]:
    while True:
        if run.expired():
            return TIMEOUT, None
        problem = run.read(run.deadline)
        if problem:
            return problem, None
        if run.should_scan():
            screen = run.text()  # rendered once per scan
            if run.token_after(before, code, screen) is not None:
                break
            if run.code_refused(before, screen):
                return CODE_REFUSED, None
        if run.eof:
            return run.exit_outcome(NO_TOKEN), None
    # Token seen: let the child finish (bounded), keep reading so that a
    # second, different token printed later still fails closed.
    grace_end = min(_now(run.clock) + EXIT_GRACE_S, run.deadline)
    while not run.eof and _now(run.clock) < grace_end:
        problem = run.read(grace_end)
        if problem:
            return problem, None
    token = run.token_after(before, code, run.text())
    if token is None:
        return NO_TOKEN, None
    return OK, token


def _session(
    run: _Run, on_url: Callable[[str], Any], read_code: Callable[[], Any]
) -> Tuple[Optional[str], Optional[str]]:
    outcome, url = _wait_url(run)
    if outcome is not None:
        return outcome, None
    on_url(url)
    code = read_code()
    if not _valid_code(code):
        return INVALID_CODE, None
    if run.expired():
        return TIMEOUT, None
    # Output printed before the code is never where the token comes from:
    # read what is already waiting, then remember where the code was written.
    problem = run.drain()
    if problem:
        return problem, None
    before = run.text_before(len(run.buf))
    _write_all(run.master, code.encode("ascii") + b"\r")
    # The token must follow soon; the total deadline still applies.
    run.deadline = min(run.deadline, _now(run.clock) + AFTER_CODE_TIMEOUT_S)
    # A failed write (child gone) shows up as EOF in _wait_token.
    return _wait_token(run, before, code)


def run_setup_token(
    claude_path: str,
    env: Mapping[str, str],
    on_url: Callable[[str], Any],
    read_code: Callable[[], Any],
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    clock: Callable[[], float] = time.monotonic,
    popen: Callable[..., Any] = subprocess.Popen,
) -> SetupTokenResult:
    """Run ``claude setup-token`` on a pty; see the module docstring.

    ``on_url(url)`` is called exactly once with the login URL; ``read_code()``
    is then called once in the calling thread and must return the code. The
    total deadline is checked again when ``read_code`` returns, so a code
    read after the deadline is never written. ``KeyboardInterrupt`` anywhere
    (also inside a callback) gives ``cancelled``; any other exception of a
    callback gives ``failed``.
    """
    timeout = _validate(claude_path, timeout_s, (on_url, read_code, clock, popen))
    clean_env = child_env_copy(env)
    if secret_env_names(clean_env):
        raise ValueError(ENV_REFUSED)

    outcome = FAILED
    token: Optional[str] = None
    master = slave = -1
    proc: Any = None
    run: Optional[_Run] = None
    try:
        try:
            start = _now(clock)
            if start == math.inf:
                return SetupTokenResult(TIMEOUT)
            master, slave = os.openpty()
            _prepare_slave(slave)
            proc = _spawn(popen, claude_path, clean_env, slave)
            os.close(slave)
            slave = -1
            run = _Run(proc, master, clock, start + timeout)
            outcome, token = _session(run, on_url, read_code)
        except KeyboardInterrupt:
            outcome, token = CANCELLED, None
        except Exception:  # spawn/callback failure: fixed outcome
            outcome, token = FAILED, None
        finally:
            try:
                if proc is not None:
                    _end_process(proc)
            finally:
                for fd in (slave, master):
                    if fd >= 0:
                        with suppress(OSError):
                            os.close(fd)
                if run is not None:
                    run.wipe()
    except _Cancelled:
        outcome, token = CANCELLED, None
    except KeyboardInterrupt:
        outcome, token = CANCELLED, None
    return SetupTokenResult(outcome, token)
