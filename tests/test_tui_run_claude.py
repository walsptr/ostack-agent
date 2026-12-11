"""Tests for the full-screen claude-code chat (TUI part 4c-2b-2).

``tui.run.run_tui_claude_code`` is driven with the real launcher preflight
(fake user ids, a fake ``claude`` script in ``tmp_path`` from
``tests/test_agent_app_claude_chat.py``), an injected ``app_runner`` and,
where only the lifecycle matters, a fake session that records ``close``.
One test runs a real fake ``claude`` with a sleeping child (pattern of
``tests/test_claude_process_group.py``). The routing tests replace
``agent_cli.stdio_isatty``. No network, no real terminal. Every secret and
path below is a fake value.
"""

import os
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

import ostack_agent.tui
from ostack_agent import agent_app, agent_cli, claude_runner, cli
from ostack_agent.claude_runner import ClaudeCodeSession
from ostack_agent.config import AgentConfig, Config, load_config
from ostack_agent.exit_signals import ExitSignals
from ostack_agent.providers.claude_code import SessionInfo
from ostack_agent.tui import run as tui_run
from ostack_agent.tui.claude_controller import (
    RESULT_EXIT,
    RESULT_HANDLED,
    RESULT_STARTED,
    THREAD_NAME,
    ClaudeChatController,
)
from ostack_agent.tui.view import status_line
from tests.test_agent_app_claude_chat import (
    FAKE_OS_PASSWORD,
    PlanPopen,
    _preflight,
    _write_config,
)
from tests.test_agent_app_claude_chat import env as env  # noqa: F401  # pytest fixture
from tests.test_agent_cli import _imported_modules
from tests.test_claude_process_group import Group, _dead, _state
from tests.test_claude_process_group import group as group  # noqa: F401  # pytest fixture

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
WAIT = 5.0

runner = CliRunner()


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


class AppRunner:
    """Fake ``app_runner``: records the call, runs ``action``, returns ``code``."""

    def __init__(
        self, code: Any = 0, raises: Optional[BaseException] = None, action: Any = None
    ) -> None:
        self.code = code
        self.raises = raises
        self.action = action
        # (controller, status bar text at the start); the raw status too.
        self.calls: List[Tuple[Any, str]] = []
        self.statuses: List[Any] = []
        # The credential keyword of each call.
        self.credentials: List[Any] = []

    def __call__(self, controller: Any, status: Any, **kw: Any) -> Any:
        assert set(kw) == {"credential"}
        self.credentials.append(kw["credential"])
        self.statuses.append(status)
        self.calls.append((controller, status() if callable(status) else status))
        if self.action is not None:
            self.action(controller)
        if self.raises is not None:
            raise self.raises
        return self.code


class FakeSession:
    """Duck-typed session that records ``turn``, ``reset`` and ``close``."""

    def __init__(self) -> None:
        self.turns: List[str] = []
        self.resets = 0
        self.closes = 0

    def turn(self, question: str, *, cancel: Optional[threading.Event] = None) -> Any:
        self.turns.append(question)
        return iter(())

    def reset(self) -> None:
        self.resets += 1

    def close(self) -> None:
        self.closes += 1


def _never(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("must not be called")


def _tui(env: Dict[str, Any], **kw: Any) -> Tuple[int, List[str], AppRunner]:
    err: List[str] = []
    app = kw.pop("app_runner", None) or AppRunner()
    kw.setdefault("preflight", _preflight(env))
    kw.setdefault("popen", PlanPopen())
    code = tui_run.run_tui_claude_code(load_config(), err=err.append, app_runner=app, **kw)
    return code, err, app


def _line_err(env: Dict[str, Any], **kw: Any) -> Tuple[int, List[str]]:
    """Exit code and stderr of the line-based claude-code chat, same setup."""
    err: List[str] = []

    def no_input(prompt: str) -> str:
        raise EOFError

    kw.setdefault("preflight", _preflight(env))
    kw.setdefault("popen", PlanPopen())
    code = agent_app.run_chat_claude_code(
        load_config(), read_line=no_input, out=_never, err=err.append, **kw
    )
    return code, err


def _fake_setup(monkeypatch: pytest.MonkeyPatch, session: Any, aliases: Any = ()) -> List[Any]:
    calls: List[Any] = []

    def setup(cfg: Any, agent_cfg: Any, allow_user: Any, console: Any, pre: Any, popen: Any):
        calls.append(allow_user)
        return session, aliases

    monkeypatch.setattr(agent_app, "setup_claude_session", setup)
    return calls


def _cfg() -> Config:
    return Config(platform="rhosp", agent=AgentConfig(provider="claude-code", model="m"))


# --------------------------------------------------------------------------
# 1. setup failures: the messages of the line-based chat, exit 1, no app
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "agent", [None, AgentConfig(provider="openai-compat"), AgentConfig(provider="x")]
)
def test_not_claude_code_exits_1(agent: Any, capsys) -> None:
    err: List[str] = []
    app = AppRunner()
    code = tui_run.run_tui_claude_code(
        Config(platform="rhosp", agent=agent),
        err=err.append,
        preflight=_never,
        popen=_never,
        app_runner=app,
    )
    assert code == 1 and err == [agent_app.NOT_CLAUDE_CODE] and app.calls == []
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("case", ["binary", "root", "stack"])
def test_preflight_failure_same_as_line_chat(env, case, capsys) -> None:  # noqa: F811
    if case == "binary":
        preflight = _preflight(env, which=lambda cmd, path=None: None)
    elif case == "root":
        preflight = _preflight(env, euid=0, name="root")
    else:
        preflight = _preflight(env, name="stack")
    popen = PlanPopen()
    code, err, app = _tui(env, preflight=preflight, popen=popen)
    line_code, line_err = _line_err(env, preflight=preflight)
    assert code == line_code == 1
    assert err == line_err and len(err) == 1
    assert app.calls == [] and popen.calls == []
    assert capsys.readouterr().out == ""


def test_session_not_created_same_as_line_chat(env, monkeypatch) -> None:  # noqa: F811
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise ValueError("bad timeout /secret/path")

    monkeypatch.setattr(claude_runner, "ClaudeCodeSession", broken)
    code, err, app = _tui(env)
    line_code, line_err = _line_err(env)
    assert code == line_code == 1 and err == line_err
    assert err[-1] == agent_app.SESSION_NOT_STARTED.format(name="ValueError")
    assert app.calls == []


def test_warnings_and_dropped_env_before_app_no_ready_line(
    env,  # noqa: F811
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("OS_PASSWORD", FAKE_OS_PASSWORD)
    order: List[str] = []
    err: List[str] = []

    def write(text: str) -> None:
        order.append("err")
        err.append(text)

    def app(controller: Any, status: str, **_kw: Any) -> int:
        order.append("app")
        return 0

    code = tui_run.run_tui_claude_code(
        load_config(), err=write, preflight=_preflight(env), popen=PlanPopen(), app_runner=app
    )
    assert code == 0
    assert any(line.startswith("WARNING: not passing OS_PASSWORD") for line in err)
    assert order[-1] == "app" and "app" not in order[:-1]
    assert agent_app.CHAT_READY not in err
    assert all(FAKE_OS_PASSWORD not in line for line in err)
    assert capsys.readouterr().out == ""


# --------------------------------------------------------------------------
# 2. success: controller, status bar, exit codes
# --------------------------------------------------------------------------


def test_controller_and_status_bar(env) -> None:  # noqa: F811
    root = str(env["root"])
    model = f"{root}/m"
    _write_config(env, f"cloud: lab\nagent:\n  provider: claude-code\n  model: {model}\n")
    code, err, app = _tui(env)
    assert code == 0 and err == []
    ((controller, status),) = app.calls
    assert isinstance(controller, ClaudeChatController)
    assert status.startswith("platform: rhosp | cloud: lab | provider: claude-code | model: ")
    assert "\x1b" not in status and "\n" not in status
    assert root not in status and str(env["home"]) not in status
    assert status == agent_app.alias_paths(
        status_line("rhosp", "lab", "claude-code", model),
        agent_app.path_aliases(root, str(env["home"])),
    )


def test_status_bar_is_cleaned_one_line(monkeypatch) -> None:
    # config.yaml cannot hold such a model; the Config object can.
    _fake_setup(monkeypatch, FakeSession(), agent_app.path_aliases("/srv/fake-root", None))
    agent = AgentConfig(provider="claude-code", model="/srv/fake-root/m\x1b[31m\nx")
    app = AppRunner()
    code = tui_run.run_tui_claude_code(
        Config(platform="rhosp\r", agent=agent), err=_never, app_runner=app
    )
    status = app.calls[0][1]
    assert code == 0 and status.endswith("model: ./m x")
    assert "\x1b" not in status and "\n" not in status and "\r" not in status


def test_status_model_dash_without_model(env) -> None:  # noqa: F811
    _write_config(env, "agent:\n  provider: claude-code\n")
    code, _err, app = _tui(env)
    assert code == 0 and app.calls[0][1].endswith("model: -")


def test_status_bar_follows_init_model_with_aliases(monkeypatch) -> None:
    """Before a turn the configured model; then the model claude reported."""
    root = "/srv/fake-root"

    class InitSession(FakeSession):
        def turn(self, question: str, *, cancel: Optional[threading.Event] = None) -> Any:
            self.turns.append(question)
            return iter([SessionInfo("fake-session-id", f"{root}/init-model")])

    _fake_setup(monkeypatch, InitSession(), agent_app.path_aliases(root, None))
    seen: List[str] = []

    def action(controller: Any) -> None:
        status = app.statuses[0]
        seen.append(status())
        assert controller.submit("/model") == RESULT_HANDLED
        seen.append(status())
        assert controller.submit("q") == RESULT_STARTED
        assert controller.wait(WAIT)
        seen.append(status())

    app = AppRunner(action=action)
    code = tui_run.run_tui_claude_code(_cfg(), err=_never, app_runner=app)
    assert code == 0 and callable(app.statuses[0])
    before, after_model, after_turn = seen
    assert before.endswith("| provider: claude-code | model: m") and before == after_model
    assert after_turn.endswith("| model: ./init-model")
    assert root not in after_turn and "fake-session-id" not in after_turn


@pytest.mark.parametrize("returned, expected", [(0, 0), (130, 130), (None, 1), (True, 1)])
def test_app_exit_code(env, returned: Any, expected: int) -> None:  # noqa: F811
    code, _err, _app = _tui(env, app_runner=AppRunner(code=returned))
    assert code == expected


def test_app_exception_is_a_fixed_line(env) -> None:  # noqa: F811
    code, err, _app = _tui(env, app_runner=AppRunner(raises=RuntimeError("password=hunter2")))
    assert code == 1 and err == [tui_run.APP_FAILED.format(name="RuntimeError")]


def test_default_app_runner_is_run_app_at_call_time(env, monkeypatch) -> None:  # noqa: F811
    app = AppRunner(code=0)
    monkeypatch.setattr(tui_run.tui_app, "run_app", app)
    code = tui_run.run_tui_claude_code(
        load_config(), err=_never, preflight=_preflight(env), popen=PlanPopen()
    )
    assert code == 0 and len(app.calls) == 1


def test_defaults_are_agent_app_injection_points(env, monkeypatch) -> None:  # noqa: F811
    seen: List[Any] = []
    real = _preflight(env)

    def preflight(root: Any, allow_user: Any) -> Any:
        seen.append(allow_user)
        return real(root, allow_user)

    monkeypatch.setattr(agent_app, "claude_preflight", preflight)
    code = tui_run.run_tui_claude_code(load_config(), allow_user="op", app_runner=AppRunner())
    assert code == 0 and seen == ["op"]


# --------------------------------------------------------------------------
# 3. the session is always closed
# --------------------------------------------------------------------------


def _exit_action(controller: Any) -> None:
    assert controller.submit("/exit") == RESULT_EXIT


@pytest.mark.parametrize(
    "app, expected",
    [
        (AppRunner(code=0), 0),
        (AppRunner(code=0, action=_exit_action), 0),
        (AppRunner(raises=KeyboardInterrupt()), 130),
        (AppRunner(raises=OSError("x")), 1),
        (AppRunner(code="weird"), 1),
    ],
)
def test_session_closed_after_app(monkeypatch, app: AppRunner, expected: int) -> None:
    session = FakeSession()
    _fake_setup(monkeypatch, session)
    err: List[str] = []
    code = tui_run.run_tui_claude_code(_cfg(), err=err.append, app_runner=app)
    assert code == expected and session.closes == 1


@pytest.mark.parametrize("broken", ["ClaudeChatController", "status_line"])
def test_controller_or_status_error_is_app_failed_and_closes(monkeypatch, broken: str) -> None:
    session = FakeSession()
    _fake_setup(monkeypatch, session)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise LookupError("/secret/path")

    monkeypatch.setattr(tui_run, broken, boom)
    err: List[str] = []
    app = AppRunner()
    code = tui_run.run_tui_claude_code(_cfg(), err=err.append, app_runner=app)
    assert code == 1 and err == [tui_run.APP_FAILED.format(name="LookupError")]
    assert app.calls == [] and session.closes == 1


def test_running_turn_is_cancelled_and_waited_for(monkeypatch) -> None:
    gate = threading.Event()
    cancels: List[threading.Event] = []

    class Blocking(FakeSession):
        def turn(self, question: str, *, cancel: Optional[threading.Event] = None) -> Any:
            assert cancel is not None
            cancels.append(cancel)

            def items() -> Iterator[Any]:
                gate.set()
                cancel.wait(WAIT)
                return
                yield  # pragma: no cover

            return items()

    session = agent_app.ClosableClaudeSession(Blocking())  # type: ignore[arg-type]
    _fake_setup(monkeypatch, session)

    def start(controller: Any) -> None:
        assert controller.submit("why?") == RESULT_STARTED
        assert gate.wait(WAIT)

    code = tui_run.run_tui_claude_code(_cfg(), err=_never, app_runner=AppRunner(action=start))
    assert code == 0 and session.closed and cancels[0].is_set()
    with pytest.raises(RuntimeError):
        session.turn("again")


def test_real_claude_group_ended_after_app(group: Group, monkeypatch) -> None:  # noqa: F811
    real = ClaudeCodeSession(group.pre, group.env, timeout_s=30, popen=group.rec)
    _fake_setup(monkeypatch, agent_app.ClosableClaudeSession(real))

    def start(controller: Any) -> None:
        assert controller.submit("why is it down?") == RESULT_STARTED
        deadline = threading.Event()
        for _ in range(int(WAIT / 0.02)):
            if group.child_file.exists():
                break
            deadline.wait(0.02)
        assert group.child_file.exists()

    code = tui_run.run_tui_claude_code(
        _cfg(), err=lambda text: None, app_runner=AppRunner(action=start)
    )
    assert code == 0
    proc = group.rec.procs[0]
    assert proc.poll() is not None  # claude reaped
    assert _dead(group.child_pid())  # its tool child too
    assert _state(proc.pid) is None


# --------------------------------------------------------------------------
# 4. SIGTERM / SIGHUP through run_guarded
# --------------------------------------------------------------------------


@pytest.mark.parametrize("sig, expected", [(signal.SIGTERM, 143), (signal.SIGHUP, 129)])
def test_signal_during_app_exits_128_plus(monkeypatch, sig: int, expected: int) -> None:
    session = FakeSession()
    _fake_setup(monkeypatch, session)
    before = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGHUP)}
    after_signal: List[str] = []

    def send(controller: Any) -> None:
        os.kill(os.getpid(), sig)
        threading.Event().wait(WAIT)  # interrupted by the handler
        after_signal.append("not interrupted")

    err: List[str] = []
    code = agent_cli.run_guarded(
        lambda: tui_run.run_tui_claude_code(
            _cfg(), err=err.append, app_runner=AppRunner(action=send)
        )
    )
    assert code == expected and after_signal == []
    assert session.closes == 1
    assert err == [agent_app.INTERRUPTED]
    assert {s: signal.getsignal(s) for s in before} == before


# --------------------------------------------------------------------------
# 5. follow-up 4b-2b-2: run_tui guards the controller and status bar too
# --------------------------------------------------------------------------


@pytest.mark.parametrize("broken", ["ChatController", "status_line"])
def test_run_tui_controller_or_status_error_is_app_failed(monkeypatch, broken: str) -> None:
    ready = (object(), object())
    monkeypatch.setattr(tui_run, "setup_agent", lambda *args, **kwargs: ready)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise LookupError("/secret/path")

    monkeypatch.setattr(tui_run, broken, boom)
    if broken == "status_line":
        controller = SimpleNamespace(model="m")
        monkeypatch.setattr(tui_run, "ChatController", lambda *args, **kwargs: controller)
    err: List[str] = []
    app = AppRunner()
    cfg = Config(platform="rhosp", agent=AgentConfig(provider="openai-compat", model="m"))
    code = tui_run.run_tui(cfg, environ={}, preflight=_never, err=err.append, app_runner=app)
    assert code == 1 and err == [tui_run.APP_FAILED.format(name="LookupError")]
    assert app.calls == []


# --------------------------------------------------------------------------
# 6. routing of `ostack-agent [chat]` with claude-code
# --------------------------------------------------------------------------

CHAT_ROUTES = [([], None), (["chat"], None), (["chat", "--allow-user", "stack"], "stack")]


@pytest.fixture
def routed(env, monkeypatch) -> Dict[str, List[Any]]:  # noqa: F811
    """claude-code config; both chats recorded (with the guard state), others fail."""
    calls: Dict[str, List[Any]] = {"tui": [], "chat": []}

    def guarded() -> bool:
        handler = signal.getsignal(signal.SIGTERM)
        return isinstance(getattr(handler, "__self__", None), ExitSignals)

    def fake_tui(cfg: Config, **kw: Any) -> int:
        calls["tui"].append((cfg.agent.provider, kw, guarded()))
        return 7

    def fake_chat(cfg: Config, **kw: Any) -> int:
        calls["chat"].append((cfg.agent.provider, kw, guarded()))
        return 5

    # Another test may re-import tui.run: make agent_cli see this module object.
    monkeypatch.setitem(sys.modules, "ostack_agent.tui.run", tui_run)
    monkeypatch.setattr(ostack_agent.tui, "run", tui_run)
    monkeypatch.setattr(tui_run, "run_tui_claude_code", fake_tui)
    monkeypatch.setattr(tui_run, "run_tui", _never)
    monkeypatch.setattr(agent_app, "run_chat_claude_code", fake_chat)
    monkeypatch.setattr(agent_app, "run_chat", _never)
    monkeypatch.setattr(cli, "run_chat", _never)
    return calls


@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_terminal_with_extra_runs_claude_tui_guarded(routed, monkeypatch, args, allow_user) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setattr(tui_run, "tui_available", lambda: True)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 7, result.output
    assert routed == {"tui": [("claude-code", {"allow_user": allow_user}, True)], "chat": []}
    assert result.stderr == ""


@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_terminal_without_extra_hints_then_line_chat(routed, monkeypatch, args, allow_user) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setitem(sys.modules, "prompt_toolkit", None)  # not importable
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 5, result.output
    assert routed == {"tui": [], "chat": [("claude-code", {"allow_user": allow_user}, True)]}
    assert result.stderr == agent_cli.TUI_HINT + "\n"


@pytest.mark.parametrize("tui_ok", [True, False])
@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_no_terminal_is_line_chat_without_hint_or_tui_import(
    routed, monkeypatch, args, allow_user, tui_ok
) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: False)
    monkeypatch.setattr(tui_run, "tui_available", lambda: tui_ok)
    monkeypatch.setitem(sys.modules, "ostack_agent.tui.run", None)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 5, result.output
    assert routed == {"tui": [], "chat": [("claude-code", {"allow_user": allow_user}, True)]}
    assert result.stdout == "" and result.stderr == ""


def test_ask_claude_code_unchanged_on_terminal(routed, monkeypatch) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setattr(tui_run, "tui_available", lambda: True)
    asked: List[Any] = []
    monkeypatch.setattr(agent_app, "run_ask_claude_code", lambda cfg, q, **kw: asked.append(q) or 0)
    result = runner.invoke(agent_cli.app, ["ask", "is it healthy?"])
    assert result.exit_code == 0 and asked == ["is it healthy?"]
    assert routed == {"tui": [], "chat": []}


def test_chat_help_mentions_full_screen_claude_code() -> None:
    result = runner.invoke(agent_cli.app, ["chat", "--help"])
    text = " ".join(result.stdout.split())
    assert result.exit_code == 0
    assert "claude-code" in text and "full-screen" in text
    for word in ("Enter", "Ctrl-C", "Ctrl-D", "Ctrl-T", "/clear", "/export", "line-based"):
        assert word in text, word


def test_readme_documents_full_screen_claude_code() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    start = text.index("**Full-screen claude-code chat.**")
    section = " ".join(text[start : start + 3000].split())
    for word in ("[tui]", "Enter", "Ctrl-C", "Ctrl-D", "Ctrl-T", "/clear", "/export"):
        assert word in section, word
    assert "line-based exactly as before" in section


# --------------------------------------------------------------------------
# 7. ClosableClaudeSession and module rules
# --------------------------------------------------------------------------


def test_closable_session_passes_turns_and_reset() -> None:
    inner = FakeSession()
    session = agent_app.ClosableClaudeSession(inner)  # type: ignore[arg-type]
    own = threading.Event()
    list(session.turn("q1", cancel=own))
    session.reset()
    assert inner.turns == ["q1"] and inner.resets == 1 and not session.closed
    session.close()
    session.close()  # idempotent
    assert own.is_set() and session.closed
    with pytest.raises(RuntimeError) as info:
        session.turn("q2")
    assert str(info.value) == agent_app.SESSION_CLOSED
    assert inner.turns == ["q1"]


def test_closable_session_close_before_any_turn() -> None:
    session = agent_app.ClosableClaudeSession(FakeSession())  # type: ignore[arg-type]
    session.close()
    assert session.closed


_FORBIDDEN = ("claude_runner", "subprocess", "socket", "exit_signals", "prompt_toolkit")


@pytest.mark.parametrize("rel", ["tui/run.py", "tui/claude_controller.py", "tui/controller.py"])
def test_tui_modules_import_boundary(rel: str) -> None:
    for name in _imported_modules(PKG / rel):
        parts = name.split(".")
        for word in _FORBIDDEN:
            assert word not in parts, (rel, name)


def test_setup_claude_session_starts_no_process(env) -> None:  # noqa: F811
    popen = PlanPopen()
    console = agent_app.Console(_never, lambda text: None, ())
    cfg = load_config()
    ready = agent_app.setup_claude_session(cfg, cfg.agent, None, console, _preflight(env), popen)
    assert ready is not None
    session, aliases = ready
    assert isinstance(session, agent_app.ClosableClaudeSession)
    assert aliases == agent_app.path_aliases(str(env["root"]), str(env["home"]))
    assert popen.calls == []
