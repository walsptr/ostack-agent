"""Tests for the ``claude`` process group (TUI part 4c-2a).

``claude`` starts in a new session (``start_new_session=True``) so timeout,
cancel, ``close()``, a dropped session turn and ``KeyboardInterrupt`` end
the whole group, including the tools it started. The real-process tests use
a fake ``claude`` in ``tmp_path`` that starts one long-sleeping child, writes
the child's pid to a file before its first output line, then hangs.
Every test is bounded in time; a child that survives is killed at teardown.
"""

import contextlib
import gc
import io
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest

from ostack_agent import claude_runner
from ostack_agent.agent.provider import ProviderError
from ostack_agent.claude_runner import (
    CANCELLED,
    TIMED_OUT,
    ClaudeCodeSession,
    run_stream,
)
from ostack_agent.launcher import Preflight
from ostack_agent.providers.claude_code import SessionInfo
from tests.test_claude_runner import (
    FIXTURES,
    QUESTION,
    FakeProc,
    Recorder,
    _assert_clean,
    _direct,
    _env,
    _fixture_lines,
    _run,
    _watchdogs,
)
from tests.test_claude_runner import fake as fake  # noqa: F401  # pytest fixture

CHILD_MARK = "ostack-test-group-child"
DEAD_WITHIN_S = 5.0

GROUP_CLAUDE = r"""
import json
import os
import subprocess
import sys
import time

child = subprocess.Popen(
    [sys.executable, "-I", "-c", "import time; time.sleep(60)  # MARK"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
target = os.environ["FAKE_CHILD"]
with open(target + ".tmp", "w", encoding="utf-8") as handle:
    handle.write(str(child.pid))
os.replace(target + ".tmp", target)
sys.stdin.buffer.read()
init = {"type": "system", "subtype": "init", "session_id": os.environ["FAKE_SID"], "model": "m"}
sys.stdout.buffer.write(json.dumps(init).encode("utf-8") + b"\n")
sys.stdout.buffer.flush()
time.sleep(60)
""".replace("MARK", CHILD_MARK)

SID = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


class Group:
    """Fake ``claude`` that leaves a child behind unless its group is ended."""

    def __init__(self, tmp_path: Path) -> None:
        root = tmp_path / "deploy"
        (root / "runtime").mkdir(parents=True)
        profile = root / "runtime" / "claude-settings.json"
        profile.write_text("{}", encoding="utf-8")
        binary = tmp_path / "bin" / "claude"
        binary.parent.mkdir()
        binary.write_text(f"#!{sys.executable} -I\n" + GROUP_CLAUDE, encoding="utf-8")
        binary.chmod(0o755)
        self.pre = Preflight(claude=str(binary), profile=str(profile), deploy_root=str(root))
        self.child_file = tmp_path / "child.pid"
        self.env = {"FAKE_CHILD": str(self.child_file), "FAKE_SID": SID, "LC_ALL": "C"}
        self.rec = Recorder()

    def child_pid(self) -> int:
        return int(self.child_file.read_text(encoding="utf-8"))


def _state(pid: int) -> Optional[str]:
    """Process state letter from ``/proc/<pid>/stat``, ``None`` if gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return None
    return stat.rsplit(")", 1)[1].split()[0]


def _is_our_child(pid: int) -> bool:
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return CHILD_MARK.encode() in cmdline


def _dead(pid: int, within: float = DEAD_WITHIN_S) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        state = _state(pid)
        if state is None or state == "Z":
            return True
        time.sleep(0.02)
    return False


@pytest.fixture()
def group(tmp_path: Path) -> Iterator[Group]:
    if not Path("/proc/self/stat").exists():
        pytest.skip("needs /proc")
    g = Group(tmp_path)
    try:
        yield g
    finally:
        # Never leave the fake's child running, whatever the test did.
        if g.child_file.exists():
            pid = g.child_pid()
            if _is_our_child(pid) and _state(pid) not in (None, "Z"):
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        for proc in g.rec.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)


def _first(gen: Any) -> None:
    """Read up to the ``SessionInfo`` (the child pid file exists by then)."""
    assert isinstance(next(gen), SessionInfo)


class _InterruptSecondRead(io.RawIOBase):
    """stdout wrapper: the first readline is real, the second raises Ctrl-C."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.reads = 0

    def readline(self, limit: int = -1) -> bytes:  # type: ignore[override]
        self.reads += 1
        if self.reads > 1:
            raise KeyboardInterrupt
        return self.real.readline(limit)

    def close(self) -> None:
        self.real.close()
        super().close()


class KillpgLog:
    """Records ``killpg`` calls; delegates to the real one when ``real``."""

    def __init__(self, real: bool = True, error: Optional[BaseException] = None) -> None:
        self.calls: List[Tuple[int, int]] = []
        self.real = real
        self.error = error

    def __call__(self, pgid: int, sig: int) -> None:
        self.calls.append((pgid, sig))
        if self.error is not None:
            raise self.error
        if self.real:
            os.killpg(pgid, sig)


# --------------------------------------------------------------------------
# 1. new session / process group
# --------------------------------------------------------------------------


def test_popen_gets_start_new_session(fake: Preflight) -> None:  # noqa: F811
    calls: List[Dict[str, Any]] = []
    proc = FakeProc(_fixture_lines())

    def popen(argv: List[str], **kwargs: Any) -> FakeProc:
        calls.append(kwargs)
        return proc

    with contextlib.closing(run_stream(fake, QUESTION, {}, timeout_s=10, popen=popen)) as gen:
        list(gen)
    assert len(calls) == 1
    kwargs = calls[0]
    assert kwargs["start_new_session"] is True
    assert kwargs["shell"] is False and kwargs["close_fds"] is True
    assert kwargs["stderr"] == subprocess.DEVNULL


def test_claude_leads_its_own_process_group(group: Group) -> None:
    gen = _run(group.pre, group.env, popen=group.rec, timeout_s=20)
    with contextlib.closing(gen):
        _first(gen)
        pid = group.rec.procs[0].pid
        assert os.getpgid(pid) == pid
        assert os.getpgid(pid) != os.getpgrp()
        assert os.getpgid(group.child_pid()) == pid  # the tool is in the group
    _assert_clean(group.rec)
    assert _dead(group.child_pid())


# --------------------------------------------------------------------------
# 2. every early end kills the whole group
# --------------------------------------------------------------------------


def test_cancel_kills_the_group(group: Group, monkeypatch: pytest.MonkeyPatch) -> None:
    log = KillpgLog()
    monkeypatch.setattr(claude_runner, "killpg", log)
    cancel = threading.Event()
    gen = _run(group.pre, group.env, popen=group.rec, timeout_s=20, cancel=cancel)
    with pytest.raises(ProviderError) as info:
        with contextlib.closing(gen):
            _first(gen)
            cancel.set()
            next(gen)
    assert str(info.value) == CANCELLED
    _assert_clean(group.rec)
    assert _dead(group.child_pid())
    pid = group.rec.procs[0].pid
    assert log.calls and log.calls[0] == (pid, signal.SIGKILL)


def test_timeout_kills_the_group(group: Group) -> None:
    start = time.monotonic()
    gen = _run(group.pre, group.env, popen=group.rec, timeout_s=2.0)
    with pytest.raises(ProviderError) as info:
        with contextlib.closing(gen):
            _first(gen)
            next(gen)
    assert str(info.value) == TIMED_OUT
    assert time.monotonic() - start < 10
    _assert_clean(group.rec)
    assert _dead(group.child_pid())


def test_close_kills_the_group(group: Group, monkeypatch: pytest.MonkeyPatch) -> None:
    log = KillpgLog()
    monkeypatch.setattr(claude_runner, "killpg", log)
    gen = _run(group.pre, group.env, popen=group.rec, timeout_s=20)
    _first(gen)
    gen.close()
    _assert_clean(group.rec)
    assert _dead(group.child_pid())
    assert log.calls[0] == (group.rec.procs[0].pid, signal.SIGTERM)


def test_keyboard_interrupt_kills_the_group(group: Group) -> None:
    def popen(argv: List[str], **kwargs: Any) -> subprocess.Popen:
        proc = group.rec(argv, **kwargs)
        proc.stdout = _InterruptSecondRead(proc.stdout)  # type: ignore[assignment]
        return proc

    gen = _run(group.pre, group.env, popen=popen, timeout_s=20)
    with pytest.raises(KeyboardInterrupt):
        with contextlib.closing(gen):
            _first(gen)
            next(gen)
    assert group.rec.procs[0].poll() is not None
    assert _watchdogs() == []
    assert _dead(group.child_pid())


def test_closed_session_turn_kills_the_group(group: Group) -> None:
    session = ClaudeCodeSession(group.pre, group.env, timeout_s=20, popen=group.rec)
    turn = session.turn(QUESTION.decode())
    _first(turn)
    turn.close()
    assert session._active is None
    _assert_clean(group.rec)
    assert _dead(group.child_pid())


def test_dropped_session_turn_kills_the_group(group: Group) -> None:
    session = ClaudeCodeSession(group.pre, group.env, timeout_s=20, popen=group.rec)
    turn = session.turn(QUESTION.decode())
    _first(turn)
    del turn
    gc.collect()
    assert session._active is None
    assert _dead(group.rec.procs[0].pid)
    _assert_clean(group.rec)
    assert _dead(group.child_pid())


def test_killpg_failure_falls_back_to_the_leader(
    group: Group, monkeypatch: pytest.MonkeyPatch
) -> None:
    """killpg fails: the leader alone is ended as before, no exception escapes."""
    log = KillpgLog(error=PermissionError(1, "denied"))
    monkeypatch.setattr(claude_runner, "killpg", log)
    gen = _run(group.pre, group.env, popen=group.rec, timeout_s=20)
    _first(gen)
    gen.close()
    _assert_clean(group.rec)
    assert log.calls  # tried the group first
    # Negative control: without the group signal the tool outlives claude
    # (the fixture kills it), so the tests above really need the group kill.
    assert not _dead(group.child_pid(), within=0.5)


# --------------------------------------------------------------------------
# 3. order, guard on reaped leader, watchdog
# --------------------------------------------------------------------------


class PidProc(FakeProc):
    """FakeProc with a pid; ``killpg`` is always faked in these tests."""

    pid = 424242

    def terminate(self) -> None:
        self.actions.append("terminate")  # ignored

    def wait(self, timeout: Optional[float] = None) -> int:
        self.actions.append("wait")
        if self.returncode is None:
            raise subprocess.TimeoutExpired("claude", timeout or 0)
        return self.returncode


def _group_kill(proc: FakeProc) -> Callable[[int, int], None]:
    def killpg(pgid: int, sig: int) -> None:
        proc.actions.append(f"killpg {pgid} {signal.Signals(sig).name}")
        if sig == signal.SIGKILL:
            proc.returncode = -9

    return killpg


def test_cleanup_terminates_then_kills_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = PidProc([])
    monkeypatch.setattr(claude_runner, "killpg", _group_kill(proc))
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    watchdog.start()
    claude_runner._cleanup(proc, watchdog)
    assert proc.actions == ["killpg 424242 SIGTERM", "wait", "killpg 424242 SIGKILL", "wait"]
    assert proc.stdin.closed and proc.stdout.closed
    assert _watchdogs() == []


def test_cleanup_kills_the_group_after_interrupted_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    class Interrupted(PidProc):
        def wait(self, timeout: Optional[float] = None) -> int:
            self.actions.append("wait")
            if self.actions.count("wait") == 1:
                raise KeyboardInterrupt
            return super().wait(timeout)

    proc = Interrupted([])
    monkeypatch.setattr(claude_runner, "killpg", _group_kill(proc))
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    with pytest.raises(KeyboardInterrupt):
        claude_runner._cleanup(proc, watchdog)
    assert proc.actions[0] == "killpg 424242 SIGTERM"
    assert "killpg 424242 SIGKILL" in proc.actions
    assert proc.stdin.closed and proc.stdout.closed


def test_no_group_signal_once_the_leader_is_reaped(monkeypatch: pytest.MonkeyPatch) -> None:
    log = KillpgLog(real=False)
    monkeypatch.setattr(claude_runner, "killpg", log)
    proc = PidProc([])
    proc.returncode = 0
    assert claude_runner._signal_group(proc, signal.SIGKILL) is False
    claude_runner._Watchdog(proc, 1e9, time.monotonic, None).trip(TIMED_OUT)
    claude_runner._cleanup(proc, claude_runner._Watchdog(proc, 1e9, time.monotonic, None))
    assert log.calls == []


def test_watchdog_trip_kills_the_group(monkeypatch: pytest.MonkeyPatch) -> None:
    log = KillpgLog(real=False)
    monkeypatch.setattr(claude_runner, "killpg", log)
    proc = PidProc([])
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    watchdog.trip(CANCELLED)
    assert log.calls == [(424242, signal.SIGKILL)]
    assert "kill" not in proc.actions  # group signal sent, no fallback


# --------------------------------------------------------------------------
# 4. killpg injection and fallback
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error", [ProcessLookupError(3, "x"), PermissionError(1, "y"), OSError(22, "z")]
)
def test_killpg_errors_fall_back(monkeypatch: pytest.MonkeyPatch, error: OSError) -> None:
    log = KillpgLog(real=False, error=error)
    monkeypatch.setattr(claude_runner, "killpg", log)
    proc = PidProc([])
    proc.wait = FakeProc.wait.__get__(proc)  # type: ignore[method-assign]
    proc.terminate = FakeProc.terminate.__get__(proc)  # type: ignore[method-assign]
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    claude_runner._cleanup(proc, watchdog)
    assert log.calls == [(424242, signal.SIGTERM)]
    assert proc.actions == ["terminate", "wait"]

    proc2 = PidProc([])
    claude_runner._Watchdog(proc2, 1e9, time.monotonic, None).trip(TIMED_OUT)
    assert proc2.actions == ["kill"]


@pytest.mark.parametrize("pid", [None, "123", 0, 1, -5, True])
def test_proc_without_valid_pid_uses_fallback(monkeypatch: pytest.MonkeyPatch, pid: Any) -> None:
    log = KillpgLog(real=False)
    monkeypatch.setattr(claude_runner, "killpg", log)

    class Odd(PidProc):
        pass

    Odd.pid = pid  # type: ignore[assignment]
    proc = Odd([])
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    claude_runner._cleanup(proc, watchdog)
    assert proc.actions == ["terminate", "wait", "kill", "wait"]
    assert log.calls == []


def test_killpg_default_is_os_killpg() -> None:
    assert claude_runner.killpg is os.killpg


# --------------------------------------------------------------------------
# 5. normal exit: no group signal
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [None, "4"])
def test_normal_exit_sends_no_group_signal(
    fake: Preflight,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    status: Optional[str],
) -> None:
    log = KillpgLog(real=False)
    monkeypatch.setattr(claude_runner, "killpg", log)
    rec = Recorder()
    fixture = str(FIXTURES / "session_basic.jsonl")
    env = (
        _env("replay", FAKE_FIXTURE=fixture)
        if status is None
        else _env("exit", FAKE_FIXTURE=fixture, FAKE_STATUS=status)
    )
    gen = _run(fake, env, popen=rec)
    if status is None:
        with contextlib.closing(gen):
            assert list(gen) == _direct("session_basic.jsonl")
    else:
        with pytest.raises(ProviderError) as info:
            with contextlib.closing(gen):
                list(gen)
        assert str(info.value) == "claude-code: exited with status 4"
    assert log.calls == []
    _assert_clean(rec)


# --------------------------------------------------------------------------
# 6. _Turn.__del__ -> _finish under the session lock (same thread)
# --------------------------------------------------------------------------


def test_finish_while_session_lock_is_held_does_not_hang(fake: Preflight) -> None:  # noqa: F811
    session = ClaudeCodeSession(fake, {}, timeout_s=10, popen=lambda *a, **k: FakeProc([]))
    turn = session.turn("question")
    done = threading.Event()

    def worker() -> None:
        with session._lock:  # e.g. GC runs a dropped turn's __del__ in here
            session._finish(object(), None)
            turn.close()  # the real token: frees the session
        done.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(2.0)
    assert done.is_set(), "_finish deadlocked under the session lock"
    assert session._active is None


def test_dropped_turn_del_under_session_lock(fake: Preflight) -> None:  # noqa: F811
    session = ClaudeCodeSession(fake, {}, timeout_s=10, popen=lambda *a, **k: FakeProc([]))
    done = threading.Event()

    def worker() -> None:
        turn = session.turn("question")
        with session._lock:
            turn.__del__()
        done.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(2.0)
    assert done.is_set()
    assert session._active is None
