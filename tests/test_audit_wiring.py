"""Tests for the audit log wiring of openai-compat ``ask`` and line chat (M5.4 item 1b).

Every log is an :class:`AuditLog` under a temporary home (``tmp_path``),
never the real home. The provider is a scripted fake; the in-process
``ostack`` tool runs with its click invocation (``tools._invoke``) replaced
by a fake that returns a unique output marker, which must never reach the
audit file. All secrets below are fake values.
"""

import json
import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, doctor, provider_token
from ostack_agent.agent import tools
from ostack_agent.agent.loop import STOP_ERROR
from ostack_agent.agent.provider import TextDelta, ToolCall
from ostack_agent.audit import ERR_WRITE, AuditError, AuditLog
from tests.test_agent_app import (
    ENV_NAME,
    FAKE_KEY,
    Factory,
    Scripted,
    _call,
    _config,
    _user_preflight,
    make_env,
)
from tests.test_agent_app_chat import Lines
from tests.test_agent_eval_cli import EVAL_DIR, NAME
from tests.test_agent_eval_cli import _provider as eval_provider

# Saved before tests/conftest.py replaces it for every test.
REAL_NEW_AUDIT_LOG = agent_app.new_audit_log

OUTPUT_MARK = "TOOL-OUTPUT-MARK-7731-never-in-audit"
QUESTION = "is the control plane healthy?"
MODELS = "  models:\n    - example-model\n    - small-model\n"
SECRETS = ("Hunter2-fake-pw", "OsPassFake99", "ArgvPassFake42", "TokFake-abcdef")
TOOL_SECONDS = 2.5

runner = CliRunner()


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    return make_env(tmp_path, monkeypatch)


class Clock:
    """Manual monotonic clock; the fake tool advances it by TOOL_SECONDS."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def invoked(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> List[Tuple[str, ...]]:
    """The ``ostack`` argv of every run tool; each returns exit 3 and the marker."""
    calls: List[Tuple[str, ...]] = []

    def fake_invoke(argv: Sequence[str]) -> Tuple[int, str, str]:
        calls.append(tuple(argv))
        clock.now += TOOL_SECONDS
        return 3, OUTPUT_MARK + "\n", ""

    monkeypatch.setattr(tools, "_invoke", fake_invoke)
    return calls


def audit_home(env: Dict[str, Any]) -> Path:
    home = env["tmp"] / "audit-home"
    home.mkdir(mode=0o700, exist_ok=True)
    return home


def make_log(env: Dict[str, Any]) -> AuditLog:
    return AuditLog(
        home=str(audit_home(env)),
        clock=lambda: 1765281600.0,
        loginuid_reader=lambda: "1000\n",
        environ={},
        euid=lambda: 1001,
        name_lookup={1000: "stack", 1001: "ostack-agent"}.get,
    )


def log_file(env: Dict[str, Any]) -> Path:
    return audit_home(env) / ".local" / "state" / "ostack-agent" / "audit.jsonl"


def records(env: Dict[str, Any]) -> List[Dict[str, Any]]:
    path = log_file(env)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="ascii").splitlines()]


class FailingLog:
    """Fake log: raises AuditError for the chosen events (after ``ok`` writes)."""

    def __init__(self, fail_question: bool = False, fail_tool: bool = False, ok: int = 0):
        self.fail_question = fail_question
        self.fail_tool = fail_tool
        self.ok = ok
        self.questions: List[Tuple[Any, ...]] = []
        self.tools: List[Tuple[Any, ...]] = []

    def _maybe_fail(self, fail: bool) -> None:
        if fail and self.ok <= 0:
            raise AuditError(ERR_WRITE)
        self.ok -= 1

    def record_question(self, *args: Any) -> None:
        self._maybe_fail(self.fail_question)
        self.questions.append(args)

    def record_tool(self, *args: Any) -> None:
        self._maybe_fail(self.fail_tool)
        self.tools.append(args)


def ask(
    cfg: Any, question: str = QUESTION, provider: Any = None, **kw: Any
) -> Tuple[int, List[str], List[str]]:
    out: List[str] = []
    err: List[str] = []
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    code = agent_app.run_ask(
        cfg,
        question,
        out=out.append,
        err=err.append,
        provider_factory=Factory(provider if provider is not None else Scripted([])),
        **kw,
    )
    return code, out, err


def chat(
    cfg: Any, lines: Sequence[Any], provider: Any, **kw: Any
) -> Tuple[int, List[str], List[str]]:
    out: List[str] = []
    err: List[str] = []
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    code = agent_app.run_chat(
        cfg,
        read_line=Lines(lines),
        out=out.append,
        err=err.append,
        provider_factory=Factory(provider),
        columns=lambda: 80,
        spinner_factory=lambda: None,
        **kw,
    )
    return code, out, err


def answers(*texts: str) -> Scripted:
    return Scripted([[TextDelta(t)] for t in texts])


# --------------------------------------------------------------------------
# 1. ask: one session, question before the provider, tool records
# --------------------------------------------------------------------------


def test_ask_writes_question_then_tool_records(env, clock, invoked):
    cfg = _config(env)
    log = make_log(env)
    seen: List[List[Dict[str, Any]]] = []

    def first_step() -> List[Any]:
        # The question record exists before the provider is asked anything.
        seen.append(records(env))
        return [
            _call("ostack", {"argv": ["detect"]}, "c1"),
            _call("load_skill", {"name": "openstack-info"}, "c2"),
        ]

    provider = Scripted([first_step, [TextDelta("done")]])
    code, out, _err = ask(cfg, provider=provider, audit=log, clock=clock)
    assert code == 0
    assert out == ["done"]
    assert invoked == [("detect",)]
    assert [r["event"] for r in seen[0]] == ["question"]

    q, t1, t2 = records(env)
    assert q["provider"] == "openai-compat"
    assert q["model"] == "example-model"
    assert q["question"] == QUESTION
    assert re.fullmatch(r"[0-9a-f]{16}", q["session"])
    assert q["session"] == t1["session"] == t2["session"]
    assert (q["operator"], q["runtime_user"]) == ("stack", "ostack-agent")
    assert t1["argv"] == ["ostack", "detect"]
    assert t1["exit"] == 3
    assert t1["duration_ms"] == int(TOOL_SECONDS * 1000)
    assert t2["argv"] == ["load_skill", "openstack-info"]
    assert t2["exit"] == 0
    assert t2["duration_ms"] == 0

    text = log_file(env).read_text(encoding="ascii")
    assert OUTPUT_MARK not in text
    assert "output" not in text
    assert stat.S_IMODE(os.stat(log_file(env)).st_mode) == 0o600


def test_each_ask_process_gets_a_new_session(env, clock, invoked):
    cfg = _config(env)
    for _ in range(2):
        code, _out, _err = ask(cfg, provider=answers("ok"), audit=make_log(env), clock=clock)
        assert code == 0
    first, second = records(env)
    assert first["session"] != second["session"]


@pytest.mark.parametrize(
    "call, want",
    [
        (
            ToolCall("c", "ostack", {"argv": ["info", "server", "x"]}),
            ["ostack", "info", "server", "x"],
        ),
        (ToolCall("c", "ostack", {"argv": []}), ["ostack"]),
        (ToolCall("c", "ostack", {"argv": "detect"}), ["ostack"]),
        (ToolCall("c", "ostack", {"argv": ["detect"], "x": 1}), ["ostack"]),
        (ToolCall("c", "ostack", {}), ["ostack"]),
        (ToolCall("c", "load_skill", {"name": "openstack-rca"}), ["load_skill", "openstack-rca"]),
        (ToolCall("c", "load_skill", {"name": 3}), ["load_skill"]),
        (ToolCall("c", "load_skill", {"path": "x"}), ["load_skill"]),
        (
            ToolCall("c", "read_reference", {"path": "openstack-rca/references/rhosp.md"}),
            ["read_reference", "openstack-rca/references/rhosp.md"],
        ),
        (ToolCall("c", "read_reference", {"path": "a", "b": "c"}), ["read_reference"]),
        (ToolCall("c", "rm_everything", {"argv": ["-rf"]}), ["rm_everything"]),
    ],
)
def test_audit_argv_shapes(call, want):
    assert agent_app.audit_argv(call) == want


def test_ask_tool_argv_of_every_shape_is_recorded(env, clock, invoked):
    cfg = _config(env)
    provider = Scripted(
        [
            [
                _call("ostack", {"argv": "detect"}, "c1"),
                _call("read_reference", {"path": "openstack-rca/references/rhosp.md"}, "c2"),
                _call("no_such_tool", {"x": OUTPUT_MARK}, "c3"),
            ],
            [TextDelta("ok")],
        ]
    )
    code, _out, _err = ask(cfg, provider=provider, audit=make_log(env), clock=clock)
    assert code == 0
    tool_records = [r for r in records(env) if r["event"] == "tool"]
    assert [r["argv"] for r in tool_records] == [
        ["ostack"],
        ["read_reference", "openstack-rca/references/rhosp.md"],
        ["no_such_tool"],
    ]
    assert tool_records[0]["exit"] == 2  # refused arguments
    assert OUTPUT_MARK not in log_file(env).read_text(encoding="ascii")


def test_rejected_ask_question_writes_nothing(env):
    cfg = _config(env)
    for question in ("", "   ", "x" * (cli.MAX_QUESTION_LEN + 1), "bad \ud800"):
        code, _out, _err = ask(cfg, question, audit=make_log(env))
        assert code == 2
    assert not (audit_home(env) / ".local").exists()


def test_ask_setup_failure_writes_nothing(env):
    cfg = _config(env)
    err: List[str] = []
    code = agent_app.run_ask(
        cfg,
        QUESTION,
        out=lambda _t: None,
        err=err.append,
        provider_factory=Factory(raises=ValueError("fixed")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        audit=make_log(env),
    )
    assert code == 1
    assert not (audit_home(env) / ".local").exists()


def test_ask_uses_new_audit_log_by_default(env, monkeypatch, clock, invoked):
    cfg = _config(env)
    made: List[AuditLog] = []

    def factory() -> AuditLog:
        made.append(make_log(env))
        return made[-1]

    monkeypatch.setattr(agent_app, "new_audit_log", factory)
    code, _out, _err = ask(cfg, provider=answers("ok"), clock=clock)
    assert code == 0
    assert len(made) == 1
    assert [r["event"] for r in records(env)] == ["question"]


def test_default_audit_log_is_under_the_passwd_home(env, monkeypatch, clock, invoked):
    home = audit_home(env)
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(home))
    monkeypatch.setattr(agent_app, "new_audit_log", REAL_NEW_AUDIT_LOG)
    monkeypatch.setenv("HOME", str(env["tmp"] / "not-this-home"))
    cfg = _config(env)
    code, _out, _err = ask(cfg, provider=answers("ok"), clock=clock)
    assert code == 0
    (rec,) = records(env)
    assert rec["question"] == QUESTION
    assert not (env["tmp"] / "not-this-home" / ".local").exists()


# --------------------------------------------------------------------------
# 2. fail-closed
# --------------------------------------------------------------------------


def test_ask_question_record_failure_sends_nothing(env, clock, invoked):
    cfg = _config(env)
    provider = answers("never")
    log = FailingLog(fail_question=True)
    code, out, err = ask(cfg, provider=provider, audit=log, clock=clock)
    assert code == 1
    assert out == []
    assert provider.calls == []
    assert invoked == []
    assert err[-1] == agent_app.AUDIT_QUESTION_FAILED
    assert err.count(agent_app.AUDIT_QUESTION_FAILED) == 1
    joined = "\n".join(err)
    assert "audit.jsonl" not in joined and "/" not in agent_app.AUDIT_QUESTION_FAILED


def test_ask_json_question_record_failure_prints_no_json(env, clock, invoked):
    cfg = _config(env)
    code, out, _err = ask(
        cfg, provider=answers("never"), audit=FailingLog(fail_question=True), json_out=True
    )
    assert code == 1
    assert out == []


def test_ask_tool_record_failure_stops_the_turn(env, clock, invoked):
    cfg = _config(env)
    provider = Scripted(
        [
            [
                _call("ostack", {"argv": ["detect"]}, "c1"),
                _call("ostack", {"argv": ["cp-health"]}, "c2"),
            ],
            [TextDelta("never")],
        ]
    )
    log = FailingLog(fail_tool=True, ok=1)  # the question record works
    code, out, err = ask(cfg, provider=provider, audit=log, clock=clock, json_out=True)
    assert code == 1
    assert invoked == [("detect",)]  # the second tool never ran
    assert len(provider.calls) == 1  # no further step
    assert len(log.questions) == 1 and log.tools == []
    assert json.loads(out[0])["stop_reason"] == STOP_ERROR
    assert agent_app.AUDIT_TOOL_FAILED in err
    assert any(line.startswith("ostack-agent: turn stopped (error)") for line in err)


# --------------------------------------------------------------------------
# 3. redaction end to end
# --------------------------------------------------------------------------


def test_secrets_in_question_and_tool_argv_never_reach_the_file(env, clock, invoked):
    cfg = _config(env)
    question = (
        f"why does login fail with password={SECRETS[0]} and "
        f"--os-password {SECRETS[1]} token: {SECRETS[3]}"
    )
    provider = Scripted(
        [
            [
                _call("ostack", {"argv": ["os", "server", "list", "--os-password", SECRETS[2]]}),
            ],
            [TextDelta("ok")],
        ]
    )
    code, _out, _err = ask(cfg, question, provider=provider, audit=make_log(env), clock=clock)
    assert code == 0
    text = log_file(env).read_text(encoding="ascii")
    for secret in SECRETS:
        assert secret not in text
    q, t = records(env)
    assert q["event"] == "question" and "why does login fail" in q["question"]
    assert t["argv"][:5] == ["ostack", "os", "server", "list", "--os-password"]
    assert stat.S_IMODE(os.stat(log_file(env)).st_mode) == 0o600


# --------------------------------------------------------------------------
# 4. line chat
# --------------------------------------------------------------------------


def test_chat_one_session_across_clear_and_model(env, clock, invoked):
    cfg = _config(env, extra=MODELS)
    provider = Scripted(
        [
            [_call("ostack", {"argv": ["detect"]})],
            [TextDelta("a1")],
            [TextDelta("a2")],
            [TextDelta("a3")],
        ]
    )
    lines = [
        "q1",
        "",
        "   ",
        "/help",
        "/clear",
        "q2",
        "/model small-model",
        "/model",
        "/nope",
        "q3",
    ]
    code, out, _err = chat(cfg, lines, provider, audit=make_log(env), clock=clock)
    assert code == 0
    assert out == ["a1", "a2", "a3"]
    recs = records(env)
    assert [(r["event"], r.get("question"), r.get("model")) for r in recs] == [
        ("question", "q1", "example-model"),
        ("tool", None, None),
        ("question", "q2", "example-model"),
        ("question", "q3", "small-model"),
    ]
    assert len({r["session"] for r in recs}) == 1
    assert recs[1]["argv"] == ["ostack", "detect"]
    assert OUTPUT_MARK not in log_file(env).read_text(encoding="ascii")


def test_chat_rejected_and_too_long_questions_are_not_written(env, monkeypatch, clock):
    cfg = _config(env)
    monkeypatch.setattr(agent_app, "MAX_CHAT_MESSAGES", 3)
    lines = ["x" * (cli.MAX_QUESTION_LEN + 1), "bad \ud800", "first", "second", "/exit"]
    code, out, err = chat(cfg, lines, answers("a1"), audit=make_log(env), clock=clock)
    assert code == 0
    assert out == ["a1"]
    assert agent_app.CONVERSATION_TOO_LONG in err
    assert [r["question"] for r in records(env)] == ["first"]


def test_chat_question_record_failure_skips_the_turn_and_goes_on(env, clock):
    cfg = _config(env)
    provider = answers("a2")

    class OnceFailing(FailingLog):
        def record_question(self, *args: Any) -> None:
            if not self.questions and not getattr(self, "failed", False):
                self.failed = True
                raise AuditError(ERR_WRITE)
            self.questions.append(args)

    log = OnceFailing()
    code, out, err = chat(cfg, ["q1", "q2"], provider, audit=log, clock=clock)
    assert code == 0
    assert out == ["a2"]
    assert err.count(agent_app.AUDIT_QUESTION_FAILED) == 1
    # Only q2 was sent, and as the first question of the conversation.
    assert len(provider.calls) == 1
    assert [m.content for m in provider.calls[0]][-1] == "q2"
    assert [args[2:] for args in log.questions] == [("example-model", "q2", None)]


def test_chat_tool_record_failure_stops_the_turn_and_goes_on(env, clock, invoked):
    cfg = _config(env)
    provider = Scripted(
        [
            [
                _call("ostack", {"argv": ["detect"]}, "c1"),
                _call("ostack", {"argv": ["cp-health"]}, "c2"),
            ],
            [TextDelta("a2")],
        ]
    )

    class ToolFailsOnce(FailingLog):
        def record_tool(self, *args: Any) -> None:
            if not getattr(self, "failed", False):
                self.failed = True
                raise AuditError(ERR_WRITE)
            self.tools.append(args)

    log = ToolFailsOnce()
    code, out, err = chat(cfg, ["q1", "q2"], provider, audit=log, clock=clock)
    assert code == 0
    assert invoked == [("detect",)]
    assert out == ["a2"]
    assert agent_app.AUDIT_TOOL_FAILED in err
    assert any(line.startswith("ostack-agent: turn stopped (error)") for line in err)
    assert len(log.questions) == 2


def test_chat_uses_one_new_audit_log_by_default(env, monkeypatch, clock):
    cfg = _config(env)
    made: List[AuditLog] = []

    def factory() -> AuditLog:
        made.append(make_log(env))
        return made[-1]

    monkeypatch.setattr(agent_app, "new_audit_log", factory)
    code, _out, _err = chat(cfg, ["q1", "/clear", "q2"], answers("a1", "a2"), clock=clock)
    assert code == 0
    assert len(made) == 1
    recs = records(env)
    assert [r["question"] for r in recs] == ["q1", "q2"]
    assert recs[0]["session"] == recs[1]["session"]


# --------------------------------------------------------------------------
# 5. commands that never write the audit log
# --------------------------------------------------------------------------


@pytest.fixture
def no_audit(env, monkeypatch) -> Path:
    """The real default log under a temporary passwd home; any write fails hard."""
    home = audit_home(env)
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(home))
    monkeypatch.setattr(agent_app, "new_audit_log", REAL_NEW_AUDIT_LOG)

    def fail(*_a: Any, **_k: Any) -> Optional[Any]:
        pytest.fail("a command without a question used the audit log", pytrace=False)

    monkeypatch.setattr(AuditLog, "__init__", fail)
    monkeypatch.setattr(AuditLog, "_append", fail)
    return home


def _no_state(home: Path) -> None:
    assert not (home / ".local").exists()


def test_eval_writes_no_audit_log(env, no_audit, monkeypatch):
    def boom(*_a: Any, **_k: Any) -> Any:
        pytest.fail("eval ran a tool", pytrace=False)

    monkeypatch.setattr(tools, "_invoke", boom)
    _config(env)
    out: List[str] = []
    err: List[str] = []
    code = agent_app.run_eval_command(
        [NAME],
        scenario_dir=str(EVAL_DIR),
        out=out.append,
        err=err.append,
        provider_factory=Factory(eval_provider()),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 0, err
    _no_state(no_audit)


def test_login_logout_status_doctor_write_no_audit_log(env, no_audit, monkeypatch):
    _config(env)
    token = "planted-fake-token-0123456789_ABC"  # noqa: S105 - fake value
    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: False)
    result = runner.invoke(agent_cli.app, ["login"], input=token + "\n")
    assert result.exit_code == 0, result.output
    result = runner.invoke(agent_cli.app, ["status"])
    assert result.exit_code == 0, result.output
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 0, result.output
    # The checks themselves are covered by tests/test_doctor.py; here only
    # the command around them runs.
    monkeypatch.setattr(doctor, "run_checks", lambda: [])
    result = runner.invoke(agent_cli.app, ["doctor"])
    assert result.exit_code == 0, result.output
    _no_state(no_audit)


# --------------------------------------------------------------------------
# credential role class (M5.5 R4-e7b)
# --------------------------------------------------------------------------

CRED_LEAKMARK = "LEAKMARK-wiring-cred-6113"


class CountingProbe:
    def __init__(self, role: Any) -> None:
        self.role = role
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        if isinstance(self.role, BaseException):
            raise self.role
        return self.role


@pytest.mark.parametrize(
    "role, want, line",
    [
        ("admin", "admin", agent_app.CREDENTIAL_ADMIN),
        ("member", "member", "credential: member"),
        ("reader", "reader", "credential: reader"),
        ("unknown", "unknown", "credential: unknown"),
        (None, None, agent_app.CREDENTIAL_UNREADABLE),
        (f"admin {CRED_LEAKMARK}", None, agent_app.CREDENTIAL_UNREADABLE),
        (RuntimeError(CRED_LEAKMARK), None, agent_app.CREDENTIAL_UNREADABLE),
    ],
)
def test_chat_records_the_probed_credential_class(env, monkeypatch, clock, role, want, line):
    probe = CountingProbe(role)
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    cfg = _config(env, extra=MODELS)
    lines = ["q1", "/clear", "q2", "/model small-model", "q3"]
    code, out, err = chat(cfg, lines, answers("a1", "a2", "a3"), audit=make_log(env), clock=clock)
    assert code == 0 and out == ["a1", "a2", "a3"]
    assert probe.calls == 1  # one probe per chat
    assert err.count(line) == 1  # the banner line of the same probe
    rows = records(env)
    assert [r["question"] for r in rows] == ["q1", "q2", "q3"]
    assert [r["credential"] for r in rows] == [want] * 3
    assert len({r["session"] for r in rows}) == 1
    assert CRED_LEAKMARK not in log_file(env).read_text(encoding="ascii")


def test_chat_credential_is_set_before_the_first_question(env, monkeypatch, clock):
    seen: List[Any] = []
    real = agent_app.AuditSession.question

    def spy(self: Any, model: Any, question: Any) -> None:
        seen.append(self.credential)
        real(self, model, question)

    monkeypatch.setattr(agent_app, "credential_probe", lambda: "reader")
    monkeypatch.setattr(agent_app.AuditSession, "question", spy)
    code, _out, _err = chat(_config(env), ["q1"], answers("a1"), audit=make_log(env), clock=clock)
    assert code == 0 and seen == ["reader"]


def test_chat_credential_role_returns_only_a_class(monkeypatch):
    for role in ("admin", "member", "reader", "unknown"):
        monkeypatch.setattr(agent_app, "credential_probe", lambda r=role: r)
        assert agent_app.chat_credential_role() == role
    for bad in ("Admin", "", 1, b"admin", ["admin"], None, CRED_LEAKMARK):
        monkeypatch.setattr(agent_app, "credential_probe", lambda b=bad: b)
        assert agent_app.chat_credential_role() is None
    monkeypatch.setattr(agent_app, "credential_probe", CountingProbe(OSError("x")))
    assert agent_app.chat_credential_role() is None
    monkeypatch.setattr(agent_app, "credential_probe", CountingProbe(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        agent_app.chat_credential_role()


def test_ask_records_credential_null_and_never_probes(env, monkeypatch, clock):
    probe = CountingProbe("admin")
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    code, out, _err = ask(_config(env), provider=answers("fine"), audit=make_log(env), clock=clock)
    assert code == 0 and out == ["fine"]
    assert probe.calls == 0
    (row,) = records(env)
    assert row["event"] == "question" and row["credential"] is None
