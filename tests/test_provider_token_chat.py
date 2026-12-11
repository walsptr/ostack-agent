"""Stored provider token in the claude-code chats (M5.2 item 13b).

The line-based chat (:func:`ostack_agent.agent_app.run_chat_claude_code`)
and the full-screen chat (:func:`ostack_agent.tui.run.run_tui_claude_code`)
share :func:`ostack_agent.agent_app._claude_prepare`: the token reaches the
fake ``claude`` (``tests/test_agent_app_claude_chat.py``) through its
environment only and is scrubbed from every line shown, the status bar and
``/export``. The token is a fake planted value.
"""

import os
from typing import Any, List

from ostack_agent import agent_app, launcher, provider_token
from ostack_agent.config import load_config
from ostack_agent.providers.claude_code import stream_argv
from ostack_agent.tui import run as tui_run
from ostack_agent.tui.claude_controller import RESULT_STARTED
from tests.test_agent_app_claude_chat import (
    FIXED,
    QUESTION,
    PlanPopen,
    _chat,
    _export,
    _preflight,
    _write_config,
)
from tests.test_agent_app_claude_chat import env as env  # noqa: F401  # pytest fixture
from tests.test_provider_token_ask import OAUTH, TOKEN, planted_fixture

WAIT = 10.0


def _stored(monkeypatch: Any, value: Any) -> None:
    monkeypatch.setattr(agent_app, "load_provider_token", lambda: value)


def test_line_chat_passes_token_in_env_of_every_turn(env, monkeypatch):
    _stored(monkeypatch, TOKEN)
    before = dict(os.environ)
    rec = PlanPopen()
    code, out, err = _chat(env, [QUESTION, "again"], popen=rec)
    assert code == 0, err
    assert len(rec.calls) == 2
    expected_env = launcher.launch_env(os.environ)
    expected_env[OAUTH] = TOKEN
    pre = _preflight(env)(str(env["root"]), None)
    for call in rec.calls:
        assert call["env"] == expected_env
        assert all(TOKEN not in arg for arg in call["argv"])
    assert rec.argv(0) == stream_argv(pre)
    assert dict(os.environ) == before
    assert all(TOKEN not in line for line in out + err)
    rec.assert_reaped()


def test_line_chat_token_error_starts_nothing(env, monkeypatch):
    def broken() -> Any:
        raise provider_token.TokenError(provider_token.ERR_READ)

    monkeypatch.setattr(agent_app, "load_provider_token", broken)
    rec = PlanPopen()
    code, out, err = _chat(env, [QUESTION], popen=rec)
    assert code == 1 and out == []
    assert err == [agent_app.PROVIDER_TOKEN_UNUSABLE]
    assert rec.calls == []


def test_line_chat_scrubs_planted_token_from_output_and_export(env, monkeypatch):
    _stored(monkeypatch, TOKEN)
    monkeypatch.setenv("FAKE_FIXTURE", planted_fixture(env["tmp"]))
    # The model name of the banner holds the token too.
    _write_config(env, f"agent:\n  provider: claude-code\n  model: m-{TOKEN}\n")
    code, out, err, _rec = _export(env, [QUESTION, "/export t.md"])
    assert code == 0, err
    joined = "\n".join(out + err)
    assert TOKEN not in joined
    assert agent_app.SCRUBBED in "\n".join(out)
    text = (env["work"] / "t.md").read_text(encoding="utf-8")
    assert TOKEN not in text
    assert agent_app.SCRUBBED in text


def test_banner_scrubs_the_token(env, monkeypatch):
    _stored(monkeypatch, TOKEN)
    _write_config(env, f"agent:\n  provider: claude-code\n  model: m-{TOKEN}\n")
    err: List[str] = []

    def no_input(prompt: str) -> str:
        raise EOFError

    code = agent_app.run_chat_claude_code(
        load_config(),
        read_line=no_input,
        out=lambda text: None,
        err=err.append,
        preflight=_preflight(env),
        popen=PlanPopen(),
        now=lambda: FIXED,
    )
    assert code == 0
    assert all(TOKEN not in line for line in err)


def test_tui_passes_token_and_scrubs_view_status_and_export(env, monkeypatch):
    _stored(monkeypatch, TOKEN)
    monkeypatch.setenv("FAKE_FIXTURE", planted_fixture(env["tmp"]))
    _write_config(env, f"agent:\n  provider: claude-code\n  model: m-{TOKEN}\n")
    rec = PlanPopen()
    seen: List[Any] = []

    def app_runner(controller: Any, status: Any, **_kw: Any) -> int:
        seen.append(status())
        assert controller.submit(QUESTION) == RESULT_STARTED
        assert controller.wait(WAIT)
        controller.toggle_last_tool()  # expand the tool output in the view
        seen.extend(text for _style, text in controller.lines())
        controller.submit("/export t.md")
        seen.extend(text for _style, text in controller.lines())
        seen.append(status())
        return 0

    err: List[str] = []
    code = tui_run.run_tui_claude_code(
        load_config(),
        err=err.append,
        preflight=_preflight(env),
        popen=rec,
        app_runner=app_runner,
        now=lambda: FIXED,
    )
    assert code == 0, err
    assert rec.calls[0]["env"][OAUTH] == TOKEN
    assert all(TOKEN not in arg for arg in rec.argv(0))
    assert len(seen) > 3
    assert all(TOKEN not in line for line in seen + err)
    assert any(agent_app.SCRUBBED in line for line in seen)
    text = (env["work"] / "t.md").read_text(encoding="utf-8")
    assert TOKEN not in text and agent_app.SCRUBBED in text
    rec.assert_reaped()
