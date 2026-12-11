"""Tests for the audit log wiring of claude-code ``ask`` and line chat (M5.4 item 1d).

Every log is an :class:`AuditLog` under a temporary home (``tmp_path``),
never the real home. No real ``claude``: either the fake ``claude`` script
of ``tests/test_agent_app_claude_chat.py`` (started only through
``PlanPopen``) replays a fixture, or ``claude_runner.run_stream`` /
``claude_runner.ClaudeCodeSession`` are replaced by scripted fake streams
whose ``close()`` is recorded. Tool outputs carry a unique marker that must
never reach the audit file. All secrets below are fake values.
"""

import json
import os
import stat
from typing import Any, Dict, List, Optional, Sequence

import pytest

from ostack_agent import agent_app, claude_runner, cli
from ostack_agent.agent.provider import TextDelta
from ostack_agent.audit import AuditSession
from ostack_agent.config import load_config
from ostack_agent.providers.claude_code import (
    NOTICE_LOGIN,
    ProviderNotice,
    ResultInfo,
    SessionInfo,
    ToolResultView,
    ToolUseView,
)
from tests.test_agent_app_claude_chat import (
    QUESTION,
    PlanPopen,
    Script,
    _never,
    _preflight,
    _write_config,
)
from tests.test_agent_app_claude_chat import env as env  # noqa: F401  # pytest fixture
from tests.test_audit_wiring import FailingLog, audit_home, log_file, make_log, records

SERVER_ID = "11111111-2222-4333-8444-555555555555"
OUTPUT_MARK = "CLAUDE-TOOL-OUTPUT-MARK-4409-never-in-audit"
OS_PASSWORD = "OsPassFake77"  # noqa: S105 - fictional test value
INLINE_PASSWORD = "InlinePwFake31"  # noqa: S105 - fictional test value
QUESTION_PASSWORD = "QuestionPwFake58"  # noqa: S105 - fictional test value
FIXTURE_MODEL = "claude-model-fixture"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


class FakeStream:
    """A scripted turn stream: floats advance ``clock``, everything else is yielded."""

    def __init__(self, script: Sequence[Any], clock: Optional[Clock] = None) -> None:
        self.script = list(script)
        self.clock = clock
        self.yielded: List[Any] = []
        self.closed = False

    def __iter__(self) -> "FakeStream":
        return self

    def __next__(self) -> Any:
        while self.script:
            item = self.script.pop(0)
            if isinstance(item, float):
                if self.clock is not None:
                    self.clock.now += item
                continue
            self.yielded.append(item)
            return item
        raise StopIteration

    def close(self) -> None:
        self.closed = True


class FakeRunStream:
    """Replaces ``claude_runner.run_stream``: one scripted stream per call."""

    def __init__(self, *streams: FakeStream) -> None:
        self.streams = list(streams)
        self.calls = 0

    def __call__(self, *args: Any, **kwargs: Any) -> FakeStream:
        self.calls += 1
        return self.streams.pop(0)


class FakeSessionClass:
    """Replaces ``claude_runner.ClaudeCodeSession``: scripted streams per turn."""

    def __init__(self, *streams: FakeStream) -> None:
        self.streams = list(streams)
        self.turns: List[str] = []

    def __call__(self, *args: Any, **kwargs: Any) -> "FakeSessionClass":
        return self

    def turn(self, question: str, *, cancel: Any = None) -> FakeStream:
        self.turns.append(question)
        return self.streams.pop(0)

    def reset(self) -> None:
        pass


def _ask(env: Dict[str, Any], question: str = QUESTION, **kw: Any) -> Any:
    out: List[str] = []
    err: List[str] = []
    kw.setdefault("preflight", _preflight(env))
    kw.setdefault("popen", PlanPopen())
    code = agent_app.run_ask_claude_code(
        load_config(), question, out=out.append, err=err.append, **kw
    )
    return code, out, err


def _chat(env: Dict[str, Any], lines: Sequence[Any], **kw: Any) -> Any:
    out: List[str] = []
    err: List[str] = []
    kw.setdefault("preflight", _preflight(env))
    kw.setdefault("popen", PlanPopen())
    code = agent_app.run_chat_claude_code(
        load_config(),
        read_line=Script(lines),
        out=out.append,
        err=err.append,
        columns=lambda: 100,
        **kw,
    )
    return code, out, err


def _tools_script(clock_steps: bool = True) -> List[Any]:
    """Two tool uses of one message, answered one after the other, then an answer."""
    bash = f"ostack info server {SERVER_ID} --os-password {OS_PASSWORD}"
    return [
        SessionInfo(session_id="s", model=FIXTURE_MODEL),
        TextDelta(text="Checking."),
        ToolUseView(id="t1", name="Bash", summary=bash),
        ToolUseView(id="t2", name="Read", summary='{"file_path":"./notes.txt"}'),
        ToolUseView(id="t3", name="Bash", summary="ostack cp-health"),
        2.0,
        ToolResultView(tool_use_id="t1", is_error=False, output=OUTPUT_MARK),
        3.0,
        ToolResultView(tool_use_id="t2", is_error=True, output=OUTPUT_MARK),
        TextDelta(text="Done."),
        ResultInfo(is_error=False, subtype="success", num_turns=2),
    ]


def _file_text(env: Dict[str, Any]) -> str:
    return log_file(env).read_text(encoding="ascii")


def _assert_private(env: Dict[str, Any]) -> None:
    assert stat.S_IMODE(os.stat(log_file(env)).st_mode) == 0o600


# --------------------------------------------------------------------------
# argv of a tool use
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, summary, argv",
    [
        ("Bash", f"ostack info server {SERVER_ID}", ["ostack", "info", "server", SERVER_ID]),
        (
            "Bash",
            "ostack logs nova --req-id 'req-1 x'",
            ["ostack", "logs", "nova", "--req-id", "req-1 x"],
        ),
        ("Bash", 'echo "unterminated', ["Bash", 'echo "unterminated']),
        ("Bash", "", ["Bash", ""]),
        ("Read", '{"file_path":"./a"}', ["Read", '{"file_path":"./a"}']),
        ("Grep", "ostack info server", ["Grep", "ostack info server"]),
    ],
)
def test_claude_audit_argv(name, summary, argv):
    view = ToolUseView(id="t", name=name, summary=summary)
    assert agent_app.claude_audit_argv(view) == argv


# --------------------------------------------------------------------------
# ask
# --------------------------------------------------------------------------


def test_ask_records_question_and_tool_with_fake_claude(env):
    popen = PlanPopen()
    code, out, _err = _ask(env, popen=popen, audit=make_log(env))
    assert code == 0 and out
    popen.assert_reaped()
    rows = records(env)
    assert [row["event"] for row in rows] == ["question", "tool"]
    question, tool = rows
    assert question["provider"] == "claude-code"
    assert question["model"] == "m"
    assert question["question"] == QUESTION
    assert tool["session"] == question["session"]
    assert tool["argv"] == ["ostack", "info", "server", SERVER_ID]
    assert tool["exit"] == 0
    text = _file_text(env)
    # The tool output of the fixture is never written.
    assert "connection failed" not in text and "hunter2" not in text
    _assert_private(env)


def test_ask_question_written_before_claude_starts(env):
    seen: List[List[str]] = []
    popen = PlanPopen()

    def checking_popen(argv: List[str], **kwargs: Any) -> Any:
        seen.append([row["event"] for row in records(env)])
        return popen(argv, **kwargs)

    code, _out, _err = _ask(env, popen=checking_popen, audit=make_log(env))
    assert code == 0
    assert seen == [["question"]]


def test_ask_model_null_without_configured_model(env):
    _write_config(env, "agent:\n  provider: claude-code\n")
    code, _out, _err = _ask(env, audit=make_log(env))
    assert code == 0
    assert records(env)[0]["model"] is None


def test_ask_one_new_session_per_process(env):
    _ask(env, audit=make_log(env))
    _ask(env, audit=make_log(env))
    questions = [row for row in records(env) if row["event"] == "question"]
    assert len(questions) == 2
    assert questions[0]["session"] != questions[1]["session"]


def test_ask_uses_default_audit_log(env, monkeypatch):
    logs: List[Any] = []

    def factory() -> Any:
        logs.append(make_log(env))
        return logs[-1]

    monkeypatch.setattr(agent_app, "new_audit_log", factory)
    code, _out, _err = _ask(env)
    assert code == 0 and len(logs) == 1
    assert [row["event"] for row in records(env)] == ["question", "tool"]


@pytest.mark.parametrize("json_out", [False, True])
def test_ask_question_failure_starts_no_claude(env, json_out):
    log = FailingLog(fail_question=True)
    code, out, err = _ask(env, popen=_never, audit=log, json_out=json_out)
    assert code == 1 and out == []
    assert err.count(agent_app.AUDIT_QUESTION_FAILED) == 1
    assert log.questions == [] and log.tools == []


def test_ask_setup_failure_writes_nothing(env):
    code, _out, _err = _ask(
        env, popen=_never, preflight=_preflight(env, euid=0, name="root"), audit=make_log(env)
    )
    assert code == 1
    assert not (audit_home(env) / ".local").exists()


def test_ask_token_failure_writes_nothing(env, monkeypatch):
    from ostack_agent import provider_token

    def broken() -> Any:
        raise provider_token.TokenError("x")

    monkeypatch.setattr(agent_app, "load_provider_token", broken)
    code, _out, _err = _ask(env, popen=_never, audit=make_log(env))
    assert code == 1
    assert not (audit_home(env) / ".local").exists()


@pytest.mark.parametrize("question", ["", "x" * (cli.MAX_QUESTION_LEN + 1), "a\udcff"])
def test_ask_invalid_question_writes_nothing(env, question):
    code, _out, _err = _ask(env, question, popen=_never, audit=make_log(env))
    assert code == 2
    assert not (audit_home(env) / ".local").exists()


def test_ask_tool_records_from_stream(env, monkeypatch):
    clock = Clock()
    stream = FakeStream(_tools_script(), clock)
    monkeypatch.setattr(claude_runner, "run_stream", FakeRunStream(stream))
    question = f"why? password={QUESTION_PASSWORD}"
    code, out, _err = _ask(env, question, popen=_never, audit=make_log(env), clock=clock)
    assert code == 0 and out == ["Done."]
    rows = records(env)
    assert [row["event"] for row in rows] == ["question", "tool", "tool"]
    first, second = rows[1], rows[2]
    assert first["argv"][:4] == ["ostack", "info", "server", SERVER_ID]
    assert first["exit"] == 0 and first["duration_ms"] == 2000
    assert second["argv"] == ["Read", '{"file_path":"./notes.txt"}']
    assert second["exit"] == 1 and second["duration_ms"] == 3000
    text = _file_text(env)
    for leak in (OUTPUT_MARK, OS_PASSWORD, QUESTION_PASSWORD):
        assert leak not in text
    # t3 got no result: never written.
    assert "cp-health" not in text
    _assert_private(env)


def test_tool_duration_starts_at_later_tool_use(env, monkeypatch):
    clock = Clock()
    script = [
        ToolUseView(id="a", name="Bash", summary="ostack detect"),
        1.0,
        ToolResultView(tool_use_id="a", is_error=False, output=OUTPUT_MARK),
        4.0,
        ToolUseView(id="b", name="Bash", summary="ostack cp-health"),
        0.5,
        ToolResultView(tool_use_id="b", is_error=False, output=OUTPUT_MARK),
        ResultInfo(is_error=False, subtype="success", num_turns=2),
    ]
    monkeypatch.setattr(claude_runner, "run_stream", FakeRunStream(FakeStream(script, clock)))
    code, _out, _err = _ask(env, popen=_never, audit=make_log(env), clock=clock)
    assert code == 0
    assert [row.get("duration_ms") for row in records(env)[1:]] == [1000, 500]


def test_tool_ids_matched_fifo(env, monkeypatch):
    script = [
        ToolUseView(id="dup", name="Bash", summary="ostack detect"),
        ToolUseView(id="dup", name="Bash", summary="ostack cp-health"),
        ToolResultView(tool_use_id="dup", is_error=False, output=OUTPUT_MARK),
        ToolResultView(tool_use_id="dup", is_error=True, output=OUTPUT_MARK),
        ToolResultView(tool_use_id="unknown", is_error=False, output=OUTPUT_MARK),
        ResultInfo(is_error=False, subtype="success", num_turns=2),
    ]
    monkeypatch.setattr(claude_runner, "run_stream", FakeRunStream(FakeStream(script)))
    _ask(env, popen=_never, audit=make_log(env))
    tools = records(env)[1:]
    assert [(row["argv"], row["exit"]) for row in tools] == [
        (["ostack", "detect"], 0),
        (["ostack", "cp-health"], 1),
    ]


def test_nothing_recorded_after_provider_notice(env, monkeypatch):
    script = [
        ToolUseView(id="a", name="Bash", summary="ostack detect"),
        ProviderNotice(kind=NOTICE_LOGIN),
        ToolResultView(tool_use_id="a", is_error=False, output=OUTPUT_MARK),
        ToolUseView(id="b", name="Bash", summary="ostack cp-health"),
        ToolResultView(tool_use_id="b", is_error=False, output=OUTPUT_MARK),
        ResultInfo(is_error=True, subtype="error", num_turns=1),
    ]
    monkeypatch.setattr(claude_runner, "run_stream", FakeRunStream(FakeStream(script)))
    code, _out, _err = _ask(env, popen=_never, audit=make_log(env))
    assert code == 1
    assert [row["event"] for row in records(env)] == ["question"]


def test_ask_secrets_in_bash_command_redacted(env, monkeypatch):
    script = [
        ToolUseView(
            id="a",
            name="Bash",
            summary=f"ostack os server list --os-password {OS_PASSWORD} password={INLINE_PASSWORD}",
        ),
        ToolResultView(tool_use_id="a", is_error=False, output=OUTPUT_MARK),
        ResultInfo(is_error=False, subtype="success", num_turns=1),
    ]
    monkeypatch.setattr(claude_runner, "run_stream", FakeRunStream(FakeStream(script)))
    code, _out, _err = _ask(env, popen=_never, audit=make_log(env))
    assert code == 0
    text = _file_text(env)
    assert OS_PASSWORD not in text and INLINE_PASSWORD not in text
    assert records(env)[1]["argv"][:4] == ["ostack", "os", "server", "list"]


@pytest.mark.parametrize("json_out", [False, True])
def test_ask_tool_failure_closes_stream_and_stops(env, monkeypatch, json_out):
    stream = FakeStream(_tools_script())
    monkeypatch.setattr(claude_runner, "run_stream", FakeRunStream(stream))
    log = FailingLog(fail_tool=True)
    code, out, err = _ask(env, popen=_never, audit=log, json_out=json_out)
    assert code == 1
    assert stream.closed
    # Iteration stopped at the first result: nothing after it was read.
    assert isinstance(stream.yielded[-1], ToolResultView)
    assert stream.yielded[-1].tool_use_id == "t1"
    assert len(log.questions) == 1 and log.tools == []
    assert err.count(agent_app.AUDIT_TOOL_FAILED) == 1
    assert any(line.startswith("ostack-agent: turn stopped (error)") for line in err)
    if json_out:
        assert json.loads(out[0])["stop_reason"] == "error"


def test_ask_tool_failure_reaps_fake_claude(env):
    popen = PlanPopen()
    code, _out, err = _ask(env, popen=popen, audit=FailingLog(fail_tool=True))
    assert code == 1
    popen.assert_reaped()
    assert err.count(agent_app.AUDIT_TOOL_FAILED) == 1


# --------------------------------------------------------------------------
# line chat
# --------------------------------------------------------------------------


def test_chat_one_session_across_clear_and_reported_model(env):
    code, _out, _err = _chat(env, [QUESTION, "/clear", QUESTION], audit=make_log(env))
    assert code == 0
    rows = records(env)
    assert [row["event"] for row in rows] == ["question", "tool", "question", "tool"]
    assert len({row["session"] for row in rows}) == 1
    assert all(row["provider"] == "claude-code" for row in rows if row["event"] == "question")
    # The configured model before claude reported one, then the reported one.
    assert [rows[0]["model"], rows[2]["model"]] == ["m", FIXTURE_MODEL]
    _assert_private(env)


def test_chat_commands_and_invalid_questions_not_recorded(env):
    lines = ["/help", "/model", "/export", "/unknown password=x", "   ", "a\udcff", "/exit"]
    code, _out, _err = _chat(env, lines, popen=_never, audit=make_log(env))
    assert code == 0
    assert not (audit_home(env) / ".local").exists()


def test_chat_setup_failure_writes_nothing(env):
    preflight = _preflight(env, euid=0, name="root")
    code, _out, _err = _chat(
        env, [QUESTION], popen=_never, preflight=preflight, audit=make_log(env)
    )
    assert code == 1
    assert not (audit_home(env) / ".local").exists()


def test_chat_question_failure_skips_turn_and_export(env):
    log = FailingLog(fail_question=True)
    code, out, err = _chat(env, [QUESTION, "/export"], popen=_never, audit=log)
    assert code == 0 and out == []
    assert err.count(agent_app.AUDIT_QUESTION_FAILED) == 1
    assert agent_app.NOTHING_TO_EXPORT in err
    assert log.tools == []


def test_chat_tool_failure_stops_turn_and_chat_goes_on(env, monkeypatch):
    first = FakeStream(_tools_script())
    second = FakeStream([TextDelta(text="Second."), ResultInfo(False, "success", 1)])
    session = FakeSessionClass(first, second)
    monkeypatch.setattr(claude_runner, "ClaudeCodeSession", session)
    log = FailingLog(fail_tool=True)
    code, out, err = _chat(env, [QUESTION, "next question"], popen=_never, audit=log)
    assert code == 0
    assert first.closed and second.closed
    assert first.yielded[-1] == ToolResultView(tool_use_id="t1", is_error=False, output=OUTPUT_MARK)
    assert session.turns == [QUESTION, "next question"]
    assert err.count(agent_app.AUDIT_TOOL_FAILED) == 1
    assert any(line.startswith("ostack-agent: turn stopped (error)") for line in err)
    assert out[-1] == "Second."
    assert len(log.questions) == 2


def test_chat_tool_records_from_stream(env, monkeypatch):
    clock = Clock()
    session = FakeSessionClass(FakeStream(_tools_script(), clock))
    monkeypatch.setattr(claude_runner, "ClaudeCodeSession", session)
    code, _out, _err = _chat(env, [QUESTION], popen=_never, audit=make_log(env), clock=clock)
    assert code == 0
    tools = records(env)[1:]
    assert [(row["exit"], row["duration_ms"]) for row in tools] == [(0, 2000), (1, 3000)]
    text = _file_text(env)
    assert OUTPUT_MARK not in text and OS_PASSWORD not in text


def test_chat_uses_one_default_audit_log(env, monkeypatch):
    logs: List[Any] = []

    def factory() -> Any:
        logs.append(make_log(env))
        return logs[-1]

    monkeypatch.setattr(agent_app, "new_audit_log", factory)
    code, _out, _err = _chat(env, [QUESTION, QUESTION])
    assert code == 0 and len(logs) == 1
    assert [row["event"] for row in records(env)].count("question") == 2


# --------------------------------------------------------------------------
# recorder unit
# --------------------------------------------------------------------------


def test_recorder_failure_calls_on_failure_and_raises():
    from ostack_agent.audit import AuditError

    failures: List[str] = []
    session = AuditSession(FailingLog(fail_tool=True), "claude-code")  # type: ignore[arg-type]
    recorder = agent_app.ClaudeAuditRecorder(session, Clock(), lambda: failures.append("x"))
    recorder.on_item(ToolUseView(id="a", name="Bash", summary="ostack detect"))
    with pytest.raises(AuditError):
        recorder.on_item(ToolResultView(tool_use_id="a", is_error=False, output=OUTPUT_MARK))
    assert failures == ["x"]


# --------------------------------------------------------------------------
# credential role class (M5.5 R4-e7b)
# --------------------------------------------------------------------------

CRED_LEAKMARK = "LEAKMARK-claude-cred-2290"


@pytest.mark.parametrize(
    "role, want, line",
    [
        ("admin", "admin", agent_app.CREDENTIAL_ADMIN),
        ("reader", "reader", "credential: reader"),
        ("member", "member", "credential: member"),
        ("unknown", "unknown", "credential: unknown"),
        (None, None, agent_app.CREDENTIAL_UNREADABLE),
        (CRED_LEAKMARK, None, agent_app.CREDENTIAL_UNREADABLE),
        (ValueError(CRED_LEAKMARK), None, agent_app.CREDENTIAL_UNREADABLE),
    ],
)
def test_chat_records_the_probed_credential_class(env, monkeypatch, role, want, line):
    calls: List[Any] = []

    def probe() -> Any:
        calls.append(())
        if isinstance(role, BaseException):
            raise role
        return role

    monkeypatch.setattr(agent_app, "credential_probe", probe)
    code, _out, err = _chat(env, [QUESTION, "/clear", QUESTION], audit=make_log(env))
    assert code == 0
    assert calls == [()]
    assert err.count(line) == 1
    rows = [row for row in records(env) if row["event"] == "question"]
    assert len(rows) == 2
    assert [row["credential"] for row in rows] == [want, want]
    assert len({row["session"] for row in records(env)}) == 1
    assert CRED_LEAKMARK not in _file_text(env)


def test_chat_credential_is_set_before_the_first_question(env, monkeypatch):
    seen: List[Any] = []
    real = AuditSession.question

    def spy(self: Any, model: Any, question: Any) -> None:
        seen.append(self.credential)
        real(self, model, question)

    monkeypatch.setattr(agent_app, "credential_probe", lambda: "admin")
    monkeypatch.setattr(AuditSession, "question", spy)
    code, _out, _err = _chat(env, [QUESTION], audit=make_log(env))
    assert code == 0 and seen == ["admin"]


def test_ask_records_credential_null_and_never_probes(env, monkeypatch):
    calls: List[Any] = []
    monkeypatch.setattr(agent_app, "credential_probe", lambda: calls.append(()) or "admin")
    code, _out, _err = _ask(env, audit=make_log(env))
    assert code == 0 and calls == []
    question = records(env)[0]
    assert question["event"] == "question" and question["credential"] is None
