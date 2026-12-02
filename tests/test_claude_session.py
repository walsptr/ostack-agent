"""Tests for :class:`ClaudeCodeSession` (claude-code provider part 3c).

No test runs the real ``claude``: the binary is a fake Python script in
``tmp_path`` that appends its argv to a record file and behaves as the
control file says (one mode and one session id per turn), so the test can
change the behaviour between turns of one session (whose env is fixed).
"""

import contextlib
import gc
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from ostack_agent.agent.provider import ProviderError
from ostack_agent.claude_runner import (
    CANCELLED,
    ENV_REFUSED,
    INVALID_QUESTION,
    INVALID_TIMEOUT,
    MAX_QUESTION_BYTES,
    QUESTION_TOO_LONG,
    TIMED_OUT,
    TURN_ACTIVE,
    ClaudeCodeSession,
)
from ostack_agent.launcher import SECRET_ENV_VARS, Preflight
from ostack_agent.providers.claude_code import (
    INVALID_OUTPUT,
    STREAM_ENDED_EARLY,
    ResultInfo,
    SessionInfo,
    TextDelta,
    stream_argv,
)
from tests.test_claude_runner import FakeProc, Recorder, _assert_clean, _fixture_lines, _watchdogs

SID_A = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"
SID_B = "11111111-2222-4333-8444-555555555555"
FAKE_SECRET = "hunter2"  # noqa: S105 - fictional test value
FAKE_OS_PASSWORD = "fake-os-password-value"  # noqa: S105 - fictional test value
QUESTION = "why is server 22222222-3333-4444-8555-666666666666 in ERROR?"

FAKE_CLAUDE = r"""
import json
import os
import sys
import time

with open(os.environ["FAKE_CONTROL"], encoding="utf-8") as handle:
    mode, sid = handle.read().split()
question = sys.stdin.buffer.read()
with open(os.environ["FAKE_RECORD"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": sys.argv, "stdin": question.decode("utf-8")}) + "\n")
out = sys.stdout.buffer


def emit(obj):
    out.write(json.dumps(obj).encode("utf-8") + b"\n")
    out.flush()


emit({"type": "system", "subtype": "init", "session_id": sid, "model": "m"})
if mode == "hang":
    time.sleep(60)
    sys.exit(0)
if mode == "invalid":
    out.write(b"password=hunter2 not json\n")
    out.flush()
    time.sleep(60)
content = [{"type": "text", "text": "answer password=hunter2"}]
emit({"type": "assistant", "message": {"content": content}, "session_id": sid})
if mode == "fail":
    sys.exit(4)
if mode == "no-result":
    sys.exit(0)
emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
      "session_id": sid, "usage": {"input_tokens": 1, "output_tokens": 2}})
"""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


class Fake:
    def __init__(self, tmp_path: Path) -> None:
        root = tmp_path / "deploy"
        (root / "runtime").mkdir(parents=True)
        profile = root / "runtime" / "claude-settings.json"
        profile.write_text("{}", encoding="utf-8")
        binary = tmp_path / "bin" / "claude"
        binary.parent.mkdir()
        binary.write_text(f"#!{sys.executable} -I\n" + FAKE_CLAUDE, encoding="utf-8")
        binary.chmod(0o755)
        self.pre = Preflight(claude=str(binary), profile=str(profile), deploy_root=str(root))
        self.control = tmp_path / "control"
        self.record = tmp_path / "record.jsonl"
        self.env = {
            "LC_ALL": "C",
            "FAKE_CONTROL": str(self.control),
            "FAKE_RECORD": str(self.record),
        }
        self.rec = Recorder()

    def next_turn(self, mode: str, sid: str = SID_A) -> None:
        self.control.write_text(f"{mode} {sid}", encoding="utf-8")

    def session(self, **kwargs: Any) -> ClaudeCodeSession:
        kwargs.setdefault("timeout_s", 30)
        kwargs.setdefault("popen", self.rec)
        return ClaudeCodeSession(self.pre, self.env, **kwargs)

    def argvs(self) -> List[List[str]]:
        lines = self.record.read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["argv"] for line in lines]

    def stdins(self) -> List[str]:
        lines = self.record.read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["stdin"] for line in lines]


@pytest.fixture()
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path)


def _never(*args: Any, **kwargs: Any) -> None:
    pytest.fail("popen must not be called")


def _collect(turn: Any) -> List[Any]:
    with contextlib.closing(turn):
        return list(turn)


def _error(turn: Any) -> ProviderError:
    with pytest.raises(ProviderError) as info:
        with contextlib.closing(turn):
            for _item in turn:
                pass
    exc = info.value
    assert exc.__cause__ is None and exc.__context__ is None
    return exc


def _resume_of(argv: List[str]) -> Optional[str]:
    if "--resume" not in argv:
        return None
    return argv[argv.index("--resume") + 1]


# --------------------------------------------------------------------------
# 1. construction
# --------------------------------------------------------------------------


def test_new_session_has_no_id(fake: Fake) -> None:
    session = fake.session(popen=_never)
    assert session.session_id is None
    session.reset()
    assert session.session_id is None


def test_bad_pre(fake: Fake) -> None:
    with pytest.raises(TypeError):
        ClaudeCodeSession(object(), {}, timeout_s=10, popen=_never)  # type: ignore[arg-type]


@pytest.mark.parametrize("env", [[("A", "b")], {"A": 1}, {1: "a"}, None])
def test_bad_env_type(fake: Fake, env: Any) -> None:
    with pytest.raises(TypeError):
        ClaudeCodeSession(fake.pre, env, timeout_s=10, popen=_never)


@pytest.mark.parametrize("name", SECRET_ENV_VARS)
def test_secret_env_refused(fake: Fake, name: str) -> None:
    with pytest.raises(ValueError) as info:
        ClaudeCodeSession(fake.pre, {name: FAKE_OS_PASSWORD}, timeout_s=10, popen=_never)
    assert str(info.value) == ENV_REFUSED
    assert FAKE_OS_PASSWORD not in str(info.value)


@pytest.mark.parametrize("timeout", [0, -1, 1800.5, True, float("nan"), "5", None])
def test_bad_timeout(fake: Fake, timeout: Any) -> None:
    with pytest.raises(ValueError) as info:
        ClaudeCodeSession(fake.pre, {}, timeout_s=timeout, popen=_never)
    assert str(info.value) == INVALID_TIMEOUT


def test_env_is_copied_at_construction(fake: Fake) -> None:
    env = dict(fake.env)
    session = ClaudeCodeSession(fake.pre, env, timeout_s=30, popen=fake.rec)
    env["OS_PASSWORD"] = FAKE_OS_PASSWORD  # a later change must not reach claude
    fake.next_turn("ok")
    _collect(session.turn(QUESTION))
    assert "OS_PASSWORD" not in fake.rec.calls[0]["env"]
    _assert_clean(fake.rec)


# --------------------------------------------------------------------------
# 2. question
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question,message",
    [
        (b"bytes question", INVALID_QUESTION),
        (None, INVALID_QUESTION),
        ("", INVALID_QUESTION),
        (" \n\t ", INVALID_QUESTION),
        ("password=hunter2 \ud800", INVALID_QUESTION),
        ("\udcff", INVALID_QUESTION),
        ("\U0001f600" * (MAX_QUESTION_BYTES // 4 + 1), QUESTION_TOO_LONG),
    ],
)
def test_invalid_question(fake: Fake, question: Any, message: str) -> None:
    session = fake.session(popen=_never)
    with pytest.raises(ValueError) as info:
        session.turn(question)
    assert str(info.value) == message
    assert FAKE_SECRET not in str(info.value)
    assert info.value.__context__ is None
    # A rejected question does not block the session.
    assert session._active is None


def test_question_is_sent_utf8_on_stdin(fake: Fake) -> None:
    question = "kenapa server gagal? é中"
    fake.next_turn("ok")
    session = fake.session()
    _collect(session.turn(question))
    assert fake.stdins() == [question]
    assert not any(question in arg for arg in fake.argvs()[0])
    _assert_clean(fake.rec)


# --------------------------------------------------------------------------
# 3. resume across turns
# --------------------------------------------------------------------------


def test_first_turn_new_then_resume(fake: Fake) -> None:
    session = fake.session()
    for _ in range(3):
        fake.next_turn("ok", SID_A)
        items = _collect(session.turn(QUESTION))
        assert isinstance(items[0], SessionInfo) and isinstance(items[-1], ResultInfo)
        assert isinstance(items[1], TextDelta)
        assert session.session_id == SID_A
    assert [c["argv"] for c in fake.rec.calls] == [
        stream_argv(fake.pre),
        stream_argv(fake.pre, SID_A),
        stream_argv(fake.pre, SID_A),
    ]
    # What the fake process itself received (argv[0] is the script path).
    assert [argv[1:] for argv in fake.argvs()] == [
        stream_argv(fake.pre)[1:],
        stream_argv(fake.pre, SID_A)[1:],
        stream_argv(fake.pre, SID_A)[1:],
    ]
    _assert_clean(fake.rec)


def test_forked_session_id_is_adopted(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    fake.next_turn("ok", SID_B)  # resume of A reports B
    _collect(session.turn(QUESTION))
    assert session.session_id == SID_B
    fake.next_turn("ok", SID_B)
    _collect(session.turn(QUESTION))
    assert [_resume_of(argv) for argv in fake.argvs()] == [None, SID_A, SID_B]
    _assert_clean(fake.rec)


def test_reset_starts_a_new_conversation(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    session.reset()
    assert session.session_id is None
    fake.next_turn("ok", SID_B)
    _collect(session.turn(QUESTION))
    assert [_resume_of(argv) for argv in fake.argvs()] == [None, None]
    assert session.session_id == SID_B


# --------------------------------------------------------------------------
# 4. failed turns keep the old id
# --------------------------------------------------------------------------


FAILURES = [
    ("fail", {}, "claude-code: exited with status 4"),
    ("hang", {"timeout_s": 0.5}, TIMED_OUT),
    ("invalid", {}, INVALID_OUTPUT),
    ("no-result", {}, STREAM_ENDED_EARLY),
]


@pytest.mark.parametrize("mode,kwargs,message", FAILURES)
def test_failed_turn_keeps_previous_id(fake: Fake, mode: str, kwargs: Dict, message: str) -> None:
    session = fake.session(**kwargs)
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    fake.next_turn(mode, SID_B)  # the failed turn reports another id
    exc = _error(session.turn(QUESTION))
    assert str(exc) == message
    assert session.session_id == SID_A
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    assert [_resume_of(argv) for argv in fake.argvs()] == [None, SID_A, SID_A]
    _assert_clean(fake.rec)


@pytest.mark.parametrize("mode,kwargs,message", FAILURES)
def test_failed_first_turn_keeps_no_id(fake: Fake, mode: str, kwargs: Dict, message: str) -> None:
    session = fake.session(**kwargs)
    fake.next_turn(mode, SID_B)
    exc = _error(session.turn(QUESTION))
    assert str(exc) == message
    assert session.session_id is None
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    assert [_resume_of(argv) for argv in fake.argvs()] == [None, None]
    _assert_clean(fake.rec)


def test_cancelled_turn_keeps_previous_id(fake: Fake) -> None:
    session = fake.session(timeout_s=60)
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    fake.next_turn("hang", SID_B)
    cancel = threading.Event()
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    try:
        exc = _error(session.turn(QUESTION, cancel=cancel))
    finally:
        timer.cancel()
    assert str(exc) == CANCELLED
    assert session.session_id == SID_A
    _assert_clean(fake.rec)


def test_turn_closed_early_keeps_id_and_reaps(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    fake.next_turn("hang", SID_B)
    turn = session.turn(QUESTION)
    first = next(turn)
    assert isinstance(first, SessionInfo) and first.session_id == SID_B
    assert fake.rec.procs[-1].poll() is None
    turn.close()
    assert session.session_id == SID_A
    _assert_clean(fake.rec)
    with pytest.raises(StopIteration):
        next(turn)
    turn.close()  # idempotent


def test_consumer_exception_keeps_id(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("hang", SID_B)
    with pytest.raises(RuntimeError, match="consumer"):
        with contextlib.closing(session.turn(QUESTION)) as turn:
            for _item in turn:
                raise RuntimeError("consumer failed")
    assert session.session_id is None
    _assert_clean(fake.rec)
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))  # the session is free again


def test_start_error_releases_session(fake: Fake) -> None:
    def popen(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError(2, "x")

    session = fake.session(popen=popen)
    exc = _error(session.turn(QUESTION))
    assert str(exc) == "claude-code: cannot start claude (FileNotFoundError)"
    assert session.session_id is None
    assert session._active is None


def test_keyboard_interrupt_releases_session(fake: Fake) -> None:
    class Interrupting(FakeProc):
        pass

    proc = Interrupting(_fixture_lines())

    def readline(limit: int = -1) -> bytes:
        raise KeyboardInterrupt

    proc.stdout.readline = readline  # type: ignore[method-assign]
    session = fake.session(popen=lambda *a, **k: proc)
    turn = session.turn(QUESTION)
    with pytest.raises(KeyboardInterrupt):
        next(turn)
    assert session._active is None and session.session_id is None
    assert proc.stdout.closed and _watchdogs() == []


# --------------------------------------------------------------------------
# 5. one turn at a time
# --------------------------------------------------------------------------


def test_second_turn_while_first_unstarted(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("ok", SID_A)
    first = session.turn(QUESTION)
    with pytest.raises(RuntimeError) as info:
        session.turn(QUESTION)
    assert str(info.value) == TURN_ACTIVE
    first.close()  # closed before it ever started: no process
    assert fake.rec.procs == []
    _collect(session.turn(QUESTION))
    assert session.session_id == SID_A


def test_second_turn_while_first_running(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("hang", SID_A)
    first = session.turn(QUESTION)
    assert isinstance(next(first), SessionInfo)
    with pytest.raises(RuntimeError) as info:
        session.turn(QUESTION)
    assert str(info.value) == TURN_ACTIVE
    with pytest.raises(RuntimeError):
        session.reset()
    assert len(fake.rec.procs) == 1  # no second process
    first.close()
    _assert_clean(fake.rec)
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    assert [_resume_of(argv) for argv in fake.argvs()] == [None, None]


def test_exhausted_turn_frees_session(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("ok", SID_A)
    turn = session.turn(QUESTION)
    for _item in turn:
        pass  # exhausted without close()
    assert session._active is None
    _collect(session.turn(QUESTION))


def test_dropped_turn_is_closed(fake: Fake) -> None:
    session = fake.session()
    fake.next_turn("hang", SID_A)
    turn = session.turn(QUESTION)
    next(turn)
    del turn
    gc.collect()
    assert session._active is None
    deadline = time.monotonic() + 10
    while fake.rec.procs[0].poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    _assert_clean(fake.rec)


# --------------------------------------------------------------------------
# 6. no echo, no chaining
# --------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["invalid", "fail"])
def test_errors_never_echo(fake: Fake, tmp_path: Path, mode: str) -> None:
    session = fake.session()
    fake.next_turn("ok", SID_A)
    _collect(session.turn(QUESTION))
    fake.next_turn(mode, SID_B)
    question = "password=" + FAKE_SECRET + " check server"
    exc = _error(session.turn(question))
    text = str(exc) + repr(exc.args)
    for word in (FAKE_SECRET, "password", "check server", str(tmp_path), SID_A, SID_B, "LC_ALL"):
        assert word not in text
    _assert_clean(fake.rec)


def test_runtime_error_is_static(fake: Fake) -> None:
    assert TURN_ACTIVE.startswith("claude-code: ")
    session = fake.session(popen=_never)
    turn = session.turn(QUESTION)
    with pytest.raises(RuntimeError) as info:
        session.turn("password=" + FAKE_SECRET)
    assert FAKE_SECRET not in str(info.value)
    turn.close()
