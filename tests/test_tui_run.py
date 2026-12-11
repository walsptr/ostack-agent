"""Tests for starting the full-screen chat: ``ostack_agent.tui.run`` and its routing.

``run_tui`` is driven with fake providers, the real agent preflight (fake
user ids) and an injected ``app_runner``; the end-to-end test runs the real
application through a pipe input and is skipped without the ``[tui]``
extra. The routing tests replace ``agent_cli.stdio_isatty``. No network, no
process (except one interpreter that only imports ``agent_cli``), no real
terminal. Every key and URL below is a fake value.
"""

import ast
import io
import subprocess  # noqa: S404 - one interpreter that only imports a module
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, launcher
from ostack_agent.agent.provider import ProviderError, TextDelta
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.config import AgentConfig, Config
from ostack_agent.tui import app as tui_app
from ostack_agent.tui import controller as tui_run_controller
from ostack_agent.tui import run as tui_run
from ostack_agent.tui.controller import THREAD_NAME, ChatController
from ostack_agent.tui.view import status_line
from tests.test_agent_app import (
    ENV_NAME,
    FAKE_KEY,
    FAKE_URL,
    Factory,
    Scripted,
    _config,
    _openai_agent,
    _user_preflight,
    _write_config,
    make_env,
)
from tests.test_tui_app import _pipe_input, _until

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
WAIT = 5.0
NOW = datetime(2026, 12, 2, 1, 2, 3, tzinfo=timezone.utc)
LEAKS = (FAKE_KEY, FAKE_URL, "KEYPART")

runner = CliRunner()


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


class AppRunner:
    """Fake ``app_runner``: records the controller and status, returns ``code``."""

    def __init__(self, code: Any = 0, raises: Optional[BaseException] = None) -> None:
        self.code = code
        self.raises = raises
        # (controller, status bar text at the start); the raw status too.
        self.calls: List[Tuple[ChatController, str]] = []
        self.statuses: List[Any] = []
        # The credential keyword of each call.
        self.credentials: List[Any] = []

    def __call__(self, controller: ChatController, status: Any, **kw: Any) -> Any:
        assert set(kw) == {"credential"}
        self.credentials.append(kw["credential"])
        self.statuses.append(status)
        self.calls.append((controller, status() if callable(status) else status))
        if self.raises is not None:
            raise self.raises
        return self.code


def _never(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError("must not be called")


def _tui(cfg: Config, factory: Any = None, **kw: Any) -> Tuple[int, List[str], AppRunner]:
    err: List[str] = []
    app = kw.pop("app_runner", None) or AppRunner()
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    kw.setdefault("err", err.append)
    code = tui_run.run_tui(cfg, provider_factory=factory, app_runner=app, **kw)
    return code, err, app


def _chat_err(cfg: Config, factory: Any = None, **kw: Any) -> Tuple[int, List[str]]:
    """Exit code and stderr of the line-based chat with the same setup."""
    err: List[str] = []
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})

    def no_input(prompt: str) -> str:
        raise EOFError

    code = agent_app.run_chat(
        cfg,
        read_line=no_input,
        out=_never,
        err=err.append,
        provider_factory=factory,
        **kw,
    )
    return code, err


# --------------------------------------------------------------------------
# 1. setup failures: the same fixed messages as the line-based chat, exit 1
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "agent", [None, AgentConfig(provider="claude-code"), AgentConfig(provider="nope")]
)
def test_not_openai_compat_exits_1(agent: Any) -> None:
    cfg = Config(platform="rhosp", agent=agent)
    code, err, app = _tui(cfg, Factory(raises=AssertionError("no provider")))
    assert code == 1
    assert err == [agent_app.NOT_OPENAI_COMPAT]
    assert app.calls == []


def test_preflight_launch_error_same_as_line_chat(env: Dict[str, Any]) -> None:
    cfg = _config(env)
    factory = Factory(Scripted([]))

    def preflight(deploy_root: Any, allow_user: Any) -> Any:
        raise launcher.LaunchError(f"refusing to run as stack {FAKE_KEY}")

    code, err, app = _tui(cfg, factory, preflight=preflight)
    assert (code, err) == _chat_err(cfg, factory, preflight=preflight)
    assert code == 1 and len(err) == 1 and err[0].startswith("ostack-agent: refusing")
    assert FAKE_KEY not in err[0]
    assert app.calls == [] and factory.calls == []


def test_root_refused_by_real_preflight(env: Dict[str, Any]) -> None:
    cfg = _config(env)
    factory = Factory(Scripted([]))
    code, err, app = _tui(cfg, factory, preflight=_user_preflight(euid=0, name="root"))
    assert code == 1 and err[0].startswith("ostack-agent: refusing to run as root")
    assert app.calls == [] and factory.calls == []


def test_provider_factory_error_same_as_line_chat(env: Dict[str, Any]) -> None:
    cfg = _config(env)
    factory = Factory(raises=ProviderError(f"openai-compat: bad setup {FAKE_URL}"))
    code, err, app = _tui(cfg, factory)
    assert (code, err) == _chat_err(cfg, factory)
    assert code == 1 and len(err) == 1 and err[0].startswith("ostack-agent: openai-compat:")
    for leak in LEAKS:
        assert leak not in err[0]
    assert app.calls == []


def test_missing_key_same_as_line_chat(env: Dict[str, Any]) -> None:
    cfg = _config(env)
    code, err, app = _tui(cfg, None, environ={})
    assert (code, err) == _chat_err(cfg, None, environ={})
    assert err == [
        f"ostack-agent: openai-compat: environment variable {ENV_NAME} is not set or empty"
    ]
    assert app.calls == []


def test_skills_unusable_same_as_line_chat(env: Dict[str, Any]) -> None:
    cfg = _config(env)
    real = env["root"] / ".claude" / "skills"
    moved = env["tmp"] / "skills-real"
    real.rename(moved)
    real.symlink_to(moved)
    provider = Scripted([])
    code, err, app = _tui(cfg, Factory(provider))
    assert (code, err) == _chat_err(cfg, Factory(provider))
    assert code == 1 and err[-1] == agent_app.SKILLS_UNUSABLE
    assert app.calls == [] and provider.calls == []


def test_success_prints_no_header_and_no_ready_line(env: Dict[str, Any]) -> None:
    cfg = _config(env)
    code, err, app = _tui(cfg, Factory(Scripted([])))
    assert code == 0 and len(app.calls) == 1
    assert not any(line.startswith("provider: ") for line in err)
    assert agent_app.CHAT_READY not in err


def test_preflight_warnings_on_stderr_before_app(env: Dict[str, Any]) -> None:
    cfg = _config(env)
    order: List[str] = []
    err: List[str] = []

    def preflight(deploy_root: Any, allow_user: Any) -> Any:
        pre = _user_preflight()(deploy_root, allow_user)
        return launcher.AgentPreflight(
            deploy_root=pre.deploy_root,
            skills_dir=pre.skills_dir,
            warnings=(f"WARNING: running as an allowed user \x1b[31m{FAKE_KEY}",),
        )

    def write(line: str) -> None:
        order.append("err")
        err.append(line)

    def app_runner(controller: ChatController, status: str, **_kw: Any) -> int:
        order.append("app")
        return 0

    code, _err, _app = _tui(
        cfg, Factory(Scripted([])), err=write, app_runner=app_runner, preflight=preflight
    )
    assert code == 0
    assert err == ["WARNING: running as an allowed user ***"]
    assert order == ["err", "app"]


def test_failing_stderr_exits_1_without_app(env: Dict[str, Any]) -> None:
    cfg = Config(platform="rhosp", agent=None)

    def broken(line: str) -> None:
        raise BrokenPipeError()

    code, _err, app = _tui(cfg, None, err=broken)
    assert code == 1 and app.calls == []


# --------------------------------------------------------------------------
# 2. status bar
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        f"m-{FAKE_KEY}-x",
        "m\x1b[31mred\x1b[0m",
        "m\nsecond line\r\nthird",
        f"{FAKE_URL}/models/x",
        "password=hunter2",
    ],
)
def test_status_bar_is_one_clean_scrubbed_line(model: str) -> None:
    agent_cfg = AgentConfig(
        provider="openai-compat", model=model, base_url=FAKE_URL, api_key_env=ENV_NAME
    )
    cfg = Config(platform="rhosp", cloud="overcloud", agent=agent_cfg)
    skills_dir = ROOT / ".claude" / "skills"

    def preflight(deploy_root: Any, allow_user: Any) -> Any:
        return launcher.AgentPreflight(
            deploy_root=str(ROOT), skills_dir=str(skills_dir), warnings=()
        )

    code, _err, app = _tui(cfg, Factory(Scripted([])), preflight=preflight)
    assert code == 0
    ((_controller, status),) = app.calls
    secrets = agent_app.agent_secrets(agent_cfg, {ENV_NAME: FAKE_KEY})
    assert status == status_line("rhosp", "overcloud", "openai-compat", model, secrets)
    assert status.startswith("platform: rhosp | cloud: overcloud | provider: openai-compat")
    for leak in (*LEAKS, "hunter2", "\x1b", "\n", "\r"):
        assert leak not in status, leak
    assert len(status) <= agent_app.MAX_LINE_CHARS


# --------------------------------------------------------------------------
# 3. controller wiring and exit codes
# --------------------------------------------------------------------------


def test_controller_gets_the_same_setup(env: Dict[str, Any], monkeypatch) -> None:
    cfg = _config(env)
    provider = Scripted([])
    made: List[Tuple[Any, ...]] = []

    class Recording(ChatController):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            made.append((args, kwargs))
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(tui_run, "ChatController", Recording)

    def clock() -> float:
        return 1.0

    def now() -> datetime:
        return NOW

    code, _err, app = _tui(cfg, Factory(provider), clock=clock, now=now)
    assert code == 0
    ((args, kwargs),) = made
    got_provider, skills, agent_cfg, got_cfg, secrets = args
    assert got_provider is provider and isinstance(skills, SkillLibrary)
    assert agent_cfg is cfg.agent and got_cfg is cfg
    assert list(secrets) == agent_app.agent_secrets(cfg.agent, {ENV_NAME: FAKE_KEY})
    assert FAKE_KEY in secrets
    model_provider = kwargs.pop("model_provider")
    session = kwargs.pop("audit")
    assert isinstance(session, agent_app.AuditSession)
    assert session.provider == agent_app.PROVIDER_NAME
    assert kwargs == {"clock": clock, "now": now}
    assert isinstance(app.calls[0][0], Recording)
    # /model NAME: the same factory (it returns ``provider`` for any model).
    assert callable(model_provider)
    assert model_provider("example-model") is provider


# --------------------------------------------------------------------------
# 2b. dynamic status bar: follows /model
# --------------------------------------------------------------------------


class SwitchingFactory:
    """Provider factory recording the models it was asked for."""

    def __init__(self) -> None:
        self.models: List[Any] = []
        self.environs: List[Any] = []

    def __call__(self, agent_cfg: AgentConfig, environ: Any) -> Any:
        self.models.append(agent_cfg.model)
        self.environs.append(environ)
        return Scripted([])


def test_status_bar_follows_model_switch(env: Dict[str, Any]) -> None:
    cfg = _config(env, extra="  models: [big-model, small-model]\n")
    factory = SwitchingFactory()
    seen: List[str] = []
    notes: List[List[str]] = []

    def action(controller: ChatController, status: Any, **_kw: Any) -> int:
        seen.append(status())
        assert controller.submit("/model big-model") == tui_run_controller.RESULT_HANDLED
        notes.append([text for _, text in controller.lines()])
        seen.append(status())
        assert controller.submit("/model NOPE") == tui_run_controller.RESULT_HANDLED
        seen.append(status())
        return 0

    code, err, _app = _tui(cfg, factory, app_runner=action)
    assert code == 0 and err == []
    assert factory.models == ["example-model", "big-model"]
    assert factory.environs == [{ENV_NAME: FAKE_KEY}] * 2
    assert notes == [[agent_app.MODEL_SET.format(model="big-model")]]
    first, switched, after_unknown = seen
    assert first.endswith("| model: example-model")
    assert switched.endswith("| model: big-model") and "example-model" not in switched
    assert after_unknown == switched
    for text in seen:
        for leak in (*LEAKS, "base_url", "127.0.0.1"):
            assert leak not in text, leak


def test_status_bar_and_allowlist_after_switching_back(env: Dict[str, Any]) -> None:
    """``/model B`` then ``/model A``: back to the first model, list unchanged."""
    cfg = _config(env, extra="  models: [big-model, small-model]\n")
    factory = SwitchingFactory()
    seen: List[str] = []
    listed: List[List[str]] = []

    def action(controller: ChatController, status: Any, **_kw: Any) -> int:
        for line in ("/model big-model", "/model example-model"):
            assert controller.submit(line) == tui_run_controller.RESULT_HANDLED
            seen.append(status())
            assert controller.submit("/model") == tui_run_controller.RESULT_HANDLED
            listed.append([text for _, text in controller.lines()][-2:])
        return 0

    code, err, _app = _tui(cfg, factory, app_runner=action)
    assert code == 0 and err == []
    assert factory.models == ["example-model", "big-model", "example-model"]
    assert seen[0].endswith("| model: big-model")
    assert seen[1].endswith("| model: example-model")
    available = "available: example-model, big-model, small-model"
    assert listed == [["model: big-model", available], ["model: example-model", available]]


def test_status_bar_after_switch_scrubs_secrets(env: Dict[str, Any]) -> None:
    """A model name holding the key is scrubbed in the status bar too."""
    cfg = _config(env, extra=f"  models: [m-{FAKE_KEY}]\n")
    texts: List[str] = []

    def action(controller: ChatController, status: Any, **_kw: Any) -> int:
        controller.submit(f"/model m-{FAKE_KEY}")
        texts.append(status())
        return 0

    code, _err, _app = _tui(cfg, SwitchingFactory(), app_runner=action)
    assert code == 0
    assert texts[0].startswith("platform: ") and "| model: m-" in texts[0]
    for leak in LEAKS:
        assert leak not in texts[0], leak


@pytest.mark.parametrize("returned", [0, 130, 1])
def test_app_runner_exit_code_passed_through(env: Dict[str, Any], returned: int) -> None:
    code, _err, _app = _tui(_config(env), Factory(Scripted([])), app_runner=AppRunner(returned))
    assert code == returned


@pytest.mark.parametrize("returned", [None, True, "0", 1.0])
def test_app_runner_non_int_result_exits_1(env: Dict[str, Any], returned: Any) -> None:
    code, _err, _app = _tui(_config(env), Factory(Scripted([])), app_runner=AppRunner(returned))
    assert code == 1


def test_keyboard_interrupt_from_app_exits_130(env: Dict[str, Any]) -> None:
    app = AppRunner(raises=KeyboardInterrupt())
    code, err, _app = _tui(_config(env), Factory(Scripted([])), app_runner=app)
    assert code == 130 and err[-1] == agent_app.INTERRUPTED


def test_keyboard_interrupt_during_preflight_exits_130(env: Dict[str, Any]) -> None:
    def preflight(deploy_root: Any, allow_user: Any) -> Any:
        raise KeyboardInterrupt

    code, err, app = _tui(_config(env), Factory(Scripted([])), preflight=preflight)
    assert code == 130 and err == [agent_app.INTERRUPTED] and app.calls == []


def test_app_exception_is_a_fixed_line(env: Dict[str, Any]) -> None:
    app = AppRunner(raises=OSError(f"terminal broke {FAKE_KEY}"))
    code, err, _app = _tui(_config(env), Factory(Scripted([])), app_runner=app)
    assert code == 1
    assert err[-1] == tui_run.APP_FAILED.format(name="OSError")
    assert all(FAKE_KEY not in line and "terminal broke" not in line for line in err)


def test_default_app_runner_is_run_app_at_call_time(env: Dict[str, Any], monkeypatch) -> None:
    seen: List[str] = []
    monkeypatch.setattr(
        tui_app, "run_app", lambda controller, status, **kw: seen.append(status) or 130
    )
    code = tui_run.run_tui(
        _config(env),
        provider_factory=Factory(Scripted([])),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        err=lambda line: None,
    )
    assert code == 130 and len(seen) == 1


# --------------------------------------------------------------------------
# 4. end to end with the real application (optional extra)
# --------------------------------------------------------------------------


def test_e2e_question_answer_exit(env: Dict[str, Any]) -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    cfg = _config(env)
    provider = Scripted([[TextDelta(f"the answer, key {FAKE_KEY}\n")]])
    screen = io.StringIO()
    output = Vt100_Output(screen, lambda: Size(rows=30, columns=120), enable_cpr=False)
    shown: List[List[str]] = []
    errors: List[BaseException] = []
    err: List[str] = []

    with _pipe_input() as inp:

        def app_runner(controller: ChatController, status: str, credential: Any = None) -> int:
            def feeder() -> None:
                try:
                    inp.send_text("is the control plane healthy?\r")
                    assert _until(
                        lambda: (
                            any("the answer" in t for _, t in controller.lines())
                            and not controller.busy
                        )
                    )
                    time.sleep(0.2)  # let the redraw reach the screen
                    shown.append([text for _, text in controller.lines()])
                    inp.send_text("/exit\r")
                except BaseException as exc:  # reported after the app exits
                    errors.append(exc)
                    inp.send_text("\x03\x03\x04")

            thread = threading.Thread(target=feeder, name="test-feeder", daemon=True)
            thread.start()
            try:
                return tui_app.run_app(
                    controller, status, input=inp, output=output, credential=credential
                )
            finally:
                thread.join(WAIT)

        code = tui_run.run_tui(
            cfg,
            provider_factory=Factory(provider),
            preflight=_user_preflight(),
            environ={ENV_NAME: FAKE_KEY},
            err=err.append,
            app_runner=app_runner,
            now=lambda: NOW,
        )

    assert not errors, errors
    assert code == 0
    assert shown == [["is the control plane healthy?", "the answer, key ***"]]
    assert len(provider.calls) == 1
    screen_text = screen.getvalue()
    assert "the answer, key ***" in screen_text
    assert "provider: openai-compat | model: example-model" in screen_text
    for leak in LEAKS:
        assert leak not in screen_text, leak
        assert all(leak not in line for line in err)


# --------------------------------------------------------------------------
# 5. routing of `ostack-agent [chat]`
# --------------------------------------------------------------------------

CHAT_ROUTES = [([], None), (["chat"], None), (["chat", "--allow-user", "stack"], "stack")]


@pytest.fixture
def routed(env: Dict[str, Any], monkeypatch) -> Dict[str, List[Any]]:
    """openai-compat config; run_tui/run_chat recorded, other paths fail."""
    _write_config(env, _openai_agent())
    calls: Dict[str, List[Any]] = {"tui": [], "chat": []}

    def fake_tui(cfg: Config, **kw: Any) -> int:
        calls["tui"].append((cfg.agent.provider, kw))
        return 7

    def fake_chat(cfg: Config, **kw: Any) -> int:
        calls["chat"].append((cfg.agent.provider, kw))
        return 5

    monkeypatch.setattr(tui_run, "run_tui", fake_tui)
    monkeypatch.setattr(agent_app, "run_chat", fake_chat)
    monkeypatch.setattr(agent_app, "run_chat_claude_code", _never)
    monkeypatch.setattr(cli, "run_chat", _never)
    return calls


@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_terminal_with_extra_runs_tui(routed, monkeypatch, args, allow_user) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setattr(tui_run, "tui_available", lambda: True)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 7, result.output
    assert routed == {"tui": [("openai-compat", {"allow_user": allow_user})], "chat": []}
    assert result.stderr == ""


@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_terminal_without_extra_hints_then_line_chat(routed, monkeypatch, args, allow_user) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setitem(sys.modules, "prompt_toolkit", None)  # not importable
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 5, result.output
    assert routed == {"tui": [], "chat": [("openai-compat", {"allow_user": allow_user})]}
    assert result.stderr == agent_cli.TUI_HINT + "\n"
    assert agent_cli.TUI_HINT == (
        "ostack-agent: full-screen chat needs the optional extra: pip install 'ostack-agent[tui]'"
    )


@pytest.mark.parametrize("tui_ok", [True, False])
@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_no_terminal_is_line_chat_without_hint_or_tui_import(
    routed, monkeypatch, args, allow_user, tui_ok
) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: False)
    monkeypatch.setattr(tui_run, "tui_available", lambda: tui_ok)
    # Any import of the tui package from agent_cli would fail now.
    monkeypatch.setitem(sys.modules, "ostack_agent.tui.run", None)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 5, result.output
    assert routed == {"tui": [], "chat": [("openai-compat", {"allow_user": allow_user})]}
    assert result.stdout == "" and result.stderr == ""


def test_real_stdio_isatty_under_cli_runner_is_false(routed, monkeypatch) -> None:
    monkeypatch.setattr(tui_run, "tui_available", lambda: True)
    result = runner.invoke(agent_cli.app, ["chat"])
    assert result.exit_code == 5 and routed["tui"] == []


@pytest.mark.parametrize("stdin_tty, stdout_tty", [(True, False), (False, True), (False, False)])
def test_stdio_isatty_needs_both(monkeypatch, stdin_tty: bool, stdout_tty: bool) -> None:
    class Stream:
        def __init__(self, tty: bool) -> None:
            self.tty = tty

        def isatty(self) -> bool:
            return self.tty

    monkeypatch.setattr(sys, "stdin", Stream(stdin_tty))
    monkeypatch.setattr(sys, "stdout", Stream(stdout_tty))
    assert agent_cli._stdio_isatty() is False
    monkeypatch.setattr(sys, "stdin", Stream(True))
    monkeypatch.setattr(sys, "stdout", Stream(True))
    assert agent_cli._stdio_isatty() is True


def test_stdio_isatty_never_raises(monkeypatch) -> None:
    class Closed:
        def isatty(self) -> bool:
            raise ValueError("I/O operation on closed file")

    monkeypatch.setattr(sys, "stdin", Closed())
    assert agent_cli._stdio_isatty() is False
    monkeypatch.setattr(sys, "stdin", None)
    assert agent_cli._stdio_isatty() is False


def test_hint_write_error_still_runs_line_chat(routed, monkeypatch) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setattr(tui_run, "tui_available", lambda: False)

    def broken(text: str) -> None:
        raise BrokenPipeError()

    monkeypatch.setattr(agent_app, "write_stderr", broken)
    result = runner.invoke(agent_cli.app, ["chat"])
    assert result.exit_code == 5 and len(routed["chat"]) == 1


def test_no_agent_section_is_ostack_chat_on_terminal(env: Dict[str, Any], monkeypatch) -> None:
    _write_config(env, None)
    calls: List[Any] = []
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setattr(tui_run, "run_tui", _never)
    monkeypatch.setattr(agent_app, "run_chat", _never)
    monkeypatch.setattr(cli, "run_chat", lambda **kw: calls.append(kw))
    result = runner.invoke(agent_cli.app, [])
    assert result.exit_code == 0 and calls == [{"allow_user": None}]


def test_ask_unchanged_on_terminal(routed, monkeypatch) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", lambda: True)
    monkeypatch.setattr(tui_run, "tui_available", lambda: True)
    asked: List[Any] = []
    monkeypatch.setattr(agent_app, "run_ask", lambda cfg, q, **kw: asked.append(q) or 0)
    result = runner.invoke(agent_cli.app, ["ask", "is it healthy?"])
    assert result.exit_code == 0 and asked == ["is it healthy?"]
    assert routed == {"tui": [], "chat": []}


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
def test_nesting_guard_runs_first(routed, monkeypatch, marker: str) -> None:
    monkeypatch.setattr(agent_cli, "stdio_isatty", _never)
    monkeypatch.setattr(agent_app, "agent_loop_config", _never)
    monkeypatch.setenv(marker, "1")
    result = runner.invoke(agent_cli.app, ["chat"])
    assert result.exit_code == 1
    assert routed == {"tui": [], "chat": []}


# --------------------------------------------------------------------------
# 6. module rules
# --------------------------------------------------------------------------


def _private_imports(path: Path) -> List[str]:
    """Names starting with ``_`` imported from another module."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            found.extend(a.name for a in node.names if a.name.startswith("_"))
        elif isinstance(node, ast.Import):
            found.extend(
                a.name for a in node.names if any(p.startswith("_") for p in a.name.split("."))
            )
        elif (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("_")
            and not node.attr.startswith("__")
            and isinstance(node.value, ast.Name)
            and node.value.id != "self"
        ):
            found.append(f"{node.value.id}.{node.attr}")
    return found


def test_private_import_matcher(tmp_path: Path) -> None:
    sample = tmp_path / "m.py"
    sample.write_text(
        "from a import _x, y\nimport b._c\nfrom d import e\nz = mod._hidden\nself._ok = 1\n",
        encoding="utf-8",
    )
    assert _private_imports(sample) == ["_x", "b._c", "mod._hidden"]


@pytest.mark.parametrize("rel", ["tui/controller.py", "tui/run.py"])
def test_tui_modules_import_no_private_names(rel: str) -> None:
    assert _private_imports(PKG / rel) == []


def test_run_module_needs_no_prompt_toolkit(monkeypatch) -> None:
    import importlib

    monkeypatch.setitem(sys.modules, "prompt_toolkit", None)
    monkeypatch.delitem(sys.modules, "ostack_agent.tui.run")
    fresh = importlib.import_module("ostack_agent.tui.run")
    assert fresh.tui_available() is False


def test_importing_agent_cli_loads_no_tui_module() -> None:
    code = (
        "import sys\n"
        "import ostack_agent.agent_cli\n"
        "loaded = sorted(m for m in sys.modules if m == 'ostack_agent.tui'"
        " or m.startswith('ostack_agent.tui.') or m.split('.')[0] == 'prompt_toolkit')\n"
        "print(','.join(loaded))\n"
    )
    proc = subprocess.run(  # noqa: S603 - fixed argv, this interpreter
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == ""
