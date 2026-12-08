"""Claude CLI messages mapped to neutral messages in ``ostack-agent ask`` (M5.2 item 13e).

The fake ``claude`` of ``tests/test_agent_app_claude_code.py`` replays
``tests/fixtures/claude_code/session_cli_*.jsonl`` (init, a message written
by the CLI itself, an error ``result``) and exits with status 1, as the
Claude CLI does for an invalid login, a usage limit or an API error. The
raw CLI text must never reach stdout, stderr or the ``--json`` record.
All values are fake.
"""

import json
from pathlib import Path
from typing import Any, List

import pytest

from ostack_agent import agent_app, claude_runner
from ostack_agent.agent.provider import TextDelta, Usage
from ostack_agent.providers.claude_code import (
    NOTICE_LOGIN,
    NOTICE_PROVIDER_ERROR,
    NOTICE_USAGE_LIMIT,
    STREAM_ENDED_EARLY,
    ProviderNotice,
    ResultInfo,
    SessionInfo,
    ToolUseView,
    stream_argv,
)
from tests.test_agent_app_claude_code import FIXTURES, PopenRecorder, _preflight, _run
from tests.test_agent_app_claude_code import env as env  # noqa: F401  # pytest fixture
from tests.test_provider_token_ask import TOKEN

CASES = [
    ("session_cli_login.jsonl", agent_app.PROVIDER_LOGIN_MESSAGE),
    ("session_cli_usage_limit.jsonl", agent_app.PROVIDER_USAGE_LIMIT_MESSAGE),
    ("session_cli_api_error.jsonl", agent_app.PROVIDER_ERROR_MESSAGE),
]
RAW_CLI_TEXTS = (
    "Invalid API key",
    "Please run /login",
    "/login",
    "usage limit reached|1700000000",
    "1700000000",
    "API Error: 500",
    "Internal server error",
    "authentication_failed",
    "<synthetic>",
    "exited with status",
    "the run ended with an error",
)
STOPPED = "ostack-agent: turn stopped (error): "


def _cli_fixture(env: Any, name: str, token: bool = False) -> None:
    monkeypatch = env["monkeypatch"]
    path = FIXTURES / name
    if token:
        text = path.read_text(encoding="utf-8")
        text = text.replace("Invalid API key", f"Invalid API key {TOKEN}")
        text = text.replace("usage limit reached", f"usage limit reached {TOKEN}")
        text = text.replace("API Error: 500", f"API Error: 500 {TOKEN}")
        assert TOKEN in text
        planted = Path(env["tmp"]) / ("planted-" + name)
        planted.write_text(text, encoding="utf-8")
        path = planted
    monkeypatch.setenv("FAKE_MODE", "exit")
    monkeypatch.setenv("FAKE_STATUS", "1")
    monkeypatch.setenv("FAKE_FIXTURE", str(path))


def _assert_no_raw(lines: List[str]) -> None:
    for line in lines:
        for raw in RAW_CLI_TEXTS:
            assert raw not in line, (raw, line)


# --------------------------------------------------------------------------
# 1. the three neutral messages
# --------------------------------------------------------------------------


def test_neutral_messages_are_fixed():
    assert agent_app.PROVIDER_LOGIN_MESSAGE == (
        "ostack-agent: provider login is missing or no longer valid; "
        "run 'ostack-agent login' (check with 'ostack-agent status')"
    )
    assert agent_app.PROVIDER_USAGE_LIMIT_MESSAGE == (
        "ostack-agent: provider usage limit reached; try again later or contact the account owner"
    )
    assert agent_app.PROVIDER_ERROR_MESSAGE == (
        "ostack-agent: the provider returned an error; try again later"
    )
    assert agent_app.NOTICE_MESSAGES == {
        NOTICE_LOGIN: agent_app.PROVIDER_LOGIN_MESSAGE,
        NOTICE_USAGE_LIMIT: agent_app.PROVIDER_USAGE_LIMIT_MESSAGE,
        NOTICE_PROVIDER_ERROR: agent_app.PROVIDER_ERROR_MESSAGE,
    }
    for message in agent_app.NOTICE_MESSAGES.values():
        assert message.isascii() and message.isprintable()
        lowered = message.lower()
        for word in (
            "/login",
            "claude login",
            "setup-token",
            "claude ",
            "http",
            "://",
            "plan",
            "pro ",
            "max ",
            "$",
            "admin",
            "password",
            "token",
            "reset",
        ):
            assert word not in lowered, (word, message)


# --------------------------------------------------------------------------
# 2. ClaudeTurn.stop() precedence
# --------------------------------------------------------------------------


def _turn(*items: Any) -> agent_app.ClaudeTurn:
    turn = agent_app.ClaudeTurn()
    aliases = agent_app.path_aliases("/srv/fake-deploy", "/home/fake-operator")
    for item in items:
        turn.add(item, aliases)
    return turn


SID = "7c6d5e4f-3a2b-4c1d-9e8f-a0b1c2d3e4f5"


@pytest.mark.parametrize(
    "kind, message",
    [
        (NOTICE_LOGIN, agent_app.PROVIDER_LOGIN_MESSAGE),
        (NOTICE_USAGE_LIMIT, agent_app.PROVIDER_USAGE_LIMIT_MESSAGE),
        (NOTICE_PROVIDER_ERROR, agent_app.PROVIDER_ERROR_MESSAGE),
        ("other", agent_app.PROVIDER_ERROR_MESSAGE),
    ],
)
def test_stop_notice_wins_over_exit_status_and_error_result(kind, message):
    # The real order: init -> CLI message -> error result -> exit 1.
    turn = _turn(
        SessionInfo(SID, "m"),
        ProviderNotice(kind),
        Usage(),
        ResultInfo(is_error=True, subtype="success", num_turns=1),
    )
    turn.error = "claude-code: exited with status 1"
    assert turn.stop() == ("error", message)
    turn.error = None
    assert turn.stop() == ("error", message)
    # Without a result line (stream ended early) the notice wins too.
    early = _turn(SessionInfo(SID, "m"), ProviderNotice(kind))
    assert early.stop() == ("error", message)
    assert STREAM_ENDED_EARLY not in early.stop()


def test_stop_first_notice_kept_timeout_and_cancel_keep_their_message():
    turn = _turn(ProviderNotice(NOTICE_USAGE_LIMIT), ProviderNotice(NOTICE_LOGIN))
    assert turn.stop() == ("error", agent_app.PROVIDER_USAGE_LIMIT_MESSAGE)
    turn.error = claude_runner.TIMED_OUT
    assert turn.stop() == ("timeout", claude_runner.TIMED_OUT)
    turn.error = claude_runner.CANCELLED
    assert turn.stop() == ("error", claude_runner.CANCELLED)
    # Without a notice nothing changes.
    plain = _turn(ResultInfo(is_error=True, subtype="error_max_turns", num_turns=1))
    assert plain.stop() == ("error", "claude-code: the run ended with an error (error_max_turns)")
    plain.error = "claude-code: exited with status 1"
    assert plain.stop() == ("error", "claude-code: exited with status 1")


def test_nothing_after_a_notice_is_recorded():
    view = ToolUseView(id="t1", name="Bash", summary="ostack detect")
    turn = _turn(TextDelta("before"), ProviderNotice(NOTICE_LOGIN), TextDelta("after"), view)
    assert turn.texts == ["before"] and turn.tools == []
    assert agent_app.stops_turn(ProviderNotice(NOTICE_LOGIN))
    assert agent_app.stops_turn(ResultInfo(is_error=True, subtype="success", num_turns=1))
    assert not agent_app.stops_turn(ResultInfo(is_error=False, subtype="success", num_turns=1))


# --------------------------------------------------------------------------
# 3. ostack-agent ask end to end
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name, message", CASES)
def test_ask_prints_only_the_neutral_message(env, name, message):
    _cli_fixture(env, name)
    rec = PopenRecorder()
    code, out, err = _run(env, popen=rec)
    assert code == 1
    assert out == []
    assert err == ["provider: claude-code, model: claude-model-fixture", STOPPED + message]
    assert sum(line.count(message) for line in err) == 1
    _assert_no_raw(out + err)
    # argv unchanged.
    assert rec.calls[0]["argv"] == stream_argv(_preflight(env)(str(env["root"]), None))
    rec.assert_reaped()


@pytest.mark.parametrize("name, message", CASES)
def test_ask_json_has_empty_text_and_the_neutral_error(env, name, message):
    _cli_fixture(env, name)
    code, out, err = _run(env, json_out=True)
    assert code == 1 and len(out) == 1
    assert json.loads(out[0]) == {
        "text": "",
        "stop_reason": "error",
        "steps": 1,
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "error": message,
    }
    assert err[-1] == STOPPED + message
    _assert_no_raw(out + err)


def test_ask_json_without_notice_has_no_error_key(env):
    code, out, _err = _run(env, json_out=True)
    assert code == 0 and "error" not in json.loads(out[0])


@pytest.mark.parametrize("name, message", CASES)
def test_ask_stored_token_never_shown_on_the_error_path(env, monkeypatch, name, message):
    monkeypatch.setattr(agent_app, "load_provider_token", lambda: TOKEN)
    _cli_fixture(env, name, token=True)
    for json_out in (False, True):
        code, out, err = _run(env, json_out=json_out)
        assert code == 1
        assert all(TOKEN not in line for line in out + err)
        assert any(message in line for line in err)
        _assert_no_raw(out + err)
