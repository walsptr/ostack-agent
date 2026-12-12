"""Tests for the ``claude-code`` process runner (part 3b).

No test runs the real ``claude``: the binary is a fake Python script written
to ``tmp_path`` (shebang ``sys.executable``) and reached only through
``Preflight.claude``. It replays the existing ``.jsonl`` fixtures or
misbehaves on purpose (hang, exit status, signal, huge line, ...).
"""

import contextlib
import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional

import pytest

from ostack_agent import claude_runner, cli
from ostack_agent.agent.provider import ProviderError
from ostack_agent.claude_runner import (
    CANCELLED,
    ENV_REFUSED,
    INVALID_QUESTION,
    INVALID_TIMEOUT,
    MAX_QUESTION_BYTES,
    QUESTION_TOO_LONG,
    TIMED_OUT,
    WATCHDOG_THREAD_NAME,
    run_stream,
)
from ostack_agent.launcher import SECRET_ENV_VARS, Preflight
from ostack_agent.providers.claude_code import (
    INVALID_OUTPUT,
    INVALID_RESUME,
    MAX_LINE_BYTES,
    OUTPUT_TOO_LARGE,
    STREAM_ENDED_EARLY,
    ClaudeStreamState,
    ResultInfo,
    SessionInfo,
    stream_argv,
)
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "ostack_agent"
FIXTURES = ROOT / "tests" / "fixtures" / "claude_code"
MODULE = PKG / "claude_runner.py"

SID = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"
FAKE_SECRET = "hunter2"  # noqa: S105 - fictional test value
FAKE_OS_PASSWORD = "fake-os-password-value"  # noqa: S105 - fictional test value
QUESTION = b"why is server 11111111-2222-4333-8444-555555555555 in ERROR?"

FAKE_CLAUDE = r"""
import json
import os
import signal
import sys
import time

mode = os.environ.get("FAKE_MODE", "replay")
record = os.environ.get("FAKE_RECORD")
if mode == "hang":
    time.sleep(60)
    sys.exit(0)
if mode == "exit-early":
    sys.exit(3)
question = sys.stdin.buffer.read()
if record:
    with open(record, "w", encoding="utf-8") as handle:
        json.dump(
            {"argv": sys.argv, "stdin": question.decode("utf-8"), "env": sorted(os.environ)},
            handle,
        )
out = sys.stdout.buffer
sid = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"


def emit(obj, newline=True):
    out.write(json.dumps(obj).encode("utf-8") + (b"\n" if newline else b""))
    out.flush()


def init():
    emit({"type": "system", "subtype": "init", "session_id": sid, "model": "m"})


def text(value):
    content = [{"type": "text", "text": value}]
    emit({"type": "assistant", "message": {"content": content}, "session_id": sid})


def result(newline=True):
    emit(
        {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
         "session_id": sid, "usage": {"input_tokens": 1, "output_tokens": 2}},
        newline,
    )


def replay():
    with open(os.environ["FAKE_FIXTURE"], "rb") as handle:
        for line in handle:
            out.write(line)
            out.flush()


if mode == "replay":
    replay()
elif mode == "exit":
    replay()
    sys.exit(int(os.environ["FAKE_STATUS"]))
elif mode == "signal":
    replay()
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(10)
elif mode == "no-result":
    init()
    text("partial answer")
elif mode == "no-result-exit":
    init()
    sys.exit(5)
elif mode == "wait-signal":
    init()
    deadline = time.monotonic() + 10
    while not os.path.exists(os.environ["FAKE_SIGNAL"]):
        if time.monotonic() > deadline:
            sys.exit(9)
        time.sleep(0.01)
    text("after the signal")
    result()
elif mode == "init-then-hang":
    init()
    time.sleep(60)
elif mode == "result-then-hang":
    init()
    result()
    os.close(1)
    time.sleep(60)
elif mode == "no-newline":
    init()
    text("answer")
    result(newline=False)
elif mode == "big-line":
    init()
    out.write(b"x" * (1024 * 1024 + 10) + b"\n")
    out.flush()
    time.sleep(60)
elif mode == "total":
    init()
    chunk = "y" * (1000 * 1000)
    for _ in range(20):
        text(chunk)
    time.sleep(60)
elif mode == "invalid":
    init()
    out.write(b"password=hunter2 not json\n")
    out.flush()
    time.sleep(60)
elif mode == "leak":
    init()
    text("password=hunter2")
    sys.stderr.write("stderr password=hunter2\n")
    sys.exit(7)
"""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


@pytest.fixture()
def fake(tmp_path: Path) -> Preflight:
    root = tmp_path / "deploy"
    (root / "runtime").mkdir(parents=True)
    profile = root / "runtime" / "claude-settings.json"
    profile.write_text("{}", encoding="utf-8")
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_text(f"#!{sys.executable} -I\n" + FAKE_CLAUDE, encoding="utf-8")
    binary.chmod(0o755)
    return Preflight(claude=str(binary), profile=str(profile), deploy_root=str(root))


class Recorder:
    """popen wrapper keeping every real process started."""

    def __init__(self) -> None:
        self.procs: List[subprocess.Popen] = []
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, argv: List[str], **kwargs: Any) -> subprocess.Popen:
        self.calls.append({"argv": list(argv), **kwargs})
        proc = subprocess.Popen(argv, **kwargs)  # noqa: S603  # nosec B603 - fake binary
        self.procs.append(proc)
        return proc


def _env(mode: str, **extra: str) -> Dict[str, str]:
    env = {"FAKE_MODE": mode, "LC_ALL": "C"}
    env.update(extra)
    return env


def _run(pre: Preflight, env: Dict[str, str], **kwargs: Any) -> Any:
    kwargs.setdefault("timeout_s", 30)
    return run_stream(pre, kwargs.pop("question", QUESTION), env, **kwargs)


def _watchdogs() -> List[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == WATCHDOG_THREAD_NAME]


def _assert_clean(rec: Recorder) -> None:
    assert rec.procs, "no process was started"
    for proc in rec.procs:
        assert proc.poll() is not None
        assert proc.stdout is None or proc.stdout.closed
        assert proc.stdin is None or proc.stdin.closed
    assert _watchdogs() == []


def _collect(gen: Any) -> List[Any]:
    with contextlib.closing(gen):
        return list(gen)


def _error(gen: Any) -> ProviderError:
    items: List[Any] = []
    with pytest.raises(ProviderError) as info:
        with contextlib.closing(gen):
            for item in gen:
                items.append(item)
    exc = info.value
    exc.items = items  # type: ignore[attr-defined]
    assert exc.__cause__ is None and exc.__context__ is None
    return exc


def _direct(name: str) -> List[Any]:
    state = ClaudeStreamState()
    items: List[Any] = []
    for line in (FIXTURES / name).read_bytes().splitlines(keepends=True):
        items.extend(state.feed(line))
    items.extend(state.finish())
    return items


# --------------------------------------------------------------------------
# 1. API, argv and Popen arguments
# --------------------------------------------------------------------------


class FakePipe:
    def __init__(self, lines: Optional[List[bytes]] = None, write_error: Any = None) -> None:
        self.lines = list(lines or [])
        self.written = b""
        self.closed = False
        self.write_error = write_error
        self.limits: List[int] = []

    def write(self, data: bytes) -> int:
        if self.write_error is not None:
            raise self.write_error
        self.written += data
        return len(data)

    def readline(self, limit: int = -1) -> bytes:
        self.limits.append(limit)
        return self.lines.pop(0) if self.lines else b""

    def close(self) -> None:
        if self.write_error is not None and not self.closed:
            self.closed = True
            raise self.write_error
        self.closed = True


class FakeProc:
    def __init__(self, lines: List[bytes], returncode: int = 0, write_error: Any = None) -> None:
        self.stdin = FakePipe(write_error=write_error)
        self.stdout = FakePipe(lines)
        self.returncode: Optional[int] = None
        self._final = returncode
        self.actions: List[str] = []

    def poll(self) -> Optional[int]:
        return self.returncode

    def wait(self, timeout: Optional[float] = None) -> int:
        self.actions.append("wait")
        self.returncode = self._final if self.returncode is None else self.returncode
        return self.returncode

    def terminate(self) -> None:
        self.actions.append("terminate")
        self.returncode = -15

    def kill(self) -> None:
        self.actions.append("kill")
        self.returncode = -9


def _fixture_lines(name: str = "session_basic.jsonl") -> List[bytes]:
    return (FIXTURES / name).read_bytes().splitlines(keepends=True)


def test_popen_called_with_exact_arguments(fake: Preflight) -> None:
    calls: List[Any] = []
    proc = FakeProc(_fixture_lines())

    def popen(*args: Any, **kwargs: Any) -> FakeProc:
        calls.append((args, kwargs))
        return proc

    env = {"PATH": "/usr/bin", "OS_CLOUD": "reader"}
    items = _collect(run_stream(fake, QUESTION, env, timeout_s=10, popen=popen, resume=SID))
    assert items == _direct("session_basic.jsonl")
    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == (stream_argv(fake, SID),)
    assert args[0][-2:] == ["--resume", SID]
    assert kwargs == {
        "cwd": fake.deploy_root,
        "env": env,
        "shell": False,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "start_new_session": True,
    }
    assert kwargs["env"] is not env  # a copy
    assert proc.stdin.written == QUESTION and proc.stdin.closed
    assert proc.stdout.closed
    assert set(proc.stdout.limits) == {MAX_LINE_BYTES + 1}


def test_process_starts_lazily(fake: Preflight) -> None:
    calls: List[Any] = []
    gen = run_stream(fake, QUESTION, {}, timeout_s=10, popen=lambda *a, **k: calls.append(1))
    assert calls == []
    gen.close()
    assert calls == []


def test_real_process_argv_cwd_and_stdin(fake: Preflight, tmp_path: Path) -> None:
    record = tmp_path / "record.json"
    rec = Recorder()
    env = _env(
        "replay", FAKE_FIXTURE=str(FIXTURES / "session_basic.jsonl"), FAKE_RECORD=str(record)
    )
    items = _collect(_run(fake, env, popen=rec))
    assert items == _direct("session_basic.jsonl")
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["argv"][1:] == stream_argv(fake)[1:]
    assert data["stdin"] == QUESTION.decode()
    assert rec.calls[0]["cwd"] == fake.deploy_root
    _assert_clean(rec)


# --------------------------------------------------------------------------
# 2. validation before any process
# --------------------------------------------------------------------------


def _never(*args: Any, **kwargs: Any) -> None:
    pytest.fail("popen must not be called")


@pytest.mark.parametrize(
    "question,message",
    [
        ("text", INVALID_QUESTION),
        (bytearray(b"text"), INVALID_QUESTION),
        (None, INVALID_QUESTION),
        (b"", INVALID_QUESTION),
        (b"  \n\t ", INVALID_QUESTION),
        (b"\xff\xfe password=hunter2", INVALID_QUESTION),
        (b"\xff\xfe", INVALID_QUESTION),
        (b"a" * (MAX_QUESTION_BYTES + 1), QUESTION_TOO_LONG),
    ],
)
def test_invalid_question(fake: Preflight, question: Any, message: str) -> None:
    with pytest.raises(ValueError) as info:
        run_stream(fake, question, {}, timeout_s=10, popen=_never)
    assert str(info.value) == message
    assert FAKE_SECRET not in str(info.value)


def test_longest_question_accepted(fake: Preflight) -> None:
    proc = FakeProc(_fixture_lines())
    question = b"q" * MAX_QUESTION_BYTES
    _collect(run_stream(fake, question, {}, timeout_s=10, popen=lambda *a, **k: proc))
    assert proc.stdin.written == question


def test_max_question_bytes_matches_cli() -> None:
    assert MAX_QUESTION_BYTES == 4 * cli.MAX_QUESTION_LEN


@pytest.mark.parametrize(
    "timeout", [0, -1, 0.0, 1800.001, 1801, True, False, float("nan"), float("inf"), "5", None]
)
def test_invalid_timeout(fake: Preflight, timeout: Any) -> None:
    with pytest.raises(ValueError) as info:
        run_stream(fake, QUESTION, {}, timeout_s=timeout, popen=_never)
    assert str(info.value) == INVALID_TIMEOUT


@pytest.mark.parametrize("timeout", [0.001, 1, 1800, 1800.0])
def test_valid_timeout(fake: Preflight, timeout: Any) -> None:
    run_stream(fake, QUESTION, {}, timeout_s=timeout, popen=_never).close()


@pytest.mark.parametrize("name", SECRET_ENV_VARS)
def test_secret_env_refused(fake: Preflight, name: str) -> None:
    with pytest.raises(ValueError) as info:
        run_stream(fake, QUESTION, {name: FAKE_OS_PASSWORD}, timeout_s=10, popen=_never)
    assert str(info.value) == ENV_REFUSED
    assert FAKE_OS_PASSWORD not in str(info.value)


class _HidingMapping(Mapping):
    """Hides ``OS_PASSWORD`` from ``in``/``get`` but yields it when iterated."""

    def __init__(self) -> None:
        self._data = {"PATH": "/usr/bin", "OS_PASSWORD": FAKE_OS_PASSWORD}

    def __contains__(self, key: object) -> bool:
        return key != "OS_PASSWORD" and key in self._data

    def __getitem__(self, key: str) -> str:
        return self._data[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)


class _ChangingMapping(Mapping):
    """First full read is clean; every later read shows ``OS_PASSWORD``."""

    def __init__(self) -> None:
        self.reads = 0

    def _data(self) -> Dict[str, str]:
        data = {"PATH": "/usr/bin"}
        if self.reads > 1:
            data["OS_PASSWORD"] = FAKE_OS_PASSWORD
        return data

    def __contains__(self, key: object) -> bool:
        return key in self._data()

    def __getitem__(self, key: str) -> str:
        return self._data()[key]

    def __iter__(self) -> Iterator[str]:
        self.reads += 1
        return iter(self._data())

    def __len__(self) -> int:
        return len(self._data())


def test_env_secret_hidden_from_membership_is_refused(fake: Preflight) -> None:
    with pytest.raises(ValueError) as info:
        run_stream(fake, QUESTION, _HidingMapping(), timeout_s=10, popen=_never)
    assert str(info.value) == ENV_REFUSED
    assert FAKE_OS_PASSWORD not in str(info.value)


def test_env_is_copied_once_before_checks(fake: Preflight) -> None:
    calls: List[Dict[str, Any]] = []
    proc = FakeProc(_fixture_lines())

    def popen(*args: Any, **kwargs: Any) -> FakeProc:
        calls.append(kwargs)
        return proc

    env = _ChangingMapping()
    _collect(run_stream(fake, QUESTION, env, timeout_s=10, popen=popen))
    assert calls[0]["env"] == {"PATH": "/usr/bin"}  # the checked copy, not a later read
    assert "OS_PASSWORD" in dict(env)  # a later read of the mapping does differ


def test_bad_pre_env_cancel(fake: Preflight) -> None:
    with pytest.raises(TypeError):
        run_stream(object(), QUESTION, {}, timeout_s=10, popen=_never)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        run_stream(fake, QUESTION, [("A", "b")], timeout_s=10, popen=_never)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        run_stream(fake, QUESTION, {"A": 1}, timeout_s=10, popen=_never)  # type: ignore[dict-item]
    with pytest.raises(TypeError):
        run_stream(fake, QUESTION, {}, timeout_s=10, cancel=True, popen=_never)  # type: ignore[arg-type]


@pytest.mark.parametrize("resume", ["not-a-uuid", SID.upper(), "--dangerously-skip-permissions"])
def test_invalid_resume(fake: Preflight, resume: str) -> None:
    with pytest.raises(ValueError) as info:
        run_stream(fake, QUESTION, {}, resume=resume, timeout_s=10, popen=_never)
    assert str(info.value) == INVALID_RESUME


# --------------------------------------------------------------------------
# 3. question on stdin only
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question", [b"-p --settings /tmp/x", b"please --dangerously-skip-permissions now"]
)
def test_question_never_in_argv(fake: Preflight, tmp_path: Path, question: bytes) -> None:
    record = tmp_path / "record.json"
    rec = Recorder()
    env = _env(
        "replay", FAKE_FIXTURE=str(FIXTURES / "session_basic.jsonl"), FAKE_RECORD=str(record)
    )
    _collect(_run(fake, env, popen=rec, question=question))
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["stdin"] == question.decode()
    for argv in (data["argv"], rec.calls[0]["argv"]):
        assert "--dangerously-skip-permissions" not in argv
        assert not any(question.decode() in arg for arg in argv)
    _assert_clean(rec)


@pytest.mark.parametrize("error", [BrokenPipeError(32, "Broken pipe"), OSError(22, "x")])
def test_stdin_write_error_is_not_raised(fake: Preflight, error: Exception) -> None:
    proc = FakeProc(_fixture_lines(), write_error=error)
    items = _collect(run_stream(fake, QUESTION, {}, timeout_s=10, popen=lambda *a, **k: proc))
    assert items == _direct("session_basic.jsonl")


def test_claude_exiting_before_reading_stdin(fake: Preflight) -> None:
    rec = Recorder()
    exc = _error(_run(fake, _env("exit-early"), popen=rec))
    assert str(exc) == "claude-code: exited with status 3"
    _assert_clean(rec)


# --------------------------------------------------------------------------
# 4/5. incremental streaming, limits, fixture replay
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["session_basic.jsonl", "session_error.jsonl"])
def test_fixture_replay_matches_parser(fake: Preflight, name: str) -> None:
    rec = Recorder()
    items = _collect(_run(fake, _env("replay", FAKE_FIXTURE=str(FIXTURES / name)), popen=rec))
    expected = _direct(name)
    assert items == expected
    assert isinstance(items[0], SessionInfo) and isinstance(items[-1], ResultInfo)
    _assert_clean(rec)


def test_items_are_yielded_before_next_line(fake: Preflight, tmp_path: Path) -> None:
    signal_file = tmp_path / "go"
    rec = Recorder()
    gen = _run(fake, _env("wait-signal", FAKE_SIGNAL=str(signal_file)), popen=rec, timeout_s=20)
    with contextlib.closing(gen):
        first = next(gen)  # the fake writes nothing more until the signal file exists
        assert isinstance(first, SessionInfo) and first.session_id == SID
        assert rec.procs[0].poll() is None
        signal_file.write_text("go", encoding="utf-8")
        rest = list(gen)
    assert rest[0].text == "after the signal"
    assert isinstance(rest[-1], ResultInfo)
    assert rec.procs[0].returncode == 0
    _assert_clean(rec)


def test_last_line_without_newline(fake: Preflight) -> None:
    rec = Recorder()
    items = _collect(_run(fake, _env("no-newline"), popen=rec))
    assert isinstance(items[-1], ResultInfo)
    _assert_clean(rec)


@pytest.mark.parametrize(
    "mode,message",
    [("big-line", OUTPUT_TOO_LARGE), ("total", OUTPUT_TOO_LARGE), ("invalid", INVALID_OUTPUT)],
)
def test_bad_output_kills_process(fake: Preflight, mode: str, message: str) -> None:
    rec = Recorder()
    start = time.monotonic()
    exc = _error(_run(fake, _env(mode), popen=rec))
    assert str(exc) == message
    assert isinstance(exc.items[0], SessionInfo)  # type: ignore[attr-defined]
    assert time.monotonic() - start < 10
    _assert_clean(rec)


# --------------------------------------------------------------------------
# 6. deadline and cancel
# --------------------------------------------------------------------------


def test_hanging_claude_times_out(fake: Preflight) -> None:
    rec = Recorder()
    start = time.monotonic()
    exc = _error(_run(fake, _env("hang"), popen=rec, timeout_s=0.5))
    assert str(exc) == TIMED_OUT
    assert time.monotonic() - start < 5
    _assert_clean(rec)


def test_hang_after_first_line_times_out(fake: Preflight) -> None:
    rec = Recorder()
    exc = _error(_run(fake, _env("init-then-hang"), popen=rec, timeout_s=0.7))
    assert str(exc) == TIMED_OUT
    assert [type(i) for i in exc.items] == [SessionInfo]  # type: ignore[attr-defined]
    _assert_clean(rec)


def test_wait_after_eof_respects_deadline(fake: Preflight) -> None:
    rec = Recorder()
    start = time.monotonic()
    exc = _error(_run(fake, _env("result-then-hang"), popen=rec, timeout_s=1.0))
    assert str(exc) == TIMED_OUT
    assert time.monotonic() - start < 6
    _assert_clean(rec)


def test_injected_clock_deadline(fake: Preflight, tmp_path: Path) -> None:
    now = [100.0]
    rec = Recorder()
    gen = _run(
        fake,
        _env("wait-signal", FAKE_SIGNAL=str(tmp_path / "never")),
        popen=rec,
        timeout_s=30,
        clock=lambda: now[0],
    )
    with pytest.raises(ProviderError) as info:
        with contextlib.closing(gen):
            assert isinstance(next(gen), SessionInfo)
            now[0] = 130.0  # the deadline passes while the fake waits
            next(gen)
    assert str(info.value) == TIMED_OUT
    assert info.value.__context__ is None
    _assert_clean(rec)


def test_clock_error_in_watchdog_kills_process(fake: Preflight) -> None:
    """A clock that fails in the watchdog thread trips TIMED_OUT, no hang until EOF."""

    def clock() -> float:
        if threading.current_thread().name == WATCHDOG_THREAD_NAME:
            raise RuntimeError("clock broke")
        return time.monotonic()

    rec = Recorder()
    start = time.monotonic()
    exc = _error(_run(fake, _env("init-then-hang"), popen=rec, timeout_s=60, clock=clock))
    assert str(exc) == TIMED_OUT
    assert time.monotonic() - start < 10
    _assert_clean(rec)


@pytest.mark.parametrize("bad", [RuntimeError("x"), "now", float("nan"), None])
def test_clock_error_in_main_thread(fake: Preflight, bad: Any) -> None:
    calls = [0]

    def clock() -> Any:
        calls[0] += 1
        if calls[0] == 1:
            return 100.0
        if isinstance(bad, Exception):
            raise bad
        return bad

    rec = Recorder()
    exc = _error(_run(fake, _env("hang"), popen=rec, timeout_s=60, clock=clock))
    assert str(exc) == TIMED_OUT
    _assert_clean(rec)


def test_clock_error_at_start_starts_nothing(fake: Preflight) -> None:
    def clock() -> float:
        raise RuntimeError("clock broke")

    exc = _error(run_stream(fake, QUESTION, {}, timeout_s=10, popen=_never, clock=clock))
    assert str(exc) == TIMED_OUT
    assert _watchdogs() == []


def test_cancel_kills_hanging_claude(fake: Preflight) -> None:
    rec = Recorder()
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    start = time.monotonic()
    try:
        exc = _error(_run(fake, _env("hang"), popen=rec, timeout_s=60, cancel=cancel))
    finally:
        timer.cancel()
    assert str(exc) == CANCELLED
    assert time.monotonic() - start < 5
    _assert_clean(rec)


def test_cancel_already_set(fake: Preflight) -> None:
    cancel = threading.Event()
    cancel.set()
    rec = Recorder()
    exc = _error(_run(fake, _env("hang"), popen=rec, cancel=cancel))
    assert str(exc) == CANCELLED
    _assert_clean(rec)


# --------------------------------------------------------------------------
# 7. exit status
# --------------------------------------------------------------------------


def test_nonzero_exit_after_items(fake: Preflight) -> None:
    rec = Recorder()
    env = _env("exit", FAKE_FIXTURE=str(FIXTURES / "session_basic.jsonl"), FAKE_STATUS="4")
    exc = _error(_run(fake, env, popen=rec))
    assert str(exc) == "claude-code: exited with status 4"
    assert exc.items == _direct("session_basic.jsonl")  # type: ignore[attr-defined]
    _assert_clean(rec)


def test_terminated_by_signal(fake: Preflight) -> None:
    rec = Recorder()
    env = _env("signal", FAKE_FIXTURE=str(FIXTURES / "session_basic.jsonl"))
    exc = _error(_run(fake, env, popen=rec))
    assert str(exc) == "claude-code: terminated by signal 15"
    _assert_clean(rec)


def test_exit_zero_without_result(fake: Preflight) -> None:
    rec = Recorder()
    exc = _error(_run(fake, _env("no-result"), popen=rec))
    assert str(exc) == STREAM_ENDED_EARLY
    assert [type(i).__name__ for i in exc.items] == ["SessionInfo", "TextDelta"]  # type: ignore[attr-defined]
    _assert_clean(rec)


def test_nonzero_exit_without_result_reports_status(fake: Preflight) -> None:
    rec = Recorder()
    exc = _error(_run(fake, _env("no-result-exit"), popen=rec))
    assert str(exc) == "claude-code: exited with status 5"
    _assert_clean(rec)


# --------------------------------------------------------------------------
# 8. cleanup on every path
# --------------------------------------------------------------------------


def test_close_mid_stream(fake: Preflight, tmp_path: Path) -> None:
    rec = Recorder()
    gen = _run(fake, _env("wait-signal", FAKE_SIGNAL=str(tmp_path / "never")), popen=rec)
    assert isinstance(next(gen), SessionInfo)
    assert rec.procs[0].poll() is None
    gen.close()
    _assert_clean(rec)


def test_consumer_exception(fake: Preflight, tmp_path: Path) -> None:
    rec = Recorder()
    gen = _run(fake, _env("wait-signal", FAKE_SIGNAL=str(tmp_path / "never")), popen=rec)
    with pytest.raises(RuntimeError):
        with contextlib.closing(gen):
            for _item in gen:
                raise RuntimeError("consumer failed")
    _assert_clean(rec)


class _InterruptingReader(io.RawIOBase):
    def __init__(self, real: Any) -> None:
        self.real = real

    def readline(self, limit: int = -1) -> bytes:  # type: ignore[override]
        raise KeyboardInterrupt

    def close(self) -> None:
        self.real.close()
        super().close()


def test_keyboard_interrupt_is_not_swallowed(fake: Preflight) -> None:
    rec = Recorder()

    def popen(argv: List[str], **kwargs: Any) -> subprocess.Popen:
        proc = rec(argv, **kwargs)
        proc.stdout = _InterruptingReader(proc.stdout)  # type: ignore[assignment]
        return proc

    gen = _run(fake, _env("hang"), popen=popen)
    with pytest.raises(KeyboardInterrupt):
        with contextlib.closing(gen):
            next(gen)
    assert rec.procs[0].poll() is not None
    assert rec.procs[0].stdout.closed
    assert _watchdogs() == []


def test_cleanup_terminates_then_kills() -> None:
    class Stubborn(FakeProc):
        def terminate(self) -> None:
            self.actions.append("terminate")

        def wait(self, timeout: Optional[float] = None) -> int:
            self.actions.append("wait")
            if self.returncode is None:
                raise subprocess.TimeoutExpired("claude", timeout or 0)
            return self.returncode

    proc = Stubborn([])
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    watchdog.start()
    claude_runner._cleanup(proc, watchdog)
    assert proc.actions == ["terminate", "wait", "kill", "wait"]
    assert proc.stdin.closed and proc.stdout.closed
    assert _watchdogs() == []


def test_cleanup_kills_and_closes_after_interrupted_wait() -> None:
    class Interrupted(FakeProc):
        def terminate(self) -> None:
            self.actions.append("terminate")  # ignored by the process

        def wait(self, timeout: Optional[float] = None) -> int:
            self.actions.append("wait")
            if self.actions.count("wait") == 1:
                raise KeyboardInterrupt
            assert self.returncode is not None
            return self.returncode

    proc = Interrupted([])
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    watchdog.start()
    with pytest.raises(KeyboardInterrupt):
        claude_runner._cleanup(proc, watchdog)
    assert proc.actions == ["terminate", "wait", "kill", "wait"]
    assert proc.returncode == -9
    assert proc.stdin.closed and proc.stdout.closed
    assert _watchdogs() == []


def test_cleanup_closes_pipes_when_kill_wait_interrupted() -> None:
    class Interrupted(FakeProc):
        def terminate(self) -> None:
            self.actions.append("terminate")

        def kill(self) -> None:
            self.actions.append("kill")

        def wait(self, timeout: Optional[float] = None) -> int:
            self.actions.append("wait")
            raise KeyboardInterrupt

    proc = Interrupted([])
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    with pytest.raises(KeyboardInterrupt):
        claude_runner._cleanup(proc, watchdog)
    assert proc.actions == ["terminate", "wait", "kill", "wait"]
    assert proc.stdin.closed and proc.stdout.closed


def test_cleanup_skips_signals_for_exited_process() -> None:
    proc = FakeProc([])
    proc.returncode = 0
    watchdog = claude_runner._Watchdog(proc, 1e9, time.monotonic, None)
    claude_runner._cleanup(proc, watchdog)
    assert proc.actions == []


# --------------------------------------------------------------------------
# 9. static error messages, no chaining
# --------------------------------------------------------------------------


@pytest.mark.parametrize("error", [FileNotFoundError(2, "x"), PermissionError(13, "y")])
def test_start_error(fake: Preflight, error: OSError) -> None:
    def popen(*args: Any, **kwargs: Any) -> None:
        raise error

    exc = _error(run_stream(fake, QUESTION, {}, timeout_s=10, popen=popen))
    assert str(exc) == f"claude-code: cannot start claude ({type(error).__name__})"
    assert _watchdogs() == []


def test_missing_binary(fake: Preflight, tmp_path: Path) -> None:
    pre = Preflight(
        claude=str(tmp_path / "missing" / "claude"),
        profile=fake.profile,
        deploy_root=fake.deploy_root,
    )
    exc = _error(run_stream(pre, QUESTION, {}, timeout_s=10))
    assert str(exc) == "claude-code: cannot start claude (FileNotFoundError)"
    assert str(tmp_path) not in str(exc)


@pytest.mark.parametrize("mode", ["invalid", "leak"])
def test_errors_never_echo_secrets(fake: Preflight, tmp_path: Path, mode: str) -> None:
    rec = Recorder()
    question = b"password=" + FAKE_SECRET.encode() + b" check server"
    exc = _error(_run(fake, _env(mode, OS_CLOUD="reader"), popen=rec, question=question))
    text = str(exc) + repr(exc.args)
    for word in (FAKE_SECRET, "password", str(tmp_path), "reader", "check server"):
        assert word not in text
    _assert_clean(rec)


def test_messages_are_static() -> None:
    for message in (TIMED_OUT, CANCELLED, INVALID_QUESTION, QUESTION_TOO_LONG, INVALID_TIMEOUT):
        assert message.startswith("claude-code: ")
    assert "OS_" not in ENV_REFUSED


# --------------------------------------------------------------------------
# 10. isolation
# --------------------------------------------------------------------------


def _imports_runner(name: str) -> bool:
    if name.startswith("."):
        bare = name.lstrip(".")
        return bare == "claude_runner" or bare.startswith("claude_runner.")
    return name == "ostack_agent.claude_runner" or name.startswith("ostack_agent.claude_runner.")


def test_runner_import_matcher() -> None:
    assert _imports_runner("ostack_agent.claude_runner")
    assert _imports_runner("ostack_agent.claude_runner.run_stream")
    assert _imports_runner(".claude_runner")
    assert _imports_runner("..claude_runner")
    assert not _imports_runner("ostack_agent.claude_runners")
    assert not _imports_runner("ostack_agent.providers.claude_code")


def test_no_tool_agent_or_provider_module_imports_runner() -> None:
    offenders = []
    checked = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        # Only the agent application (agent_app.py, wiring part 3a) imports it.
        if rel in ("claude_runner.py", "agent_app.py"):
            continue
        checked.add(rel)
        for name in _imported_modules(path):
            if _imports_runner(name):
                offenders.append((rel, name))
        if "claude_runner" in path.read_text(encoding="utf-8"):
            offenders.append((rel, "string reference"))
    assert offenders == []
    for required in (
        "cli.py",
        "config.py",
        "cphealth.py",
        "detect.py",
        "normalize.py",
        "output.py",
        "readonly.py",
        "redact.py",
        "launcher.py",
        "api/client.py",
        "platform/base.py",
        "agent/loop.py",
        "agent/tools.py",
        "providers/claude_code.py",
        "providers/openai_compat.py",
    ):
        assert required in checked


def test_runner_imports() -> None:
    names = _imported_modules(MODULE)
    tops = {name.split(".")[0] for name in names}
    assert tops <= {
        "contextlib",
        "math",
        "os",
        "signal",
        "subprocess",
        "threading",
        "time",
        "typing",
        "ostack_agent",
    }
    package = {name for name in names if name.startswith("ostack_agent")}
    assert package == {
        "ostack_agent.agent.provider",
        "ostack_agent.agent.provider.ProviderError",
        "ostack_agent.launcher",
        "ostack_agent.launcher.Preflight",
        "ostack_agent.launcher.child_env_copy",
        "ostack_agent.launcher.secret_env_names",
        "ostack_agent.providers.claude_code",
        "ostack_agent.providers.claude_code.MAX_LINE_BYTES",
        "ostack_agent.providers.claude_code.ClaudeStreamState",
        "ostack_agent.providers.claude_code.SessionInfo",
        "ostack_agent.providers.claude_code.StreamItem",
        "ostack_agent.providers.claude_code.stream_argv",
    }


def test_runner_never_uses_a_shell() -> None:
    text = MODULE.read_text(encoding="utf-8")
    assert "shell=True" not in text
    assert "os.system" not in text and "check_output" not in text
    assert text.count("shell=False") == 1
