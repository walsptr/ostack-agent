"""The Claude CLI's own login, used by ``ostack-agent login`` and ``logout``.

``ostack-agent login`` (on a terminal) hands the terminal to ``claude auth
login``: the Claude CLI shows its own sign-in URL, asks for the code itself
and stores its own credentials (``~/.claude/.credentials.json`` of this
user, refreshed by the CLI). ``ostack-agent`` never reads the output of
that process, never sees the code or a token and keeps nothing; afterwards
it only asks ``claude auth status`` whether the CLI is logged in.

Every process is started with a fixed argv list (an absolute ``claude``
path plus fixed words), no shell, ``cwd`` ``/`` and the environment of
:func:`auth_env` (the OpenStack secret variables removed, the token
variable of the pasted-token flow removed so the CLI's own login counts).

* :func:`login` runs ``claude auth login`` on the caller's terminal
  (stdin/stdout/stderr inherited) and returns its exit status, or
  :data:`CANCELLED`/:data:`TIMED_OUT`. The child shares the caller's
  foreground process group (it reads the terminal), so Ctrl-C reaches it
  directly; it is always waited for, and sent SIGTERM then SIGKILL (the
  child only) when it outlives a cancel or the timeout, with further
  Ctrl-C ignored while it is ended.
* :func:`logged_in` runs ``claude auth status`` (stdin ``/dev/null``,
  stderr discarded, at most :data:`MAX_STATUS_BYTES` of stdout) and
  returns the boolean ``loggedIn`` of its JSON, or ``None`` when that
  cannot be told (fail closed: ``None`` is never "logged in").
* :func:`logout` runs ``claude auth logout`` (no input, output discarded)
  and returns whether it exited 0.

No function raises for anything the child does; only an argument that is
not an absolute path raises ``ValueError`` with a fixed message. Read tool
modules never import this module.
"""

import json
import os
import signal
import subprocess  # nosec B404  # fixed argv lists, no shell
from contextlib import suppress
from typing import Any, Callable, Dict, Mapping, Optional, Tuple, Union

from ostack_agent.launcher import launch_env

#: Returned by :func:`login` after Ctrl-C.
CANCELLED = "cancelled"
#: Returned by :func:`login` when ``claude auth login`` ran too long.
TIMED_OUT = "timed_out"
#: Total time of ``claude auth login`` (the operator logs in in a browser).
LOGIN_TIMEOUT_S = 900.0
#: Time of ``claude auth status`` and ``claude auth logout``.
QUICK_TIMEOUT_S = 30.0
#: Bytes of ``claude auth status`` stdout looked at.
MAX_STATUS_BYTES = 64 * 1024
#: Wait after SIGTERM before SIGKILL, in seconds.
KILL_WAIT_S = 5.0
#: Removed from the environment of every ``claude auth`` child: a pasted
#: token there would hide the CLI's own login state.
TOKEN_ENV_VARS = ("CLAUDE_CODE_OAUTH_TOKEN",)

INVALID_PATH = "claude auth: claude path must be an absolute path"

# Injection point for tests; resolved at call time.
popen: Callable[..., Any] = subprocess.Popen


def auth_env(environ: Mapping[str, str]) -> Dict[str, str]:
    """:func:`ostack_agent.launcher.launch_env` without :data:`TOKEN_ENV_VARS`."""
    env = launch_env(environ)
    for name in TOKEN_ENV_VARS:
        env.pop(name, None)
    return env


def _check(claude: object) -> str:
    if type(claude) is not str or "\0" in claude or not os.path.isabs(claude):
        raise ValueError(INVALID_PATH)
    return claude


def _end(proc: Any) -> None:
    """SIGTERM, then SIGKILL, the process group of ``proc``; always waited for."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if proc.poll() is not None:
            return
        with suppress(OSError):
            os.killpg(proc.pid, sig)
        with suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=KILL_WAIT_S)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=KILL_WAIT_S)


def login(
    claude: str, env: Mapping[str, str], timeout_s: float = LOGIN_TIMEOUT_S
) -> Union[int, str]:
    """Run ``claude auth login`` on this terminal; exit status, :data:`CANCELLED`
    or :data:`TIMED_OUT` (``-1`` when it cannot be started)."""
    path = _check(claude)
    try:
        proc = popen(  # fixed argv list, shell=False, inherited terminal
            [path, "auth", "login"],
            cwd="/",
            env=dict(env),
            shell=False,
            close_fds=True,
        )
    except (OSError, ValueError):
        return -1
    try:
        return int(proc.wait(timeout=timeout_s))
    except subprocess.TimeoutExpired:
        _end_child(proc)
        return TIMED_OUT
    except KeyboardInterrupt:
        # Ctrl-C reached the child too (same foreground group): let it exit.
        try:
            proc.wait(timeout=KILL_WAIT_S)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            _end_child(proc)
        return CANCELLED


def _end_child(proc: Any) -> None:
    """End ``proc`` (it shares our process group: signal the child only).

    Ctrl-C is ignored meanwhile, so a second one cannot leave the child
    running or unreaped; the previous SIGINT handler is restored after.
    """
    previous = _ignore_sigint()
    try:
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if proc.poll() is not None:
                return
            with suppress(OSError):
                proc.send_signal(sig)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=KILL_WAIT_S)
    finally:
        _restore_sigint(previous)


def _ignore_sigint() -> Any:
    """Ignore SIGINT (main thread only); the previous handler or None."""
    try:
        return signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, OSError):
        return None


def _restore_sigint(previous: Any) -> None:
    if previous is not None:
        with suppress(ValueError, OSError):
            signal.signal(signal.SIGINT, previous)


def _quick(
    path: str, word: str, env: Mapping[str, str], capture: bool
) -> Optional[Tuple[int, bytes]]:
    """Run ``claude auth <word>`` without input; ``(exit status, stdout)``
    (at most :data:`MAX_STATUS_BYTES`) or None (not started, timed out)."""
    try:
        proc = popen(  # fixed argv list, shell=False
            [path, "auth", word],
            cwd="/",
            env=dict(env),
            shell=False,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except (OSError, ValueError):
        return None
    try:
        out = b""
        if capture:
            out, _ = proc.communicate(timeout=QUICK_TIMEOUT_S)
        else:
            proc.wait(timeout=QUICK_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        _end(proc)
        return None
    except BaseException:
        _end(proc)
        raise
    return int(proc.returncode), (out or b"")[:MAX_STATUS_BYTES]


def logged_in(claude: str, env: Mapping[str, str]) -> Optional[bool]:
    """``loggedIn`` of ``claude auth status``: True, False or None (unknown)."""
    done = _quick(_check(claude), "status", env, capture=True)
    if done is None or done[0] not in (0, 1):
        return None
    try:
        data = json.loads(done[1].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    value = data.get("loggedIn") if isinstance(data, dict) else None
    return value if isinstance(value, bool) else None


def logout(claude: str, env: Mapping[str, str]) -> bool:
    """Run ``claude auth logout``; True when it exited 0."""
    done = _quick(_check(claude), "logout", env, capture=False)
    return done is not None and done[0] == 0
