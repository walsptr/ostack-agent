"""Tests for the audit log wiring of the full-screen claude-code chat (M5.4 item 1e).

The controller tests build :class:`ClaudeChatController` directly with a fake
session whose turns are scripted :class:`FakeStream` objects (floats advance
the injected clock, ``close()`` is recorded); ``run_tui_claude_code`` is
driven with a fake ``setup_claude_session`` and an injected ``app_runner``,
or with the real launcher preflight for the setup failure. No ``claude``
process, no network, no terminal. Every log is an :class:`AuditLog` under a
temporary home (``tmp_path``), never the real home. Tool outputs carry a
unique marker that must never reach the audit file. All secrets below are
fake values.
"""

import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest

from ostack_agent import agent_app, cli
from ostack_agent.agent.provider import TextDelta
from ostack_agent.audit import ERR_WRITE, AuditError, AuditSession
from ostack_agent.config import AgentConfig, Config, load_config
from ostack_agent.providers.claude_code import (
    ResultInfo,
    SessionInfo,
    ToolResultView,
    ToolUseView,
)
from ostack_agent.tui import run as tui_run
from ostack_agent.tui.claude_controller import (
    RESULT_BUSY,
    RESULT_HANDLED,
    RESULT_IGNORED,
    RESULT_STARTED,
    THREAD_NAME,
    ClaudeChatController,
)
from tests.test_agent_app_claude_chat import PlanPopen, _preflight, _write_config
from tests.test_agent_app_claude_chat import env as env  # noqa: F401  # pytest fixture
from tests.test_audit_claude import (
    FIXTURE_MODEL,
    OS_PASSWORD,
    OUTPUT_MARK,
    QUESTION_PASSWORD,
    SERVER_ID,
    Clock,
    FakeStream,
    _tools_script,
)
from tests.test_audit_wiring import audit_home, log_file, make_log, records

WAIT = 5.0
CONFIGURED_MODEL = "configured-model"


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    for thread in threading.enumerate():
        if thread.name == THREAD_NAME:
            thread.join(WAIT)
    alive = [t for t in threading.enumerate() if t.name == THREAD_NAME and t.is_alive()]
    assert alive == []


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


class FakeSession:
    """Duck-typed session: each ``turn`` returns the next scripted stream."""

    def __init__(self, *streams: FakeStream) -> None:
        self.streams = list(streams)
        self.turns: List[str] = []
        self.resets = 0
        self.closes = 0

    def turn(self, question: str, *, cancel: Optional[threading.Event] = None) -> FakeStream:
        self.turns.append(question)
        return self.streams.pop(0)

    def reset(self) -> None:
        self.resets += 1

    def close(self) -> None:
        self.closes += 1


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


def _tmp_env(tmp_path: Path) -> Dict[str, Any]:
    return {"tmp": tmp_path}


def _make(session: Any, log: Any, clock: Clock, **kw: Any) -> ClaudeChatController:
    agent_cfg = AgentConfig(provider="claude-code", model=CONFIGURED_MODEL)
    cfg = Config(platform="rhosp", agent=agent_cfg)
    audit = None if log is None else AuditSession(log, agent_app.CLAUDE_CODE_PROVIDER)
    return ClaudeChatController(session, cfg, agent_cfg, (), (), clock=clock, audit=audit, **kw)


def _texts(c: ClaudeChatController) -> List[str]:
    return [text for _style, text in c.lines()]


def _ask(c: ClaudeChatController, text: str) -> None:
    assert c.submit(text) == RESULT_STARTED
    assert c.wait(WAIT)
    assert not c.busy


def _answer(text: str = "Done.") -> List[Any]:
    return [TextDelta(text=text), ResultInfo(is_error=False, subtype="success", num_turns=1)]


def _questions(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [row for row in rows if row["event"] == "question"]


# --------------------------------------------------------------------------
# controller: records
# --------------------------------------------------------------------------


def test_question_then_tool_records_without_output(tmp_path):
    env_ = _tmp_env(tmp_path)
    clock = Clock()
    session = FakeSession(FakeStream(_tools_script(), clock))
    c = _make(session, make_log(env_), clock)
    _ask(c, f"why? password={QUESTION_PASSWORD}")
    rows = records(env_)
    assert [row["event"] for row in rows] == ["question", "tool", "tool"]
    assert rows[0]["provider"] == "claude-code"
    # No SessionInfo before the first turn: the configured model.
    assert rows[0]["model"] == CONFIGURED_MODEL
    first, second = rows[1], rows[2]
    assert first["argv"][:4] == ["ostack", "info", "server", SERVER_ID]
    assert first["exit"] == 0 and first["duration_ms"] == 2000
    assert second["argv"] == ["Read", '{"file_path":"./notes.txt"}']
    assert second["exit"] == 1 and second["duration_ms"] == 3000
    assert len({row["session"] for row in rows}) == 1
    text = log_file(env_).read_text(encoding="ascii")
    for leak in (OUTPUT_MARK, OS_PASSWORD, QUESTION_PASSWORD):
        assert leak not in text
    # t3 got no result: never written.
    assert "cp-health" not in text


def test_question_model_is_the_first_session_info_once_known(tmp_path):
    env_ = _tmp_env(tmp_path)
    clock = Clock()
    first = [SessionInfo(session_id="s", model=FIXTURE_MODEL)] + _answer()
    session = FakeSession(FakeStream(first, clock), FakeStream(_answer(), clock))
    c = _make(session, make_log(env_), clock)
    _ask(c, "first")
    _ask(c, "second")
    models = [row["model"] for row in _questions(records(env_))]
    assert models == [CONFIGURED_MODEL, FIXTURE_MODEL]


def test_one_session_id_across_clear_and_nothing_written_for_commands(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    env_ = _tmp_env(tmp_path)
    clock = Clock()
    session = FakeSession(FakeStream(_answer(), clock), FakeStream(_answer(), clock))
    c = _make(session, make_log(env_), clock)
    _ask(c, "first")
    assert c.submit("/clear") == RESULT_HANDLED
    assert session.resets == 1
    count = len(records(env_))
    for line in ("/help", "/model", "/model other", "/export out.md", "/nope", ""):
        assert c.submit(line) in (RESULT_HANDLED, RESULT_IGNORED)
    assert c.submit("x" * (cli.MAX_QUESTION_LEN + 1)) == RESULT_HANDLED
    assert len(records(env_)) == count
    _ask(c, "second")
    rows = _questions(records(env_))
    assert [row["question"] for row in rows] == ["first", "second"]
    assert rows[0]["session"] == rows[1]["session"]


def test_busy_question_is_not_written(tmp_path):
    clock = Clock()
    release = threading.Event()
    script = [lambda: release.wait(WAIT)]

    class Blocking(FakeStream):
        def __next__(self) -> Any:
            if script:
                script.pop(0)()
            return super().__next__()

    log = FakeLog()
    session = FakeSession(Blocking(_answer(), clock))
    c = _make(session, log, clock)
    assert c.submit("first") == RESULT_STARTED
    try:
        assert c.submit("second") == RESULT_BUSY
    finally:
        release.set()
    assert c.wait(WAIT)
    assert [args[3] for args in log.questions] == ["first"]
    assert session.turns == ["first"]


def test_question_written_in_turn_thread_outside_lock_before_turn(tmp_path):
    clock = Clock()
    session = FakeSession(FakeStream(_answer(), clock))
    log = FakeLog()
    seen: List[Any] = []
    c = _make(session, log, clock)

    def hook() -> None:
        free = c._lock.acquire(blocking=False)
        if free:
            c._lock.release()
        seen.append((threading.current_thread().name, free, list(session.turns)))

    log.hook = hook
    _ask(c, "why")
    assert seen == [(THREAD_NAME, True, [])]
    assert session.turns == ["why"]


# --------------------------------------------------------------------------
# controller: fail-closed
# --------------------------------------------------------------------------


def test_question_failure_starts_no_turn_and_chat_goes_on(tmp_path):
    clock = Clock()
    log = FakeLog(fail_question=lambda n: n == 2)
    session = FakeSession(FakeStream(_answer("One."), clock), FakeStream(_answer("Three."), clock))
    c = _make(session, log, clock)
    _ask(c, "first")
    last = c.last_turn
    history = c._history.messages()
    assert last is not None

    _ask(c, "second")
    assert session.turns == ["first"]
    assert agent_app.AUDIT_QUESTION_FAILED in _texts(c)
    assert c.last_turn is last
    assert c._history.messages() == history

    _ask(c, "third")
    assert session.turns == ["first", "third"]
    assert [args[3] for args in log.questions] == ["first", "third"]


def test_tool_failure_closes_stream_and_stops_turn(tmp_path):
    clock = Clock()
    script = [
        ToolUseView(id="t1", name="Bash", summary="ostack detect"),
        1.0,
        ToolResultView(tool_use_id="t1", is_error=False, output=OUTPUT_MARK),
        ToolUseView(id="t2", name="Bash", summary="ostack cp-health"),
        ToolResultView(tool_use_id="t2", is_error=False, output=OUTPUT_MARK),
        TextDelta(text="Never shown."),
        ResultInfo(is_error=False, subtype="success", num_turns=2),
    ]
    stream = FakeStream(script, clock)
    log = FakeLog(fail_tool=lambda _n: True)
    session = FakeSession(stream, FakeStream(_answer("Next."), clock))
    c = _make(session, log, clock)
    _ask(c, "why")
    assert stream.closed
    # Nothing after the failed tool result was read.
    assert isinstance(stream.yielded[-1], ToolResultView)
    assert stream.yielded[-1].tool_use_id == "t1"
    assert log.tool_calls == 1 and log.tools == []
    lines = _texts(c)
    assert agent_app.AUDIT_TOOL_FAILED in lines
    stop = f"{agent_app.PROG}: turn stopped (error): {agent_app.AUDIT_STOP_MESSAGE}"
    assert lines.index(stop) < lines.index(agent_app.AUDIT_TOOL_FAILED)
    assert not any("Never shown." in line for line in lines)
    assert not any("cp-health" in line for line in lines)
    assert c.last_turn is not None
    # The chat accepts the next question.
    _ask(c, "again")
    assert session.turns == ["why", "again"]


def test_type_error_for_non_session_audit(tmp_path):
    agent_cfg = AgentConfig(provider="claude-code", model=CONFIGURED_MODEL)
    cfg = Config(platform="rhosp", agent=agent_cfg)
    for bad in (object(), make_log(_tmp_env(tmp_path)), "audit"):
        with pytest.raises(TypeError):
            ClaudeChatController(FakeSession(), cfg, agent_cfg, (), (), audit=bad)


def test_view_identical_with_and_without_audit(tmp_path):
    views = []
    for log in (None, make_log(_tmp_env(tmp_path))):
        clock = Clock()
        c = _make(FakeSession(FakeStream(_tools_script(), clock)), log, clock)
        _ask(c, "why")
        views.append((c.lines(), c.last_turn, c._history.messages()))
    assert views[0] == views[1]


def test_tui_modules_do_not_import_audit_directly():
    root = Path(__file__).resolve().parent.parent / "src" / "ostack_agent" / "tui"
    for path in root.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "ostack_agent.audit" not in text, path
        assert "from ostack_agent import audit" not in text, path


# --------------------------------------------------------------------------
# run_tui_claude_code
# --------------------------------------------------------------------------


def _cfg() -> Config:
    return Config(platform="rhosp", agent=AgentConfig(provider="claude-code", model="m"))


def test_run_tui_one_session_made_after_setup_before_controller(tmp_path, monkeypatch):
    env_ = _tmp_env(tmp_path)
    clock = Clock()
    events: List[str] = []
    session = FakeSession(FakeStream(_answer(), clock), FakeStream(_answer(), clock))

    def setup(*args: Any) -> Any:
        events.append("setup")
        return session, ()

    def new_log() -> Any:
        events.append("log")
        return make_log(env_)

    class Recorded(ClaudeChatController):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            events.append("controller")
            assert isinstance(kwargs["audit"], AuditSession)
            super().__init__(*args, **kwargs)

    def app(controller: Any, status: Any, **_kw: Any) -> int:
        _ask(controller, "first")
        assert controller.submit("/clear") == RESULT_HANDLED
        _ask(controller, "second")
        return 0

    monkeypatch.setattr(agent_app, "setup_claude_session", setup)
    monkeypatch.setattr(agent_app, "new_audit_log", new_log)
    monkeypatch.setattr(tui_run, "ClaudeChatController", Recorded)
    code = tui_run.run_tui_claude_code(_cfg(), err=lambda _t: None, app_runner=app, clock=clock)
    assert code == 0
    assert events == ["setup", "log", "controller"]
    rows = _questions(records(env_))
    assert [row["question"] for row in rows] == ["first", "second"]
    assert len({row["session"] for row in rows}) == 1
    assert rows[0]["provider"] == "claude-code"
    assert session.closes == 1


def test_run_tui_audit_argument_wins_over_default(tmp_path, monkeypatch):
    env_ = _tmp_env(tmp_path)
    clock = Clock()
    session = FakeSession(FakeStream(_answer(), clock))
    monkeypatch.setattr(agent_app, "setup_claude_session", lambda *a: (session, ()))
    monkeypatch.setattr(agent_app, "new_audit_log", _never_log)

    def app(controller: Any, status: Any, **_kw: Any) -> int:
        _ask(controller, "q")
        return 0

    code = tui_run.run_tui_claude_code(
        _cfg(), err=lambda _t: None, app_runner=app, audit=make_log(env_), clock=clock
    )
    assert code == 0
    assert [row["event"] for row in records(env_)] == ["question"]


def _never_log() -> Any:
    raise AssertionError("new_audit_log must not be called")


def test_run_tui_setup_none_makes_no_log(monkeypatch):
    monkeypatch.setattr(agent_app, "setup_claude_session", lambda *a: None)
    monkeypatch.setattr(agent_app, "new_audit_log", _never_log)

    def app(controller: Any, status: Any, **_kw: Any) -> int:
        raise AssertionError("no app")

    assert tui_run.run_tui_claude_code(_cfg(), err=lambda _t: None, app_runner=app) == 1


def test_run_tui_preflight_failure_writes_nothing(env):  # noqa: F811
    _write_config(env, "agent:\n  provider: claude-code\n")
    code = tui_run.run_tui_claude_code(
        load_config(),
        err=lambda _t: None,
        app_runner=_no_app,
        preflight=_preflight(env, euid=0, name="root"),
        popen=PlanPopen(),
        audit=make_log(env),
    )
    assert code == 1
    assert not (audit_home(env) / ".local").exists()


def _no_app(controller: Any, status: Any, **_kw: Any) -> int:
    raise AssertionError("no app")
