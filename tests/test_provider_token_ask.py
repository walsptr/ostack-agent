"""Stored provider token handed to ``claude`` by ``ostack-agent ask`` (M5.2 item 13b).

The claude-code ``ask`` path runs with the real launcher preflight and the
fake ``claude`` of ``tests/test_agent_app_claude_code.py``; the token hook
``agent_app.load_provider_token`` is replaced per test (tests/conftest.py
makes it report "no stored token" by default) or, for the end-to-end cases,
restored to the real one reading a temporary home. The ``openai-compat``
paths (``ask``, ``chat``, ``eval``) are run with every token reader failing
hard. The token is a fake planted value.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

from ostack_agent import agent_app, launcher, provider_token
from ostack_agent.agent.provider import TextDelta
from ostack_agent.providers.claude_code import stream_argv
from tests.test_agent_app import Scripted, _config, _user_preflight, make_env
from tests.test_agent_app import _run as _run_openai
from tests.test_agent_app_chat import _chat as _chat_openai
from tests.test_agent_app_claude_code import (
    FIXTURES,
    PopenRecorder,
    _never,
    _preflight,
    _run,
)
from tests.test_agent_app_claude_code import env as env  # noqa: F401  # pytest fixture
from tests.test_agent_eval_cli import _config as _eval_config
from tests.test_agent_eval_cli import _eval, _provider

TOKEN = "planted-fake-oauth-token-0123456789_ABC"  # noqa: S105 - fake value
OPERATOR_TOKEN = "operator-fake-oauth-token-9876543210"  # noqa: S105 - fake value
OAUTH = agent_app.OAUTH_TOKEN_ENV

# The real hook, captured before tests/conftest.py replaces it per test.
REAL_LOAD = agent_app.load_provider_token


def _stored(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    monkeypatch.setattr(agent_app, "load_provider_token", lambda: value)


def planted_fixture(tmp: Path) -> str:
    """``session_basic.jsonl`` with the token in a text, a command and a tool result."""
    text = (FIXTURES / "session_basic.jsonl").read_text(encoding="utf-8")
    text = text.replace("Checking the server status.", f"Checking the server status {TOKEN}.")
    text = text.replace("ostack info server ", f"ostack info server {TOKEN} ")
    text = text.replace("password=hunter2", f"leaked {TOKEN}")
    text = text.replace("after a failed connection.", f"after a failed connection {TOKEN}.")
    assert text.count(TOKEN) >= 5
    path = tmp / "session_token.jsonl"
    path.write_text(text, encoding="utf-8")
    return str(path)


# --------------------------------------------------------------------------
# 1. the token goes to claude through its environment only
# --------------------------------------------------------------------------


def test_stored_token_is_in_claude_env_only(env, monkeypatch, tmp_path):
    _stored(monkeypatch, TOKEN)
    record = tmp_path / "record.json"
    monkeypatch.setenv("FAKE_RECORD", str(record))
    before = dict(os.environ)
    rec = PopenRecorder()
    code, out, err = _run(env, popen=rec)
    assert code == 0, err
    # The process environment of ostack-agent is not changed.
    assert dict(os.environ) == before
    assert OAUTH not in os.environ
    call = rec.calls[0]
    expected_env = launcher.launch_env(os.environ)
    expected_env[OAUTH] = TOKEN
    assert call["env"] == expected_env
    data = json.loads(record.read_text(encoding="utf-8"))
    assert OAUTH in data["env"]
    # argv is the fixed stream argv; the token is never in it.
    pre = _preflight(env)(str(env["root"]), None)
    assert call["argv"] == stream_argv(pre)
    assert all(TOKEN not in arg for arg in call["argv"] + data["argv"])
    assert data["stdin"] != "" and TOKEN not in data["stdin"]
    assert all(TOKEN not in line for line in out + err)
    rec.assert_reaped()


def test_claude_env_disables_autoupdater_and_token_only_in_oauth(env, monkeypatch, tmp_path):
    # R3-20b: the claude-code ask path launches claude with auto-update
    # disabled (overriding an inherited value) and the stored token only in
    # CLAUDE_CODE_OAUTH_TOKEN.
    monkeypatch.setenv("DISABLE_AUTOUPDATER", "0")
    _stored(monkeypatch, TOKEN)
    record = tmp_path / "record.json"
    monkeypatch.setenv("FAKE_RECORD", str(record))
    rec = PopenRecorder()
    code, _out, err = _run(env, popen=rec)
    assert code == 0, err
    call_env = rec.calls[0]["env"]
    for name, value in launcher.AUTOUPDATE_ENV_VARS:
        assert call_env[name] == value
    assert call_env["DISABLE_AUTOUPDATER"] == "1"
    assert os.environ["DISABLE_AUTOUPDATER"] == "0"
    assert [name for name, value in call_env.items() if TOKEN in value] == [OAUTH]
    data = json.loads(record.read_text(encoding="utf-8"))
    assert "DISABLE_AUTOUPDATER" in data["env"]


def test_no_stored_token_keeps_env_as_before(env, monkeypatch):
    monkeypatch.setenv(OAUTH, OPERATOR_TOKEN)
    rec = PopenRecorder()
    code, _out, _err = _run(env, popen=rec)
    assert code == 0
    # Exactly the clean environment of before 13b: the operator's own
    # CLAUDE_CODE_OAUTH_TOKEN is left as it is.
    assert rec.calls[0]["env"] == launcher.launch_env(os.environ)
    assert rec.calls[0]["env"][OAUTH] == OPERATOR_TOKEN


def test_stored_token_replaces_operator_env_value(env, monkeypatch):
    monkeypatch.setenv(OAUTH, OPERATOR_TOKEN)
    _stored(monkeypatch, TOKEN)
    rec = PopenRecorder()
    code, _out, _err = _run(env, popen=rec)
    assert code == 0
    assert rec.calls[0]["env"][OAUTH] == TOKEN
    assert os.environ[OAUTH] == OPERATOR_TOKEN


# --------------------------------------------------------------------------
# 2. an unreadable stored token: fail closed
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error", [provider_token.ERR_READ, provider_token.ERR_HOME, provider_token.ERR_DIR]
)
def test_token_error_fails_closed(env, monkeypatch, error):
    def broken() -> Any:
        raise provider_token.TokenError(error)

    monkeypatch.setattr(agent_app, "load_provider_token", broken)
    code, out, err = _run(env, popen=_never)
    assert code == 1 and out == []
    assert err == [agent_app.PROVIDER_TOKEN_UNUSABLE]
    assert "provider-token" not in err[0] and "/" not in err[0]


def _token_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "token-home"
    home.mkdir()
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(home))
    monkeypatch.setattr(agent_app, "load_provider_token", REAL_LOAD)
    return home


def test_real_store_unsafe_file_fails_closed(env, monkeypatch, tmp_path):
    home = _token_home(tmp_path, monkeypatch)
    provider_token.save_token(TOKEN, str(home))
    path = home / ".config" / "ostack-agent" / "provider-token"
    os.chmod(path, 0o644)
    code, out, err = _run(env, popen=_never)
    assert code == 1 and out == []
    assert err == [agent_app.PROVIDER_TOKEN_UNUSABLE]
    assert all(TOKEN not in line and str(home) not in line for line in err)


def test_real_store_token_reaches_claude(env, monkeypatch, tmp_path):
    home = _token_home(tmp_path, monkeypatch)
    provider_token.save_token(TOKEN, str(home))
    rec = PopenRecorder()
    code, _out, _err = _run(env, popen=rec)
    assert code == 0
    assert rec.calls[0]["env"][OAUTH] == TOKEN


def test_real_store_without_token_is_none(env, monkeypatch, tmp_path):
    _token_home(tmp_path, monkeypatch)
    monkeypatch.delenv(OAUTH, raising=False)
    rec = PopenRecorder()
    code, _out, _err = _run(env, popen=rec)
    assert code == 0
    assert OAUTH not in rec.calls[0]["env"]


def test_preflight_failure_comes_before_the_token(env, monkeypatch):
    monkeypatch.setattr(agent_app, "load_provider_token", _never)
    code, _out, err = _run(env, preflight=_preflight(env, euid=0, name="root"), popen=_never)
    assert code == 1 and len(err) == 1
    assert err[0] != agent_app.PROVIDER_TOKEN_UNUSABLE


# --------------------------------------------------------------------------
# 3. the stored token is scrubbed from everything shown
# --------------------------------------------------------------------------


@pytest.mark.parametrize("json_out", [False, True])
def test_planted_token_is_scrubbed_from_ask_output(env, monkeypatch, tmp_path, json_out):
    _stored(monkeypatch, TOKEN)
    monkeypatch.setenv("FAKE_FIXTURE", planted_fixture(tmp_path))
    code, out, err = _run(env, json_out=json_out)
    assert code == 0, err
    joined = "\n".join(out + err)
    assert TOKEN not in joined
    assert agent_app.SCRUBBED in joined
    assert any(line.startswith("> ostack info server ***") for line in err)


# --------------------------------------------------------------------------
# 4. openai-compat and eval never read the token file
# --------------------------------------------------------------------------


@pytest.fixture
def no_token_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        pytest.fail("the provider token was read", pytrace=False)

    monkeypatch.setattr(provider_token, "load_token", boom)
    monkeypatch.setattr(provider_token, "passwd_home", boom)
    monkeypatch.setattr(agent_app, "load_provider_token", boom)


def test_openai_compat_ask_never_reads_the_token(tmp_path, monkeypatch, no_token_read):
    env_ = make_env(tmp_path, monkeypatch)
    provider = Scripted([[TextDelta("ok")]])
    code, out, _err = _run_openai(_config(env_), factory=lambda cfg, environ: provider)
    assert code == 0 and out == ["ok"]


def test_openai_compat_chat_never_reads_the_token(tmp_path, monkeypatch, no_token_read):
    env_ = make_env(tmp_path, monkeypatch)
    provider = Scripted([[TextDelta("ok")]])
    code, out, _err, _reader = _chat_openai(
        _config(env_), ["hello"], factory=lambda cfg, environ: provider
    )
    assert code == 0 and out == ["ok"]


def test_eval_never_reads_the_token(tmp_path, monkeypatch, no_token_read):
    _eval_config(make_env(tmp_path, monkeypatch))
    code, _out, err = _eval(provider=_provider())
    assert code == 0, err


def test_tui_openai_compat_never_reads_the_token(tmp_path, monkeypatch, no_token_read):
    from ostack_agent.tui import run as tui_run

    env_ = make_env(tmp_path, monkeypatch)
    calls: List[Dict[str, Any]] = []

    def app_runner(controller: Any, status: Any, **_kw: Any) -> int:
        calls.append({"status": status()})
        return 0

    code = tui_run.run_tui(
        _config(env_),
        err=lambda text: None,
        preflight=_user_preflight(),
        environ={"OSTACK_TEST_LLM_KEY": "sk-test-SECRET-4d9e2a7b"},
        provider_factory=lambda cfg, environ: Scripted([]),
        app_runner=app_runner,
    )
    assert code == 0 and len(calls) == 1
