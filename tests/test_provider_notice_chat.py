"""Claude CLI messages mapped to neutral messages in the chats (M5.2 item 13e).

Line-mode chat and the full-screen chat (``tui.run.run_tui_claude_code``)
run with the real launcher preflight and the fake ``claude`` of
``tests/test_agent_app_claude_chat.py`` replaying
``tests/fixtures/claude_code/session_cli_*.jsonl`` and exiting with status
1. The raw CLI text must never reach stdout, stderr, the TUI view, the
recorded history or ``/export``. All values are fake.
"""

from typing import Any, Dict, List

import pytest

from ostack_agent import agent_app
from ostack_agent.config import load_config
from ostack_agent.tui import run as tui_run
from ostack_agent.tui.claude_controller import RESULT_STARTED
from ostack_agent.tui.view import STYLE_ANSWER
from tests.test_agent_app_claude_chat import (
    BASIC_ANSWER,
    FIXED,
    FIXTURES,
    QUESTION,
    PlanPopen,
    _base_argv,
    _export,
    _preflight,
)
from tests.test_agent_app_claude_chat import env as env  # noqa: F401  # pytest fixture
from tests.test_provider_notice_ask import CASES, RAW_CLI_TEXTS, STOPPED
from tests.test_provider_token_ask import TOKEN

WAIT = 10.0


def _plan(name: str) -> Dict[str, str]:
    return {"FAKE_MODE": "exit", "FAKE_STATUS": "1", "FAKE_FIXTURE": str(FIXTURES / name)}


def _assert_no_raw(lines: List[str]) -> None:
    for line in lines:
        for raw in RAW_CLI_TEXTS:
            assert raw not in line, (raw, line)


@pytest.mark.parametrize("name, message", CASES)
def test_line_chat_stop_line_is_the_neutral_message(env, name, message):
    code, out, err, rec = _export(env, [QUESTION, "/export t.md"], plan=[_plan(name)])
    assert code == 0
    assert out == []
    assert err.count(STOPPED + message) == 1
    assert sum(line.count(message) for line in err) == 1
    assert err[-1] == agent_app.EXPORTED.format(count=2)
    _assert_no_raw(out + err)
    text = (env["work"] / "t.md").read_text(encoding="utf-8")
    _assert_no_raw([text])
    assert QUESTION in text and "turn stopped (error)" in text
    # Not recorded as an answer: no assistant text besides the stop note.
    assert text.count("### Assistant") == 1
    assert rec.argv(0) == _base_argv(env)
    rec.assert_reaped()


def test_line_chat_next_turn_after_a_notice_is_fresh(env):
    plan = [_plan("session_cli_login.jsonl"), {"FAKE_MODE": "replay"}]
    code, out, err, rec = _export(env, [QUESTION, QUESTION], plan=plan)
    assert code == 0
    assert out == [BASIC_ANSWER]
    assert err.count(STOPPED + agent_app.PROVIDER_LOGIN_MESSAGE) == 1
    # The failed turn did not complete: the next one is not resumed.
    assert rec.argv(1) == _base_argv(env)
    _assert_no_raw(out + err)
    rec.assert_reaped()


def test_line_chat_stored_token_never_shown(env, monkeypatch, tmp_path):
    monkeypatch.setattr(agent_app, "load_provider_token", lambda: TOKEN)
    text = (FIXTURES / "session_cli_login.jsonl").read_text(encoding="utf-8")
    planted = tmp_path / "planted.jsonl"
    planted.write_text(text.replace("Invalid API key", f"Invalid API key {TOKEN}"), "utf-8")
    plan = [{"FAKE_MODE": "exit", "FAKE_STATUS": "1", "FAKE_FIXTURE": str(planted)}]
    code, out, err, _rec = _export(env, [QUESTION, "/export t.md"], plan=plan)
    assert code == 0
    assert all(TOKEN not in line for line in out + err)
    assert TOKEN not in (env["work"] / "t.md").read_text(encoding="utf-8")
    assert any(agent_app.PROVIDER_LOGIN_MESSAGE in line for line in err)


@pytest.mark.parametrize("name, message", CASES)
def test_tui_stop_line_is_the_neutral_message(env, monkeypatch, name, message):
    monkeypatch.setattr(agent_app, "load_provider_token", lambda: TOKEN)
    rec = PlanPopen([_plan(name)])
    seen: List[str] = []
    shown: List[Any] = []

    def app_runner(controller: Any, status: Any, **_kw: Any) -> int:
        assert controller.submit(QUESTION) == RESULT_STARTED
        assert controller.wait(WAIT)
        shown.extend(controller.lines())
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
    texts = [text for _style, text in shown]
    assert sum(text.count(message) for text in texts) == 1
    assert any(text.endswith(message) and "turn stopped (error)" in text for text in texts)
    # No answer block.
    assert [style for style, _ in shown if style == STYLE_ANSWER] == []
    _assert_no_raw(seen + err)
    assert all(TOKEN not in line for line in seen + err)
    text = (env["work"] / "t.md").read_text(encoding="utf-8")
    _assert_no_raw([text])
    assert TOKEN not in text
    assert text.count("### Assistant") == 1 and "turn stopped (error)" in text
    rec.assert_reaped()
