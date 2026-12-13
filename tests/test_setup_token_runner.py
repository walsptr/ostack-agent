"""Tests of setup_token_runner: `claude setup-token` on a pty, fake `claude`."""

import ast
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest

from ostack_agent import launcher, setup_token, setup_token_runner
from ostack_agent.setup_token_runner import (
    CANCELLED,
    CODE_REFUSED,
    ENV_REFUSED,
    FAILED,
    INVALID_CALLBACK,
    INVALID_CODE,
    INVALID_PATH,
    INVALID_TIMEOUT,
    NO_TOKEN,
    NO_URL,
    OK,
    OUTCOMES,
    TIMEOUT,
    TOO_MUCH_OUTPUT,
    SetupTokenResult,
    run_setup_token,
)

PKG = Path(setup_token_runner.__file__).resolve().parent
MODULE = PKG / "setup_token_runner.py"

TOKEN = "sk-ant-oat01-LEAKMARK0123456789abcdefABCDEF_-xyz"  # noqa: S105 - fake value
TOKEN2 = "sk-ant-oat01-OTHERMARK0123456789abcdefABCDEF-xyz"  # noqa: S105 - fake value
URL = "https://claude.ai/oauth/authorize?code=true&client_id=fake-id&state=LEAKSTATE"
CODE = "CODEMARK-abc123#state-XYZ"

FAKE = r"""#!{python}
import os, signal, sys, termios, time

TOKEN = {token!r}
TOKEN2 = {token2!r}
URL = {url!r}
CODE = {code!r}
ESC = "\x1b"
mode = os.environ.get("FAKE_MODE", "ok")


def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


def show_url():
    link = ESC + "]8;;" + URL + ESC + "\\" + URL + ESC + "]8;;" + ESC + "\\"
    out(ESC + "[2J" + ESC + "[1;34mBrowser didn't open? Use the url below:" + ESC + "[0m\n")
    out(link + "\n\n" + ESC + "[?25lPaste code here if prompted > ")


def read_code():
    return sys.stdin.readline().rstrip("\n")


if mode == "ok":
    show_url()
    line = read_code()
    attrs = termios.tcgetattr(0)
    good = (
        line == CODE
        and sys.argv[1:] == ["setup-token"]
        and os.isatty(0)
        and os.get_terminal_size(1).columns == 1000
        and not attrs[3] & termios.ECHO
        and os.getcwd() == "/"
        and os.getsid(0) == os.getpid()
    )
    if not good:
        out("unexpected\n")
        sys.exit(5)
    out("\n" + ESC + "[32mLong-lived token:" + ESC + "[0m\n\n" + TOKEN + "\n\nStore it safely.\n")
    sys.exit(0)
elif mode == "ink":
    # R5-1b: like the Ink renderer of the Claude CLI 2.1.3xx: cursor moves
    # instead of spaces, a spinner frame redrawn in place, and the token row
    # written as a diff of an earlier frame that already held part of it.
    show_url()
    read_code()
    out(ESC + "[?2004h" + ESC + "[?25l" + ESC + "[2K" + ESC + "[G")
    out("\u2722 Finishing sign-i" + ESC + "[21G\u2026" + ESC + "[K\r\n")
    out(TOKEN[:10] + "\r\n")
    out(ESC + "[2A\r" + "\u2713" + ESC + "[3GLong-lived" + ESC + "[14Gtoken" + ESC + "[K\r\n")
    out(ESC + "[11G" + TOKEN[10:20] + ESC + "[5C" + TOKEN[25:] + ESC + "[K\r\n")
    out(ESC + "[1A" + ESC + "[21G" + TOKEN[20:25] + "\r\n\r\n")
    out("Store" + ESC + "[7Gthis" + ESC + "[12Gtoken" + ESC + "[18Gsecurely.\r\n")
    time.sleep(60)
elif mode == "refuse_code":
    # R5-1b: the CLI refuses the code and waits for Enter instead of exiting.
    show_url()
    read_code()
    out("\r\n\u2718" + ESC + "[4GOAuth error: That code" + ESC + "[27Gwasn't")
    out(ESC + "[34Gaccepted.\r\n")
    out("\r\n" + ESC + "[2GPress" + ESC + "[8GEnter" + ESC + "[14Gto" + ESC + "[17Gretry\r\n")
    time.sleep(60)
elif mode == "refused_text_before_code":
    # A refusal text already on the screen before the code never counts.
    out("OAuth error: an earlier attempt. Press Enter to retry\r\n")
    show_url()
    read_code()
    out("\r\nYour OAuth token:\r\n\r\n" + TOKEN + "\r\n")
    sys.exit(0)
elif mode == "no_url":
    out("Something unexpected happened\n")
    sys.exit(0)
elif mode == "fail_early":
    out("error\n")
    sys.exit(3)
elif mode == "no_token":
    show_url()
    read_code()
    out("\nDone, but nothing here.\n")
    sys.exit(0)
elif mode == "fail_after_code":
    show_url()
    read_code()
    out("\nerror\n")
    sys.exit(4)
elif mode == "two_tokens":
    show_url()
    read_code()
    out(TOKEN + "\n")
    time.sleep(0.2)
    out(TOKEN2 + "\n")
    sys.exit(0)
elif mode == "token_linger":
    show_url()
    read_code()
    out(TOKEN + "\n")
    time.sleep(60)
elif mode == "exit_on_line":
    show_url()
    read_code()
    sys.exit(7)
elif mode == "token_first":
    out(TOKEN + "\n")
    show_url()
    read_code()
    out("\nDone, but nothing here.\n")
    sys.exit(0)
elif mode == "token_after_url":
    show_url()
    out("\n" + TOKEN + "\n")
    read_code()
    out("\nDone, but nothing here.\n")
    sys.exit(0)
elif mode == "token_first_other_after":
    out(TOKEN + "\n")
    show_url()
    read_code()
    out("\n" + TOKEN2 + "\n")
    sys.exit(0)
elif mode == "token_first_same_after":
    out(TOKEN + "\n")
    show_url()
    read_code()
    out("\n" + TOKEN + "\n\nStore it safely.\n")
    sys.exit(0)
elif mode == "echo":
    show_url()
    line = read_code()
    out("\n" + line + "\n\nStore it safely.\n")
    sys.exit(0)
elif mode == "boxed_token":
    # The token drawn in a box and wrapped onto a second box line.
    show_url()
    read_code()
    bar = "\u2502"
    out("\n" + "\u250c" + "\u2500" * 50 + "\u2510\n")
    out(bar + " " + TOKEN[:40] + " " + bar + "\n" + bar + " " + TOKEN[40:] + " " + bar + "\n")
    out("\u2514" + "\u2500" * 50 + "\u2518\n\nStore it safely.\n")
    sys.exit(0)
elif mode == "ascii_boxed_token":
    # The token drawn in an ASCII box and wrapped onto a second box line.
    show_url()
    read_code()
    out("\n+" + "-" * 50 + "+\n")
    out("| " + TOKEN[:40] + " |\n| " + TOKEN[40:] + " |\n")
    out("+" + "-" * 50 + "+\n\nStore it safely.\n")
    sys.exit(0)
elif mode == "token_esc_e":
    # ESC E (next line) between the token and the next word: never joined.
    show_url()
    read_code()
    out("\n" + TOKEN + "\x1bEDone.\n")
    sys.exit(0)
elif mode == "token_split_esc_k":
    # R4-a2h: an erase escape inside the token: never a cut token.
    show_url()
    read_code()
    out("\n" + TOKEN[:20] + "\x1b[K" + TOKEN[20:] + " ok\n")
    sys.exit(0)
elif mode == "token_split_esc_k_frame":
    # R4-a2i: an erase escape then a frame character inside the token.
    show_url()
    read_code()
    out("\n" + TOKEN[:20] + "\x1b[K \u2502 " + TOKEN[20:] + " ok\n")
    sys.exit(0)
elif mode == "hang":
    time.sleep(60)
elif mode == "hang_after_code":
    show_url()
    read_code()
    time.sleep(60)
elif mode == "ignore_term":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    show_url()
    time.sleep(60)
elif mode in ("gc_ok", "gc_no_token", "gc_failed"):
    # A grandchild in the same process group outlives the leader.
    show_url()
    read_code()
    pid = os.fork()
    if pid == 0:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        time.sleep(60)
        os._exit(0)
    with open(os.environ["FAKE_PIDFILE"], "w") as handle:
        handle.write(str(pid))
    if mode == "gc_ok":
        out("\n" + TOKEN + "\n\nStore it safely.\n")
        sys.exit(0)
    if mode == "gc_no_token":
        out("\nDone, but nothing here.\n")
        sys.exit(0)
    out("\nerror\n")
    sys.exit(4)
elif mode == "close_pty_hang":
    # End of output (every slave fd closed) while the process keeps running.
    os.close(0)
    os.close(1)
    os.close(2)
    time.sleep(60)
elif mode == "flood":
    show_url()
    read_code()
    chunk = "x" * 1023 + "\n"
    for _ in range(400):
        out(chunk)
    time.sleep(60)
"""


@pytest.fixture
def fake_claude(tmp_path: Path) -> str:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    path = bindir / "claude"
    path.write_text(
        FAKE.format(python=sys.executable, token=TOKEN, token2=TOKEN2, url=URL, code=CODE),
        encoding="utf-8",
    )
    path.chmod(0o700)
    return str(path)


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_token_runner, "TERMINATE_WAIT_S", 0.5)
    monkeypatch.setattr(setup_token_runner, "EXIT_GRACE_S", 0.5)


class _Spy:
    """Records every Popen call and process of the runner."""

    def __init__(self) -> None:
        self.calls: list = []
        self.procs: list = []

    def __call__(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append((list(argv), dict(kwargs)))
        proc = subprocess.Popen(argv, **kwargs)  # noqa: S603 - test spy around the runner
        self.procs.append(proc)
        return proc


def _env(tmp_path: Path, mode: str) -> dict:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {"FAKE_MODE": mode, "HOME": str(home), "PATH": "/usr/bin:/bin"}
    if mode.startswith("gc_"):
        env["FAKE_PIDFILE"] = str(tmp_path / "grandchild.pid")
    return env


class _Calls:
    def __init__(self, code: object = CODE) -> None:
        self.code = code
        self.urls: list = []
        self.reads = 0

    def on_url(self, url: str) -> None:
        self.urls.append(url)

    def read_code(self) -> object:
        self.reads += 1
        return self.code


def _run(fake: str, tmp_path: Path, mode: str, calls: _Calls = None, spy: _Spy = None, **kw):  # type: ignore[no-untyped-def,assignment]
    calls = calls or _Calls()
    spy = spy or _Spy()
    kw.setdefault("timeout_s", 20.0)
    result = run_setup_token(
        fake, _env(tmp_path, mode), calls.on_url, calls.read_code, popen=spy, **kw
    )
    return result, calls, spy


def _reaped(spy: _Spy) -> None:
    assert spy.procs
    for proc in spy.procs:
        assert proc.returncode is not None


def _fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


# --- success ----------------------------------------------------------------


def test_success_returns_token_and_calls_back_once(fake_claude: str, tmp_path: Path) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "ok")
    assert result.outcome == OK
    assert result.token == TOKEN
    assert calls.urls == [URL]
    assert calls.reads == 1
    _reaped(spy)
    assert spy.procs[0].returncode == 0


def test_spawn_argv_and_options(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "ok")
    assert result.outcome == OK
    assert len(spy.calls) == 1
    argv, kwargs = spy.calls[0]
    assert argv == [fake_claude, "setup-token"]
    assert kwargs["shell"] is False
    assert kwargs["close_fds"] is True
    assert kwargs["start_new_session"] is True
    assert kwargs["cwd"] == "/"
    assert kwargs["env"] == _env(tmp_path, "ok")
    for arg in argv:
        assert CODE not in arg and TOKEN not in arg
    for value in kwargs["env"].values():
        assert CODE not in value and TOKEN not in value


def test_no_leak_to_streams_files_or_repr(
    fake_claude: str, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    result, _, _ = _run(fake_claude, tmp_path, "ok")
    assert result.outcome == OK
    out, err = capfd.readouterr()
    for secret in (TOKEN, CODE, "LEAKMARK", "CODEMARK", "LEAKSTATE"):
        assert secret not in out and secret not in err
    for text in (repr(result), str(result)):
        assert "LEAKMARK" not in text and "sk-ant" not in text
        assert OK in text
    # Only the home directory of _env() is new; nothing written inside it.
    after = sorted(str(p) for p in tmp_path.rglob("*"))
    assert set(after) - set(before) == {str(tmp_path / "home")}
    assert list((tmp_path / "home").iterdir()) == []


def test_buffer_is_wiped(fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = []

    class Recorder(setup_token_runner._Run):
        def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
            super().__init__(*args, **kwargs)
            runs.append(self)

    monkeypatch.setattr(setup_token_runner, "_Run", Recorder)
    result, _, _ = _run(fake_claude, tmp_path, "ok")
    assert result.outcome == OK
    assert len(runs) == 1
    assert len(runs[0].buf) == 0


def test_token_found_child_lingering_is_stopped(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "token_linger")
    assert result.outcome == OK
    assert result.token == TOKEN
    _reaped(spy)
    assert spy.procs[0].returncode == -signal.SIGTERM


class _CancelCode(_Calls):
    def read_code(self) -> object:
        raise KeyboardInterrupt


def test_no_fd_leak_over_all_paths(fake_claude: str, tmp_path: Path) -> None:
    _run(fake_claude, tmp_path, "ok")  # warm up imports and lazy fds
    before = _fd_count()
    cases = [
        ("ok", _Calls(), 20.0, OK),
        ("no_url", _Calls(), 20.0, NO_URL),
        ("no_token", _Calls(), 20.0, NO_TOKEN),
        ("ok", _Calls(code="bad code"), 20.0, INVALID_CODE),
        ("hang", _Calls(), 0.5, TIMEOUT),  # before the URL
        ("hang_after_code", _Calls(), 1.0, TIMEOUT),  # after the code
        ("hang_after_code", _CancelCode(), 20.0, CANCELLED),
        ("flood", _Calls(), 20.0, TOO_MUCH_OUTPUT),
        ("fail_early", _Calls(), 20.0, FAILED),  # before the URL
        ("fail_after_code", _Calls(), 20.0, FAILED),  # after the code
        ("gc_ok", _Calls(), 20.0, OK),
        ("refuse_code", _Calls(), 20.0, CODE_REFUSED),
    ]
    seen = set()
    for mode, calls, timeout, expected in cases:
        result, _, spy = _run(fake_claude, tmp_path, mode, calls=calls, timeout_s=timeout)
        assert result.outcome == expected, mode
        _reaped(spy)
        seen.add(result.outcome)
    missing = run_setup_token(str(tmp_path / "missing"), {}, lambda u: None, lambda: CODE)
    assert missing.outcome == FAILED
    seen.add(missing.outcome)
    assert seen == OUTCOMES
    assert _fd_count() == before


# --- process group lifecycle -------------------------------------------------


def _gone(pid: int, wait_s: float = 3.0) -> bool:
    """True once ``pid`` no longer runs (no such process, or a zombie
    waiting for its new parent to reap it)."""
    end = time.monotonic() + wait_s
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        except OSError:
            return True
        if stat.rsplit(")", 1)[1].split()[0] in ("Z", "X"):
            return True
        if time.monotonic() > end:
            return False
        time.sleep(0.02)


@pytest.mark.parametrize(
    "mode,expected", [("gc_ok", OK), ("gc_no_token", NO_TOKEN), ("gc_failed", FAILED)]
)
def test_grandchild_in_the_group_does_not_survive(
    fake_claude: str, tmp_path: Path, mode: str, expected: str
) -> None:
    result, _, spy = _run(fake_claude, tmp_path, mode)
    pid = int((tmp_path / "grandchild.pid").read_text(encoding="ascii"))
    try:
        assert result.outcome == expected
        assert result.token == (TOKEN if expected == OK else None)
        _reaped(spy)
        # The leader ended on its own (not by the runner's signals).
        assert spy.procs[0].returncode == (4 if mode == "gc_failed" else 0)
        assert _gone(pid)
    finally:
        # Never leave it running when an assertion above failed; a pid that
        # is already gone (or a zombie) is not signalled.
        if not _gone(pid, wait_s=0.5):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


class _OrderSpy(_Spy):
    """Popen spy whose processes log every reap; ``killpg`` logs to the same list."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list = []
        spy = self

        class Proc(subprocess.Popen):  # type: ignore[type-arg]
            def _log_reap(self, before):  # type: ignore[no-untyped-def]
                if before is None and self.returncode is not None:
                    spy.events.append(("reap", self.pid))

            def poll(self):  # type: ignore[no-untyped-def]
                before = self.returncode
                try:
                    return super().poll()
                finally:
                    self._log_reap(before)

            def wait(self, timeout=None):  # type: ignore[no-untyped-def]
                before = self.returncode
                try:
                    return super().wait(timeout)
                finally:
                    self._log_reap(before)

        self.proc_class = Proc

    def __call__(self, argv, **kwargs):  # type: ignore[no-untyped-def]
        self.calls.append((list(argv), dict(kwargs)))
        proc = self.proc_class(argv, **kwargs)
        self.procs.append(proc)
        return proc

    def killpg(self, pid: int, sig: int) -> None:
        # The pid must still be ours, unreaped (running or a zombie).
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        self.events.append(("killpg", pid, sig))
        os.killpg(pid, sig)


@pytest.mark.parametrize("mode", ["ok", "gc_ok", "no_token", "fail_early", "token_linger", "hang"])
def test_group_is_signalled_before_the_leader_is_reaped(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    spy = _OrderSpy()
    monkeypatch.setattr(setup_token_runner, "killpg", spy.killpg)
    timeout = 0.5 if mode == "hang" else 20.0
    _run(fake_claude, tmp_path, mode, spy=spy, timeout_s=timeout)
    _reaped(spy)
    pid = spy.procs[0].pid
    assert spy.events == [
        ("killpg", pid, signal.SIGTERM),
        ("killpg", pid, signal.SIGKILL),
        ("reap", pid),
    ]


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
@pytest.mark.parametrize("mode,expected", [("hang", TIMEOUT), ("ok", OK), ("ignore_term", TIMEOUT)])
def test_killpg_errors_are_handled(
    fake_claude: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: type,
    mode: str,
    expected: str,
) -> None:
    calls = []

    def failing(pid: int, sig: int) -> None:
        calls.append(sig)
        raise error()

    monkeypatch.setattr(setup_token_runner, "killpg", failing)
    timeout = 20.0 if mode == "ok" else 0.5
    result, _, spy = _run(fake_claude, tmp_path, mode, timeout_s=timeout)
    assert result.outcome == expected
    assert calls == [signal.SIGTERM, signal.SIGKILL]
    # The leader alone was stopped instead, and reaped.
    _reaped(spy)


def test_cancel_during_shutdown_is_cancelled_and_reaped(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def interrupting(pid: int, sig: int) -> None:
        calls.append(sig)
        if len(calls) == 1:
            raise KeyboardInterrupt
        os.killpg(pid, sig)

    monkeypatch.setattr(setup_token_runner, "killpg", interrupting)
    result, _, spy = _run(fake_claude, tmp_path, "token_linger")
    assert result.outcome == CANCELLED and result.token is None
    assert calls == [signal.SIGTERM, signal.SIGKILL]
    _reaped(spy)
    assert spy.procs[0].returncode == -signal.SIGKILL


def test_cancel_while_reaping_is_cancelled_and_reaped(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reap = setup_token_runner._reap
    calls = []

    def interrupting(proc):  # type: ignore[no-untyped-def]
        calls.append(proc.pid)
        if len(calls) == 1:
            raise KeyboardInterrupt
        reap(proc)

    monkeypatch.setattr(setup_token_runner, "_reap", interrupting)
    result, _, spy = _run(fake_claude, tmp_path, "ok")
    assert result.outcome == CANCELLED and result.token is None
    assert len(calls) == 2
    _reaped(spy)


def test_exit_wait_is_bounded_by_the_deadline(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # End of output while the process keeps running: the exit status is not
    # awaited for KILL_WAIT_S beyond the deadline.
    monkeypatch.setattr(setup_token_runner, "KILL_WAIT_S", 5.0)
    started = time.monotonic()
    result, calls, spy = _run(fake_claude, tmp_path, "close_pty_hang", timeout_s=1.0)
    elapsed = time.monotonic() - started
    assert result.outcome == TIMEOUT and result.token is None
    assert calls.urls == []
    _reaped(spy)
    assert elapsed < 1.0 + setup_token_runner.TERMINATE_WAIT_S + 1.0
    assert elapsed < setup_token_runner.KILL_WAIT_S


class _FakeProc:
    pid = 0x7FFFFFF0  # never signalled: waitid is injected
    returncode = None


def test_exit_outcome_past_deadline_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_token_runner, "waitid", lambda *a: None)  # still running
    sleeps = []
    monkeypatch.setattr(setup_token_runner.time, "sleep", lambda s: sleeps.append(s))
    run = setup_token_runner._Run(_FakeProc(), -1, lambda: 1000.0, 999.0)
    assert run.exit_outcome(NO_URL) == TIMEOUT
    assert sleeps == []


def test_exit_outcome_waits_only_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup_token_runner, "waitid", lambda *a: None)
    monkeypatch.setattr(setup_token_runner, "KILL_WAIT_S", 5.0)
    run = setup_token_runner._Run(_FakeProc(), -1, lambda: 1000.0, 1000.2)
    started = time.monotonic()
    assert run.exit_outcome(NO_TOKEN) == TIMEOUT
    assert time.monotonic() - started < 1.0


class _Exited:
    def __init__(self, code: int, status: int) -> None:
        self.si_code = code
        self.si_status = status


@pytest.mark.parametrize(
    "info,expected",
    [
        (_Exited(os.CLD_EXITED, 0), NO_URL),
        (_Exited(os.CLD_EXITED, 3), FAILED),
        (_Exited(os.CLD_KILLED, signal.SIGTERM), FAILED),
        (_Exited(os.CLD_DUMPED, signal.SIGSEGV), FAILED),
    ],
)
def test_exit_outcome_reads_status_without_reaping(
    monkeypatch: pytest.MonkeyPatch, info: object, expected: str
) -> None:
    seen = []

    def fake_waitid(idtype, pid, options):  # type: ignore[no-untyped-def]
        seen.append(options)
        return info

    monkeypatch.setattr(setup_token_runner, "waitid", fake_waitid)
    run = setup_token_runner._Run(_FakeProc(), -1, lambda: 1000.0, 2000.0)
    assert run.exit_outcome(NO_URL) == expected
    assert seen and all(opt & os.WNOWAIT and opt & os.WNOHANG for opt in seen)


def test_unknown_child_is_never_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    def gone(*args):  # type: ignore[no-untyped-def]
        raise ChildProcessError()

    sent = []
    monkeypatch.setattr(setup_token_runner, "waitid", gone)
    monkeypatch.setattr(setup_token_runner, "killpg", lambda pid, sig: sent.append(sig))
    proc = _FakeProc()
    setup_token_runner._signal(proc, signal.SIGKILL)
    assert sent == []
    run = setup_token_runner._Run(proc, -1, lambda: 1000.0, 2000.0)
    assert run.exit_outcome(NO_URL) == FAILED


# --- unexpected output --------------------------------------------------------


def test_no_url(fake_claude: str, tmp_path: Path) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "no_url")
    assert result.outcome == NO_URL and result.token is None
    assert calls.urls == [] and calls.reads == 0
    _reaped(spy)


def test_failed_exit_before_url(fake_claude: str, tmp_path: Path) -> None:
    result, calls, _ = _run(fake_claude, tmp_path, "fail_early")
    assert result.outcome == FAILED and result.token is None
    assert calls.urls == []


def test_no_token(fake_claude: str, tmp_path: Path) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "no_token")
    assert result.outcome == NO_TOKEN and result.token is None
    assert calls.urls == [URL]
    _reaped(spy)


def test_token_then_esc_e_then_word_is_no_token(
    fake_claude: str, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "token_esc_e")
    assert result.outcome == NO_TOKEN and result.token is None
    assert calls.urls == [URL]
    assert "LEAKMARK" not in repr(result)
    captured = capfd.readouterr()
    assert "LEAKMARK" not in captured.out + captured.err
    _reaped(spy)


def test_token_split_by_erase_escape_is_no_token(
    fake_claude: str, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "token_split_esc_k")
    assert result.outcome == NO_TOKEN and result.token is None
    assert calls.urls == [URL]
    assert "LEAKMARK" not in repr(result)
    captured = capfd.readouterr()
    assert "LEAKMARK" not in captured.out + captured.err
    _reaped(spy)


def test_token_split_by_erase_escape_and_frame_is_no_token(
    fake_claude: str, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "token_split_esc_k_frame")
    assert result.outcome == NO_TOKEN and result.token is None
    assert calls.urls == [URL]
    assert "LEAKMARK" not in repr(result)
    captured = capfd.readouterr()
    assert "LEAKMARK" not in captured.out + captured.err
    _reaped(spy)


def test_boxed_wrapped_token_is_no_token(
    fake_claude: str, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "boxed_token")
    assert result.outcome == NO_TOKEN and result.token is None
    assert calls.urls == [URL]
    assert "LEAKMARK" not in repr(result)
    captured = capfd.readouterr()
    assert "LEAKMARK" not in captured.out + captured.err
    _reaped(spy)


def test_ascii_boxed_wrapped_token_is_no_token(
    fake_claude: str, tmp_path: Path, capfd: pytest.CaptureFixture
) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "ascii_boxed_token")
    assert result.outcome == NO_TOKEN and result.token is None
    assert calls.urls == [URL]
    assert "LEAKMARK" not in repr(result)
    captured = capfd.readouterr()
    assert "LEAKMARK" not in captured.out + captured.err
    assert len(spy.calls) == 1
    argv, kwargs = spy.calls[0]
    for arg in argv:
        assert "LEAKMARK" not in arg and TOKEN[:20] not in arg
    for value in kwargs["env"].values():
        assert "LEAKMARK" not in value
    _reaped(spy)


def test_failed_exit_after_code(fake_claude: str, tmp_path: Path) -> None:
    result, _, _ = _run(fake_claude, tmp_path, "fail_after_code")
    assert result.outcome == FAILED and result.token is None


def test_two_different_tokens(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "two_tokens")
    assert result.outcome == NO_TOKEN and result.token is None
    _reaped(spy)


def test_too_much_output(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "flood")
    assert result.outcome == TOO_MUCH_OUTPUT and result.token is None
    _reaped(spy)
    assert spy.procs[0].returncode < 0


# --- invalid code ------------------------------------------------------------


@pytest.mark.parametrize(
    "code",
    ["", "has space", "tab\there", "new\nline", "\x1b[0m", "é", "x" * 513, None, b"bytes", 7],
)
def test_invalid_code_writes_nothing(fake_claude: str, tmp_path: Path, code: object) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "exit_on_line", calls=_Calls(code=code))
    assert result.outcome == INVALID_CODE and result.token is None
    assert calls.reads == 1
    _reaped(spy)
    # A written line would end the fake with status 7; it was stopped instead.
    assert spy.procs[0].returncode == -signal.SIGTERM


# --- token must come after the code ------------------------------------------


def test_token_only_before_url_is_never_ok(fake_claude: str, tmp_path: Path) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "token_first")
    assert result.outcome == NO_TOKEN and result.token is None
    assert calls.urls == [URL] and calls.reads == 1
    _reaped(spy)
    assert spy.procs[0].returncode == 0


def test_token_printed_while_code_is_read_is_before_the_offset(
    fake_claude: str, tmp_path: Path
) -> None:
    class Slow(_Calls):
        def read_code(self) -> object:
            time.sleep(0.5)  # the token is on the pty before the code is written
            return super().read_code()

    result, _, spy = _run(fake_claude, tmp_path, "token_after_url", calls=Slow())
    assert result.outcome == NO_TOKEN and result.token is None
    _reaped(spy)


def test_token_before_and_other_after_code(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "token_first_other_after")
    assert result.outcome == NO_TOKEN and result.token is None
    _reaped(spy)


def test_same_token_before_and_after_code(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "token_first_same_after")
    assert result.outcome == OK and result.token == TOKEN
    _reaped(spy)


@pytest.mark.parametrize("code", [TOKEN, "abc" + setup_token.TOKEN_PREFIX + "xyz"])
def test_code_with_token_prefix_writes_nothing(fake_claude: str, tmp_path: Path, code: str) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "echo", calls=_Calls(code=code))
    assert result.outcome == INVALID_CODE and result.token is None
    assert calls.reads == 1
    _reaped(spy)
    # A written line would end the echoing fake with status 0; it was stopped.
    assert spy.procs[0].returncode == -signal.SIGTERM


def test_echoed_code_is_not_a_token(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "echo")
    assert result.outcome == NO_TOKEN and result.token is None
    assert spy.procs[0].returncode == 0


def test_token_inside_the_code_is_never_returned(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Second line of defence: with the prefix check out of the way, the echo
    # of a pasted token is still not taken for the program's token.
    monkeypatch.setattr(setup_token, "TOKEN_PREFIX", "zz-unused-")
    result, _, spy = _run(fake_claude, tmp_path, "echo", calls=_Calls(code=TOKEN))
    assert result.outcome == NO_TOKEN and result.token is None
    assert spy.procs[0].returncode == 0


@pytest.mark.parametrize(
    "mode,code",
    [
        ("token_first", CODE),
        ("token_first_other_after", CODE),
        ("token_first_same_after", CODE),
        ("echo", TOKEN),
        ("echo", CODE),
    ],
)
def test_new_paths_do_not_leak(
    fake_claude: str, tmp_path: Path, capfd: pytest.CaptureFixture, mode: str, code: str
) -> None:
    result, _, _ = _run(fake_claude, tmp_path, mode, calls=_Calls(code=code))
    out, err = capfd.readouterr()
    for secret in (TOKEN, TOKEN2, CODE, "LEAKMARK", "OTHERMARK", "CODEMARK", "LEAKSTATE"):
        assert secret not in out and secret not in err
        assert secret not in repr(result) and secret not in str(result)


# --- scans only on new output -----------------------------------------------------


def _count_scans(monkeypatch: pytest.MonkeyPatch) -> dict:
    counts = {"clean": 0, "polls": 0, "chunks": 0}
    clean = setup_token.clean_output
    read = setup_token_runner._Run.read
    chunk = setup_token_runner._Run._read_chunk

    def counting_clean(data):  # type: ignore[no-untyped-def]
        counts["clean"] += 1
        return clean(data)

    def counting_read(self, until):  # type: ignore[no-untyped-def]
        counts["polls"] += 1
        return read(self, until)

    def counting_chunk(self):  # type: ignore[no-untyped-def]
        counts["chunks"] += 1
        return chunk(self)

    monkeypatch.setattr(setup_token, "clean_output", counting_clean)
    monkeypatch.setattr(setup_token_runner._Run, "read", counting_read)
    monkeypatch.setattr(setup_token_runner._Run, "_read_chunk", counting_chunk)
    return counts


def test_silent_child_is_not_rescanned(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = _count_scans(monkeypatch)
    result, _, _ = _run(fake_claude, tmp_path, "hang", timeout_s=0.6)
    assert result.outcome == TIMEOUT
    assert counts["polls"] >= 5
    assert counts["clean"] == 0


def test_silent_child_after_code_is_not_rescanned(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = _count_scans(monkeypatch)
    result, _, _ = _run(fake_claude, tmp_path, "hang_after_code", timeout_s=1.5)
    assert result.outcome == TIMEOUT
    assert counts["polls"] >= 10
    # At most one scan per chunk of output (two parses each after the code).
    assert counts["clean"] <= 2 * counts["chunks"]
    assert counts["clean"] < counts["polls"]


def test_longest_valid_code_is_accepted() -> None:
    assert setup_token_runner._valid_code("~" * 512)
    assert setup_token_runner._valid_code("!")
    assert not setup_token_runner._valid_code("~" * 513)


# --- deadline and cancel -----------------------------------------------------------


def test_timeout_before_url(fake_claude: str, tmp_path: Path) -> None:
    result, calls, spy = _run(fake_claude, tmp_path, "hang", timeout_s=0.5)
    assert result.outcome == TIMEOUT and result.token is None
    assert calls.urls == []
    _reaped(spy)


def test_timeout_after_code(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "hang_after_code", timeout_s=1.0)
    assert result.outcome == TIMEOUT
    _reaped(spy)


def test_deadline_passed_while_reading_code(fake_claude: str, tmp_path: Path) -> None:
    now = [1000.0]

    def clock() -> float:
        return now[0]

    class Slow(_Calls):
        def read_code(self) -> object:
            now[0] += 601.0
            return super().read_code()

    result, _, spy = _run(
        fake_claude, tmp_path, "exit_on_line", calls=Slow(), timeout_s=600.0, clock=clock
    )
    assert result.outcome == TIMEOUT
    # The code was not written: the fake was stopped, not ended by the line.
    assert spy.procs[0].returncode == -signal.SIGTERM


def test_broken_clock_times_out(fake_claude: str, tmp_path: Path) -> None:
    def clock() -> float:
        raise RuntimeError("boom")

    calls = _Calls()
    result = run_setup_token(fake_claude, {}, calls.on_url, calls.read_code, clock=clock)
    assert result.outcome == TIMEOUT
    assert calls.urls == []


def test_cancel_in_read_code(fake_claude: str, tmp_path: Path) -> None:
    class Cancel(_Calls):
        def read_code(self) -> object:
            raise KeyboardInterrupt

    result, _, spy = _run(fake_claude, tmp_path, "hang_after_code", calls=Cancel())
    assert result.outcome == CANCELLED and result.token is None
    _reaped(spy)


def test_cancel_in_on_url(fake_claude: str, tmp_path: Path) -> None:
    class Cancel(_Calls):
        def on_url(self, url: str) -> None:
            raise KeyboardInterrupt

    result, calls, spy = _run(fake_claude, tmp_path, "hang_after_code", calls=Cancel())
    assert result.outcome == CANCELLED
    assert calls.reads == 0
    _reaped(spy)


def test_callback_error_is_failed_without_echo(fake_claude: str, tmp_path: Path) -> None:
    class Broken(_Calls):
        def on_url(self, url: str) -> None:
            raise RuntimeError(url)

    result, _, spy = _run(fake_claude, tmp_path, "hang_after_code", calls=Broken())
    assert result.outcome == FAILED
    assert "LEAKSTATE" not in repr(result)
    _reaped(spy)


def test_child_ignoring_sigterm_is_killed(fake_claude: str, tmp_path: Path) -> None:
    class Cancel(_Calls):
        def read_code(self) -> object:
            raise KeyboardInterrupt

    result, _, spy = _run(fake_claude, tmp_path, "ignore_term", calls=Cancel())
    assert result.outcome == CANCELLED
    _reaped(spy)
    assert spy.procs[0].returncode == -signal.SIGKILL


def test_spawn_failure_is_failed(tmp_path: Path) -> None:
    result = run_setup_token(str(tmp_path / "missing"), {}, lambda u: None, lambda: CODE)
    assert result.outcome == FAILED and result.token is None


# --- caller errors ---------------------------------------------------------------


def _noop(*args: object) -> None:
    return None


@pytest.mark.parametrize("path", ["claude", "./claude", "", b"/usr/bin/claude", None, "/a\0b"])
def test_invalid_path_raises_fixed_message(path: object) -> None:
    with pytest.raises(ValueError) as info:
        run_setup_token(path, {}, _noop, _noop)  # type: ignore[arg-type]
    assert str(info.value) == INVALID_PATH


@pytest.mark.parametrize("timeout", [0, -1, 0.0, float("nan"), float("inf"), 1800.5, True, "5"])
def test_invalid_timeout_raises_fixed_message(timeout: object) -> None:
    with pytest.raises(ValueError) as info:
        run_setup_token("/usr/bin/claude", {}, _noop, _noop, timeout_s=timeout)  # type: ignore[arg-type]
    assert str(info.value) == INVALID_TIMEOUT


def test_non_callable_callbacks_raise() -> None:
    with pytest.raises(TypeError) as info:
        run_setup_token("/usr/bin/claude", {}, None, _noop)  # type: ignore[arg-type]
    assert str(info.value) == INVALID_CALLBACK


@pytest.mark.parametrize("name", launcher.SECRET_ENV_VARS)
def test_secret_env_is_refused_before_spawn(name: str) -> None:
    spy = _Spy()
    with pytest.raises(ValueError) as info:
        run_setup_token("/usr/bin/claude", {name: "SECRETMARK"}, _noop, _noop, popen=spy)
    assert str(info.value) == ENV_REFUSED
    assert "SECRETMARK" not in str(info.value)
    assert spy.calls == []


@pytest.mark.parametrize("env", [None, [("A", "b")], {"A": 1}, {1: "b"}])
def test_bad_env_type_raises(env: object) -> None:
    with pytest.raises(TypeError):
        run_setup_token("/usr/bin/claude", env, _noop, _noop)  # type: ignore[arg-type]


def test_result_object() -> None:
    assert OUTCOMES == {
        "ok",
        "no_url",
        "no_token",
        "invalid_code",
        "code_refused",
        "timeout",
        "cancelled",
        "failed",
        "too_much_output",
    }
    ok = SetupTokenResult(OK, TOKEN)
    assert ok.token == TOKEN and "LEAKMARK" not in repr(ok) and "LEAKMARK" not in str(ok)
    assert SetupTokenResult(NO_TOKEN, TOKEN).token is None
    with pytest.raises(ValueError):
        SetupTokenResult("other")
    with pytest.raises(AttributeError):
        ok.extra = 1  # type: ignore[attr-defined]


def test_scan_limit_is_the_parser_limit() -> None:
    # The runner refuses output with the same limit the parser uses.
    assert "setup_token.MAX_SCAN_BYTES" in MODULE.read_text(encoding="utf-8")
    assert setup_token.MAX_SCAN_BYTES == 256 * 1024


# --- module boundaries --------------------------------------------------------------


def _imports(path: Path) -> set:  # type: ignore[type-arg]
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_module_imports_stdlib_setup_token_and_env_helper_only() -> None:
    allowed_stdlib = {
        "contextlib",
        "fcntl",
        "math",
        "os",
        "select",
        "signal",
        "struct",
        "subprocess",
        "termios",
        "time",
        "typing",
    }
    for name in _imports(MODULE):
        top = name.split(".")[0]
        if top == "ostack_agent":
            assert name in (
                "ostack_agent.setup_token",
                "ostack_agent.launcher.child_env_copy",
                "ostack_agent.launcher.secret_env_names",
            ), name
        else:
            assert top in allowed_stdlib, name


def test_no_shell_and_no_output_calls() -> None:
    source = MODULE.read_text(encoding="utf-8")
    assert "shell=True" not in source
    assert "os.system" not in source and "os.popen" not in source
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert name not in ("print", "open", "getLogger"), name
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("stdout", "stderr"), node.attr


READ_TOOL_PATHS = [
    "cli.py",
    "readonly.py",
    "normalize.py",
    "detect.py",
    "osc.py",
    "api",
    "platform",
]


def test_read_tool_modules_do_not_import_runner() -> None:
    files = []
    for rel in READ_TOOL_PATHS:
        path = PKG / rel
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    assert len(files) > len(READ_TOOL_PATHS)
    for path in files:
        assert "setup_token_runner" not in path.read_text(encoding="utf-8"), path


def test_child_env_copy_is_a_checked_copy() -> None:
    source = {"A": "b"}
    copy = launcher.child_env_copy(source)
    assert copy == source and copy is not source
    with pytest.raises(TypeError) as info:
        launcher.child_env_copy({"A": "SECRETMARK", "B": 1})
    assert "SECRETMARK" not in str(info.value)


def test_ink_style_screen_gives_the_token(fake_claude: str, tmp_path: Path) -> None:
    """R5-1b: cursor moves instead of spaces and a diff-written token row
    (the Ink renderer of the Claude CLI) still give the one token."""
    result, _, spy = _run(fake_claude, tmp_path, "ink", timeout_s=20.0)
    assert result.outcome == OK
    assert result.token == TOKEN
    _reaped(spy)


def test_refused_code_ends_at_once(fake_claude: str, tmp_path: Path) -> None:
    """R5-1b: the CLI shows "OAuth error ... Press Enter to retry" and waits;
    the run ends with code_refused instead of waiting for the deadline."""
    start = time.monotonic()
    result, _, spy = _run(fake_claude, tmp_path, "refuse_code", timeout_s=60.0)
    assert result.outcome == CODE_REFUSED
    assert result.token is None
    assert time.monotonic() - start < 15.0
    _reaped(spy)


def test_after_code_timeout_is_bounded() -> None:
    assert 0 < setup_token_runner.AFTER_CODE_TIMEOUT_S <= setup_token_runner.DEFAULT_TIMEOUT_S


def test_refusal_text_before_the_code_does_not_count(fake_claude: str, tmp_path: Path) -> None:
    result, _, spy = _run(fake_claude, tmp_path, "refused_text_before_code", timeout_s=20.0)
    assert result.outcome == OK
    assert result.token == TOKEN
    _reaped(spy)


def test_deadline_is_cut_after_the_code(
    fake_claude: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(setup_token_runner, "AFTER_CODE_TIMEOUT_S", 1.0)
    start = time.monotonic()
    result, _, spy = _run(fake_claude, tmp_path, "hang_after_code", timeout_s=600.0)
    assert result.outcome == TIMEOUT
    assert time.monotonic() - start < 15.0
    _reaped(spy)
