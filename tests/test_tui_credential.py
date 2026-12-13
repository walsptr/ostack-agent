"""Tests for the ``credential:`` line of the full-screen chat banner (M5.5 R4-e5c).

``tui.run.run_tui`` (openai-compat: real agent preflight with fake user
ids, fake providers) and ``tui.run.run_tui_claude_code`` (claude-code: a
fake ``setup_claude_session`` with a recording session, or the real setup
with the fake ``claude`` script for the leak test) are driven with an
injected ``app_runner``. The recording runner builds the real
prompt_toolkit application (pipe input, ``DummyOutput``) with the
``credential`` keyword it got and renders its chat pane, so the screen is
the one the operator would see. The credential probe
(``agent_app.credential_probe``) is always a fake: no process, no network.
Every secret below is a fake value.
"""

import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

import pytest

from ostack_agent import __version__, agent_app
from ostack_agent.config import AgentConfig, Config, load_config
from ostack_agent.tui import app as tui_app
from ostack_agent.tui import run as tui_run
from ostack_agent.tui.banner import banner_lines
from ostack_agent.tui.claude_controller import THREAD_NAME as CLAUDE_THREAD
from ostack_agent.tui.controller import THREAD_NAME
from tests.test_agent_app import (
    ENV_NAME,
    FAKE_KEY,
    Factory,
    Scripted,
    _config,
    _user_preflight,
    make_env,
)
from tests.test_agent_app_claude_chat import PlanPopen, _preflight
from tests.test_agent_app_claude_chat import env as claude_env  # noqa: F401  # pytest fixture
from tests.test_audit_tui import answers, log_file, make_log, records
from tests.test_tui_app import _pipe_input
from tests.test_tui_run_claude import FakeSession, _fake_setup

WAIT = 5.0
LEAKMARK = "LEAKMARK-cred-7431"
UNREADABLE = "credential: unknown (run 'ostack-agent doctor')"
ROLES = [
    ("admin", "credential: admin (read-only enforced by ostack-agent)"),
    ("reader", "credential: reader"),
    ("member", "credential: member"),
    ("unknown", "credential: unknown"),
    (None, UNREADABLE),
]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    return make_env(tmp_path, monkeypatch)


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    names = (THREAD_NAME, CLAUDE_THREAD)
    for thread in threading.enumerate():
        if thread.name in names:
            thread.join(WAIT)
    alive = [t for t in threading.enumerate() if t.name in names and t.is_alive()]
    assert alive == []


class RecordingProbe:
    """A fake credential probe: records each call (and ``order``), answers ``role``."""

    def __init__(self, role: Any, order: Optional[List[str]] = None) -> None:
        self.role = role
        self.calls = 0
        self.order = order

    def __call__(self) -> Any:
        self.calls += 1
        if self.order is not None:
            self.order.append("probe")
        if isinstance(self.role, BaseException):
            raise self.role
        return self.role


class ScreenRunner:
    """Fake ``app_runner``: runs ``script``, then renders the real application once.

    ``screens`` holds the chat pane lines (banner included), ``bars`` the
    status bar text, ``credentials`` the keyword each call got.
    """

    def __init__(
        self,
        script: Optional[Callable[[Any], None]] = None,
        order: Optional[List[str]] = None,
    ) -> None:
        self.script = script
        self.order = order
        self.credentials: List[Any] = []
        self.statuses: List[str] = []
        self.screens: List[List[str]] = []
        self.bars: List[str] = []
        self.lines: List[str] = []

    def __call__(self, controller: Any, status: Any, **kw: Any) -> int:
        assert set(kw) == {"credential"}
        if self.order is not None:
            self.order.append("app")
        credential = kw["credential"]
        self.credentials.append(credential)
        if self.script is not None:
            self.script(controller)
        self.lines.extend(text for _style, text in controller.lines())
        self.statuses.append(status())
        self.bars.append(tui_app.status_bar_text(controller, status()))
        self.screens.append(_render(controller, status, credential))
        return 0


def _render(controller: Any, status: Any, credential: Any) -> List[str]:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output import DummyOutput

    with _pipe_input() as inp:
        application = tui_app.build_application(
            controller, status, input=inp, output=DummyOutput(), credential=credential
        )
    try:
        chat = list(application.layout.find_all_windows())[0].content
        return "".join(text for _style, text, *_ in to_formatted_text(chat.text)).split("\n")
    finally:
        controller.set_on_change(None)


def _banner(screen: List[str]) -> List[str]:
    """The banner lines of a chat pane: everything before the first blank line.

    R5-7: an empty pane line is drawn as one space (mouse mapping).
    """
    return screen[: [row.strip() for row in screen].index("")]


def _assert_line_after_status(runner: ScreenRunner, line: str) -> None:
    assert runner.credentials == [line]
    (screen,) = runner.screens
    status = runner.statuses[0]
    expected = banner_lines(__version__, status, 80, tui_app.TUI_TIPS, line)
    assert _banner(screen) == expected
    assert screen[screen.index(status) + 1] == line
    assert screen.count(line) == 1


def _tui(env: Dict[str, Any], runner: Any, **kw: Any) -> int:
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    kw.setdefault("err", lambda _t: None)
    kw.setdefault("cfg", _config(env))
    kw.setdefault("provider_factory", Factory(answers("a1")))
    cfg = kw.pop("cfg")
    return tui_run.run_tui(cfg, app_runner=runner, **kw)


def _claude_cfg() -> Config:
    return Config(platform="rhosp", agent=AgentConfig(provider="claude-code", model="m"))


# --------------------------------------------------------------------------
# 1. openai-compat: the line, once per chat, after the setup
# --------------------------------------------------------------------------


@pytest.mark.parametrize("role, line", ROLES)
def test_tui_banner_shows_the_credential_line(env, monkeypatch, role, line):
    probe = RecordingProbe(role)
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    runner = ScreenRunner(lambda c: (c.submit("q1"), c.wait(WAIT), c.submit("q2"), c.wait(WAIT)))
    provider = Factory(answers("a1", "a2"))
    assert _tui(env, runner, provider_factory=provider) == 0
    assert probe.calls == 1  # once per chat, not per turn
    _assert_line_after_status(runner, line)
    assert line not in runner.bars[0]


def test_tui_probe_after_setup_and_before_app(env, monkeypatch):
    order: List[str] = []
    factory = Factory(Scripted([]))

    def probe() -> str:
        # The provider was made (setup done); the application not yet.
        assert factory.calls and "app" not in order
        order.append("probe")
        return "reader"

    monkeypatch.setattr(agent_app, "credential_probe", probe)
    runner = ScreenRunner(order=order)
    assert _tui(env, runner, provider_factory=factory) == 0
    assert order == ["probe", "app"]
    assert runner.credentials == ["credential: reader"]


@pytest.mark.parametrize("case", ["not-openai", "preflight", "provider"])
def test_tui_failed_setup_never_probes(env, monkeypatch, case):
    probe = RecordingProbe("admin")
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    runner = ScreenRunner()
    err: List[str] = []
    kw: Dict[str, Any] = {"err": err.append}
    if case == "not-openai":
        kw["cfg"] = Config(platform="rhosp", agent=AgentConfig(provider="claude-code"))
    elif case == "preflight":
        kw["preflight"] = _user_preflight(euid=0, name="root")
    else:
        kw["provider_factory"] = Factory(raises=agent_app.ProviderError("openai-compat: bad"))
    assert _tui(env, runner, **kw) == 1
    assert probe.calls == 0 and runner.credentials == []
    assert not any(text.startswith("credential:") for text in err)


def test_tui_probe_exception_is_unreadable_and_chat_goes_on(env, monkeypatch):
    monkeypatch.setattr(agent_app, "credential_probe", RecordingProbe(OSError(LEAKMARK)))
    runner = ScreenRunner(lambda c: (c.submit("q1"), c.wait(WAIT)))
    err: List[str] = []
    assert _tui(env, runner, err=err.append) == 0
    _assert_line_after_status(runner, UNREADABLE)
    assert "a1" in runner.lines
    assert all(LEAKMARK not in text for text in err + runner.screens[0])


def test_tui_probe_interrupt_exits_130(env, monkeypatch, capsys):
    probe = RecordingProbe(KeyboardInterrupt())
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    runner = ScreenRunner()
    err: List[str] = []
    assert _tui(env, runner, err=err.append) == agent_app.INTERRUPTED_EXIT
    assert err == [agent_app.INTERRUPTED]
    assert probe.calls == 1 and runner.credentials == []
    assert capsys.readouterr().out == ""


def test_tui_leakmark_never_shown_exported_or_audited(env, monkeypatch, capsys):
    probe = RecordingProbe(f"reader {LEAKMARK} token=sk-fake")
    monkeypatch.setattr(agent_app, "credential_probe", probe)

    def script(c: Any) -> None:
        c.submit("q1")
        assert c.wait(WAIT)
        c.submit("/export t.md")

    runner = ScreenRunner(script)
    err: List[str] = []
    assert _tui(env, runner, err=err.append, audit=make_log(env)) == 0
    _assert_line_after_status(runner, UNREADABLE)
    exported = (env["tmp"] / "t.md").read_text(encoding="utf-8")
    audited = log_file(env).read_text(encoding="utf-8")
    assert "q1" in audited and "a1" in exported
    everything = [*err, *runner.screens[0], *runner.bars, *runner.lines, exported, audited]
    captured = capsys.readouterr()
    everything += [captured.out, captured.err]
    for text in everything:
        assert LEAKMARK not in text and "sk-fake" not in text
    assert captured.out == ""


# --------------------------------------------------------------------------
# 2. claude-code: the same, the session always closed
# --------------------------------------------------------------------------


@pytest.mark.parametrize("role, line", ROLES)
def test_claude_tui_banner_shows_the_credential_line(monkeypatch, tmp_path, role, line):
    probe = RecordingProbe(role)
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    session = FakeSession()
    _fake_setup(monkeypatch, session)
    runner = ScreenRunner(lambda c: (c.submit("q1"), c.wait(WAIT), c.submit("q2"), c.wait(WAIT)))
    code = tui_run.run_tui_claude_code(
        _claude_cfg(), err=lambda _t: None, app_runner=runner, audit=make_log({"tmp": tmp_path})
    )
    assert code == 0 and session.closes == 1
    assert probe.calls == 1 and session.turns == ["q1", "q2"]
    _assert_line_after_status(runner, line)


def test_claude_tui_probe_after_setup_and_before_app(monkeypatch):
    order: List[str] = []
    session = FakeSession()
    calls = _fake_setup(monkeypatch, session)

    def probe() -> str:
        assert calls and "app" not in order
        order.append("probe")
        return "member"

    monkeypatch.setattr(agent_app, "credential_probe", probe)
    runner = ScreenRunner(order=order)
    assert tui_run.run_tui_claude_code(_claude_cfg(), err=lambda _t: None, app_runner=runner) == 0
    assert order == ["probe", "app"] and runner.credentials == ["credential: member"]


@pytest.mark.parametrize("case", ["not-claude", "setup-none", "preflight"])
def test_claude_tui_failed_setup_never_probes(claude_env, monkeypatch, case):  # noqa: F811
    probe = RecordingProbe("admin")
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    runner = ScreenRunner()
    err: List[str] = []
    if case == "not-claude":
        cfg = Config(platform="rhosp", agent=AgentConfig(provider="openai-compat"))
        code = tui_run.run_tui_claude_code(cfg, err=err.append, app_runner=runner)
    elif case == "setup-none":
        monkeypatch.setattr(agent_app, "setup_claude_session", lambda *a: None)
        code = tui_run.run_tui_claude_code(_claude_cfg(), err=err.append, app_runner=runner)
    else:
        code = tui_run.run_tui_claude_code(
            load_config(),
            err=err.append,
            app_runner=runner,
            preflight=_preflight(claude_env, euid=0, name="root"),
            popen=PlanPopen(),
        )
    assert code == 1 and probe.calls == 0 and runner.credentials == []
    assert not any(text.startswith("credential:") for text in err)


def test_claude_tui_probe_exception_is_unreadable(monkeypatch):
    monkeypatch.setattr(agent_app, "credential_probe", RecordingProbe(ValueError(LEAKMARK)))
    session = FakeSession()
    _fake_setup(monkeypatch, session)
    runner = ScreenRunner()
    err: List[str] = []
    assert tui_run.run_tui_claude_code(_claude_cfg(), err=err.append, app_runner=runner) == 0
    _assert_line_after_status(runner, UNREADABLE)
    assert session.closes == 1 and err == []


def test_claude_tui_probe_interrupt_exits_130_and_closes(monkeypatch, capsys):
    probe = RecordingProbe(KeyboardInterrupt())
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    session = FakeSession()
    _fake_setup(monkeypatch, session)
    runner = ScreenRunner()
    err: List[str] = []
    code = tui_run.run_tui_claude_code(_claude_cfg(), err=err.append, app_runner=runner)
    assert code == agent_app.INTERRUPTED_EXIT and err == [agent_app.INTERRUPTED]
    assert probe.calls == 1 and runner.credentials == [] and session.closes == 1
    assert capsys.readouterr().out == ""


def test_claude_tui_leakmark_never_shown_exported_or_audited(
    claude_env,  # noqa: F811
    monkeypatch,
    capsys,
):
    probe = RecordingProbe(f"admin\n{LEAKMARK}")
    monkeypatch.setattr(agent_app, "credential_probe", probe)

    def script(c: Any) -> None:
        c.submit("why is it down?")
        assert c.wait(WAIT)
        c.submit("/export t.md")

    runner = ScreenRunner(script)
    err: List[str] = []
    rec = PlanPopen()
    code = tui_run.run_tui_claude_code(
        load_config(),
        err=err.append,
        app_runner=runner,
        preflight=_preflight(claude_env),
        popen=rec,
        audit=make_log(claude_env),
    )
    assert code == 0, err
    rec.assert_reaped()
    _assert_line_after_status(runner, UNREADABLE)
    exported = (claude_env["work"] / "t.md").read_text(encoding="utf-8")
    audited = log_file(claude_env).read_text(encoding="utf-8")
    assert "why is it down?" in audited and "why is it down?" in exported
    captured = capsys.readouterr()
    everything = [*err, *runner.screens[0], *runner.bars, *runner.lines, exported, audited]
    everything += [captured.out, captured.err]
    for text in everything:
        assert LEAKMARK not in text
    assert captured.out == ""


# --------------------------------------------------------------------------
# 3. the audit log records the same class (M5.5 R4-e7b)
# --------------------------------------------------------------------------

AUDIT_ROLES = [
    ("admin", "admin"),
    ("member", "member"),
    ("reader", "reader"),
    ("unknown", "unknown"),
    (None, None),
    (f"reader {LEAKMARK}", None),
    (OSError(LEAKMARK), None),
]


def _expected_line(role: Any) -> str:
    return agent_app.credential_line(role if isinstance(role, str) else None)


@pytest.mark.parametrize("role, want", AUDIT_ROLES)
def test_tui_audit_records_the_credential_class(env, monkeypatch, role, want):
    probe = RecordingProbe(role)
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    runner = ScreenRunner(
        lambda c: (c.submit("q1"), c.wait(WAIT), c.submit("/clear"), c.submit("q2"), c.wait(WAIT))
    )
    provider = Factory(answers("a1", "a2"))
    assert _tui(env, runner, provider_factory=provider, audit=make_log(env)) == 0
    assert probe.calls == 1
    assert runner.credentials == [_expected_line(role)]
    rows = [r for r in records(env) if r["event"] == "question"]
    assert [r["question"] for r in rows] == ["q1", "q2"]
    assert [r["credential"] for r in rows] == [want, want]
    assert len({r["session"] for r in records(env)}) == 1
    assert LEAKMARK not in log_file(env).read_text(encoding="ascii")


@pytest.mark.parametrize("role, want", AUDIT_ROLES)
def test_claude_tui_audit_records_the_credential_class(monkeypatch, tmp_path, role, want):
    probe = RecordingProbe(role)
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    session = FakeSession()
    _fake_setup(monkeypatch, session)
    runner = ScreenRunner(
        lambda c: (c.submit("q1"), c.wait(WAIT), c.submit("/clear"), c.submit("q2"), c.wait(WAIT))
    )
    where = {"tmp": tmp_path}
    code = tui_run.run_tui_claude_code(
        _claude_cfg(), err=lambda _t: None, app_runner=runner, audit=make_log(where)
    )
    assert code == 0 and session.closes == 1
    assert probe.calls == 1 and session.turns == ["q1", "q2"]
    assert runner.credentials == [_expected_line(role)]
    rows = [r for r in records(where) if r["event"] == "question"]
    assert [r["question"] for r in rows] == ["q1", "q2"]
    assert [r["credential"] for r in rows] == [want, want]
    assert len({r["session"] for r in records(where)}) == 1
    assert LEAKMARK not in log_file(where).read_text(encoding="ascii")
