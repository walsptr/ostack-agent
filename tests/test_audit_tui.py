"""Tests for the audit log wiring of the full-screen openai-compat chat (M5.4 item 1c).

``run_tui`` is driven with an injected ``app_runner`` that submits lines to
the real :class:`ChatController`; the controller tests build it directly.
Every log is an :class:`AuditLog` under a temporary home (``tmp_path``),
never the real home. The in-process ``ostack`` tool runs with its click
invocation (``tools._invoke``) replaced by a fake that returns a unique
output marker, which must never reach the audit file. All secrets below are
fake values.
"""

import json
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest

from ostack_agent import agent_app, cli
from ostack_agent.agent import loop, tools
from ostack_agent.agent.loop import STOP_CANCELLED, STOP_ERROR, TurnResult
from ostack_agent.agent.provider import Message, Provider, TextDelta, ToolSpec, Usage
from ostack_agent.agent.tools import ToolResult
from ostack_agent.audit import ERR_WRITE, AuditError, AuditLog, AuditSession
from ostack_agent.config import Config
from ostack_agent.tui import run as tui_run
from ostack_agent.tui.controller import (
    RESULT_BUSY,
    RESULT_HANDLED,
    RESULT_IGNORED,
    RESULT_STARTED,
    THREAD_NAME,
    ChatController,
)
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

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
WAIT = 5.0
OUTPUT_MARK = "TUI-TOOL-OUTPUT-MARK-5813-never-in-audit"
MODELS = "  models:\n    - example-model\n    - small-model\n"
SECRETS = ("Hunter2-fake-tui", "OsPassFakeTui77", "ArgvPassFakeTui31", "TokFake-tuitui")
TOOL_SECONDS = 1.5


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    return make_env(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    for thread in threading.enumerate():
        if thread.name == THREAD_NAME:
            thread.join(WAIT)
    alive = [t for t in threading.enumerate() if t.name == THREAD_NAME and t.is_alive()]
    assert alive == []


class Clock:
    """Manual monotonic clock; the fake tool advances it by TOOL_SECONDS."""

    def __init__(self) -> None:
        self.now = 500.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def invoked(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> List[Tuple[str, ...]]:
    """The ``ostack`` argv of every run tool; each returns exit 4 and the marker."""
    calls: List[Tuple[str, ...]] = []

    def fake_invoke(argv: Sequence[str]) -> Tuple[int, str, str]:
        calls.append(tuple(argv))
        clock.now += TOOL_SECONDS
        return 4, OUTPUT_MARK + "\n", ""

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


class FakeLog:
    """Fake log: records the calls; ``fail_question``/``fail_tool`` say which fail."""

    def __init__(
        self,
        fail_question: Callable[[int], bool] = lambda _n: False,
        fail_tool: Callable[[int], bool] = lambda _n: False,
    ) -> None:
        self.fail_question = fail_question
        self.fail_tool = fail_tool
        self.questions: List[Tuple[Any, ...]] = []
        self.tools: List[Tuple[Any, ...]] = []
        self.question_calls = 0
        self.tool_calls = 0
        self.hook: Optional[Callable[[], None]] = None

    def record_question(self, *args: Any) -> None:
        self.question_calls += 1
        if self.hook is not None:
            self.hook()
        if self.fail_question(self.question_calls):
            raise AuditError(ERR_WRITE)
        self.questions.append(args)

    def record_tool(self, *args: Any) -> None:
        self.tool_calls += 1
        if self.fail_tool(self.tool_calls):
            raise AuditError(ERR_WRITE)
        self.tools.append(args)


def controller(
    env: Dict[str, Any],
    provider: Provider,
    log: Any,
    clock: Clock,
    extra: str = "",
    **kw: Any,
) -> ChatController:
    cfg = _config(env, extra=extra)
    assert cfg.agent is not None
    secrets = agent_app.agent_secrets(cfg.agent, {ENV_NAME: FAKE_KEY})
    return ChatController(
        provider,
        None,
        cfg.agent,
        cfg,
        secrets,
        clock=clock,
        audit=AuditSession(log, agent_app.PROVIDER_NAME),
        **kw,
    )


def texts(c: ChatController) -> List[str]:
    return [text for _style, text in c.lines()]


def ask(c: ChatController, text: str) -> None:
    assert c.submit(text) == RESULT_STARTED
    assert c.wait(WAIT)
    assert not c.busy


class Driver:
    """Fake ``app_runner``: submits ``lines`` (waiting after each started turn)."""

    def __init__(self, lines: Sequence[str]) -> None:
        self.lines = list(lines)
        self.results: List[str] = []
        self.controller: Optional[ChatController] = None

    def __call__(self, c: ChatController, _status: Any, **_kw: Any) -> int:
        self.controller = c
        for line in self.lines:
            self.results.append(c.submit(line))
            assert c.wait(WAIT)
        return 0


def tui(cfg: Config, provider: Provider, lines: Sequence[str], **kw: Any) -> Tuple[int, Driver]:
    driver = Driver(lines)
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    kw.setdefault("err", lambda _t: None)
    code = tui_run.run_tui(cfg, provider_factory=Factory(provider), app_runner=driver, **kw)
    return code, driver


def answers(*words: str) -> Scripted:
    return Scripted([[TextDelta(w)] for w in words])


# --------------------------------------------------------------------------
# 1. run_tui: one session per chat, made after setup
# --------------------------------------------------------------------------


def test_tui_one_session_across_clear_and_model(env, clock, invoked):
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
    code, driver = tui(cfg, provider, lines, audit=make_log(env), clock=clock)
    assert code == 0
    assert driver.results[0] == RESULT_STARTED
    assert driver.results[1:3] == [RESULT_IGNORED, RESULT_IGNORED]
    recs = records(env)
    assert [(r["event"], r.get("question"), r.get("model")) for r in recs] == [
        ("question", "q1", "example-model"),
        ("tool", None, None),
        ("question", "q2", "example-model"),
        ("question", "q3", "small-model"),
    ]
    assert len({r["session"] for r in recs}) == 1
    assert re.fullmatch(r"[0-9a-f]{16}", recs[0]["session"])
    assert recs[0]["provider"] == "openai-compat"
    assert (recs[0]["operator"], recs[0]["runtime_user"]) == ("stack", "ostack-agent")
    assert recs[1]["argv"] == ["ostack", "detect"]
    assert recs[1]["exit"] == 4
    assert recs[1]["duration_ms"] == int(TOOL_SECONDS * 1000)
    text = log_file(env).read_text(encoding="ascii")
    assert OUTPUT_MARK not in text and "output" not in text
    assert stat.S_IMODE(os.stat(log_file(env)).st_mode) == 0o600


def test_tui_refused_questions_are_not_written(env, monkeypatch, clock):
    cfg = _config(env)
    monkeypatch.setattr(agent_app, "MAX_CHAT_MESSAGES", 3)
    lines = ["x" * (cli.MAX_QUESTION_LEN + 1), "bad \ud800", "first", "second", "/exit"]
    code, driver = tui(cfg, answers("a1"), lines, audit=make_log(env), clock=clock)
    assert code == 0
    assert driver.results[:2] == [RESULT_HANDLED, RESULT_HANDLED]
    assert driver.controller is not None
    assert agent_app.CONVERSATION_TOO_LONG in texts(driver.controller)
    assert [r["question"] for r in records(env)] == ["first"]


def test_tui_setup_failure_makes_no_log(env, monkeypatch):
    cfg = _config(env)

    def never() -> AuditLog:
        pytest.fail("the audit log was made before the setup succeeded", pytrace=False)

    monkeypatch.setattr(agent_app, "new_audit_log", never)
    driver = Driver(["q1"])
    code = tui_run.run_tui(
        cfg,
        provider_factory=Factory(raises=ValueError("fixed")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        err=lambda _t: None,
        app_runner=driver,
    )
    assert code == 1
    assert driver.controller is None
    assert not (audit_home(env) / ".local").exists()


def test_tui_injected_log_untouched_on_setup_failure(env):
    cfg = _config(env)
    code = tui_run.run_tui(
        cfg,
        provider_factory=Factory(raises=ValueError("fixed")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        err=lambda _t: None,
        app_runner=Driver(["q1"]),
        audit=make_log(env),
    )
    assert code == 1
    assert not (audit_home(env) / ".local").exists()


def test_tui_uses_one_new_audit_log_by_default(env, monkeypatch, clock):
    cfg = _config(env)
    made: List[AuditLog] = []

    def factory() -> AuditLog:
        made.append(make_log(env))
        return made[-1]

    monkeypatch.setattr(agent_app, "new_audit_log", factory)
    code, _driver = tui(cfg, answers("a1", "a2"), ["q1", "/clear", "q2"], clock=clock)
    assert code == 0
    assert len(made) == 1
    recs = records(env)
    assert [r["question"] for r in recs] == ["q1", "q2"]
    assert recs[0]["session"] == recs[1]["session"]


def test_each_tui_chat_gets_a_new_session(env, clock):
    cfg = _config(env)
    log = make_log(env)
    for word in ("a1", "a2"):
        code, _driver = tui(cfg, answers(word), ["q"], audit=log, clock=clock)
        assert code == 0
    first, second = records(env)
    assert first["session"] != second["session"]


# --------------------------------------------------------------------------
# 2. controller: question before the provider, fail-closed
# --------------------------------------------------------------------------


def test_question_is_recorded_before_the_provider_is_called(env, clock):
    seen: List[List[Dict[str, Any]]] = []

    def step() -> List[Any]:
        seen.append(records(env))
        return [TextDelta("done")]

    c = controller(env, Scripted([step]), make_log(env), clock)
    ask(c, "q1")
    assert [(r["event"], r["question"]) for r in seen[0]] == [("question", "q1")]
    assert "done" in texts(c)


def test_question_written_outside_the_lock_while_busy(env, clock):
    log = FakeLog()
    c = controller(env, answers("ok"), log, clock)
    observed: List[Tuple[bool, bool, str]] = []

    def hook() -> None:
        # threading.Lock is not reentrant: held by this thread, it times out.
        got = c._lock.acquire(timeout=WAIT)
        if got:
            c._lock.release()
        observed.append((not got, c.busy, threading.current_thread().name))

    log.hook = hook
    ask(c, "q1")
    assert observed == [(False, True, THREAD_NAME)]


def test_question_record_failure_sends_nothing_and_goes_on(env, clock, invoked):
    log = FakeLog(fail_question=lambda n: n == 2)
    provider = answers("a1", "a3")
    c = controller(env, provider, log, clock)
    ask(c, "q1")
    history = c._history
    last = c.last_turn
    assert last is not None

    ask(c, "q2")
    assert len(provider.calls) == 1  # q2 never reached the provider
    assert c._history == history
    assert c.last_turn is last
    shown = texts(c)
    assert shown.count(agent_app.AUDIT_QUESTION_FAILED) == 1
    assert all("audit.jsonl" not in line for line in shown)
    assert "/" not in agent_app.AUDIT_QUESTION_FAILED

    ask(c, "q3")
    assert len(provider.calls) == 2
    assert [m.content for m in provider.calls[1]][-1] == "q3"
    assert "q2" not in [m.content for m in provider.calls[1]]
    assert [args[2:] for args in log.questions] == [
        ("example-model", "q1", None),
        ("example-model", "q3", None),
    ]


def test_tool_record_failure_stops_the_turn(env, clock, invoked):
    provider = Scripted(
        [
            [
                _call("ostack", {"argv": ["detect"]}, "c1"),
                _call("ostack", {"argv": ["cp-health"]}, "c2"),
            ],
            [TextDelta("a2")],
        ]
    )
    log = FakeLog(fail_tool=lambda n: n == 1)
    results: List[Any] = []

    def run_turn(*args: Any, **kw: Any) -> TurnResult:
        results.append(loop.run_turn(*args, **kw))
        return results[-1]

    c = controller(env, provider, log, clock, run_turn=run_turn)
    ask(c, "q1")
    assert invoked == [("detect",)]  # the second tool never ran
    assert len(provider.calls) == 1  # no further step
    assert results[0].stop_reason == STOP_ERROR
    assert log.tools == [] and len(log.questions) == 1
    shown = texts(c)
    assert agent_app.AUDIT_TOOL_FAILED in shown

    ask(c, "q2")
    assert "a2" in texts(c)
    assert len(log.questions) == 2


def test_cancelled_tool_call_without_output_is_not_recorded(env, clock):
    log = FakeLog()

    def run_turn(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        kw["on_event"](_call("ostack", {"argv": ["detect"]}, "c1"))
        return TurnResult(
            messages=tuple(messages), text="", stop_reason=STOP_CANCELLED, steps=1, usage=Usage()
        )

    c = controller(env, Scripted([]), log, clock, run_turn=run_turn)
    ask(c, "q1")
    assert len(log.questions) == 1
    assert log.tools == []


def test_busy_question_is_not_written(env, clock):
    class Blocking(Provider):
        def __init__(self) -> None:
            self.started = threading.Event()
            self.release = threading.Event()

        def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
            self.started.set()
            self.release.wait(WAIT)
            yield TextDelta("done")

    provider = Blocking()
    log = FakeLog()
    c = controller(env, provider, log, clock)
    assert c.submit("q1") == RESULT_STARTED
    assert provider.started.wait(WAIT)
    assert c.submit("q2") == RESULT_BUSY
    assert c.submit("/clear") == RESULT_BUSY
    provider.release.set()
    assert c.wait(WAIT)
    assert [args[3] for args in log.questions] == ["q1"]


def test_controller_without_audit_runs_as_before(env, clock, invoked):
    cfg = _config(env)
    assert cfg.agent is not None
    provider = Scripted([[_call("ostack", {"argv": ["detect"]})], [TextDelta("a1")]])
    c = ChatController(provider, None, cfg.agent, cfg, (), clock=clock)
    ask(c, "q1")
    assert invoked == [("detect",)]
    assert "a1" in texts(c)
    assert not (audit_home(env) / ".local").exists()


@pytest.mark.parametrize("bad", [object(), "session", make_log])
def test_audit_must_be_a_session(env, bad: Any):
    cfg = _config(env)
    assert cfg.agent is not None
    with pytest.raises(TypeError):
        ChatController(Scripted([]), None, cfg.agent, cfg, (), audit=bad)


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
            [_call("ostack", {"argv": ["os", "server", "list", "--os-password", SECRETS[2]]})],
            [TextDelta("ok")],
        ]
    )
    code, _driver = tui(cfg, provider, [question], audit=make_log(env), clock=clock)
    assert code == 0
    text = log_file(env).read_text(encoding="ascii")
    for secret in SECRETS:
        assert secret not in text
    assert OUTPUT_MARK not in text
    q, t = records(env)
    assert q["event"] == "question" and "why does login fail" in q["question"]
    assert t["argv"][:5] == ["ostack", "os", "server", "list", "--os-password"]
    assert stat.S_IMODE(os.stat(log_file(env)).st_mode) == 0o600


def test_tool_runner_output_never_reaches_the_file(env, clock):
    marker = "RUNNER-OUTPUT-MARK-0042 password=FakeRunnerPw9"

    def tool_runner(_argv: Any) -> ToolResult:
        return ToolResult(exit_code=0, output=marker)

    def run_turn(*args: Any, **kw: Any) -> TurnResult:
        return loop.run_turn(*args, tool_runner=tool_runner, **kw)

    provider = Scripted([[_call("ostack", {"argv": ["detect"]})], [TextDelta("ok")]])
    c = controller(env, provider, make_log(env), clock, run_turn=run_turn)
    ask(c, "q1")
    text = log_file(env).read_text(encoding="ascii")
    assert "RUNNER-OUTPUT-MARK" not in text and "FakeRunnerPw9" not in text
    assert [r["event"] for r in records(env)] == ["question", "tool"]


# --------------------------------------------------------------------------
# 4. import boundary
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["controller.py", "run.py"])
def test_tui_modules_do_not_import_the_audit_module(name: str):
    source = (PKG / "tui" / name).read_text(encoding="utf-8")
    assert not re.search(r"ostack_agent\.audit\b|import audit\b|\baudit\.", source)
