"""Tests for ``ostack-agent status`` and unknown top-level commands (M5.2 item 13c).

Every test uses a temporary home installed as the passwd home of the token
store (the real ``~/.config`` is never touched, ``tests/conftest.py``) and
a temporary ``config.yaml``. Every way to start a process fails hard. The
token and the provider key are fake planted values that must never appear
in any output.
"""

import os
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, provider_token

runner = CliRunner()

TOKEN = "planted-fake-token-0123456789_ABC"  # noqa: S105 - fake value
KEY = "planted-fake-api-key-9876543210"
BASE_URL = "https://llm.example.test/v1"
KEY_ENV = "OSTACK_LLM_API_KEY"

CLAUDE_CFG = "platform: rhosp\nagent:\n  provider: claude-code\n"
CLAUDE_MODEL_CFG = "platform: rhosp\nagent:\n  provider: claude-code\n  model: claude-sonnet-x\n"
OPENAI_CFG = (
    "platform: rhosp\n"
    "agent:\n"
    "  provider: openai-compat\n"
    f"  base_url: {BASE_URL}\n"
    "  model: test-model-1\n"
    f"  api_key_env: {KEY_ENV}\n"
)
NO_AGENT_CFG = "platform: rhosp\n"


def _fail_hard(*args, **kwargs):
    pytest.fail("status reached a launch, provider or process path", pytrace=False)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A temporary home (token store) and config path; processes fail hard."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(home))
    monkeypatch.setenv("HOME", str(tmp_path / "env-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.delenv(KEY_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    for name in ("launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, name, _fail_hard)
    for name in ("agent_loop_config", "claude_code_config", "claude_popen", "load_provider_token"):
        monkeypatch.setattr(agent_app, name, _fail_hard)
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _fail_hard)
    for name in ("system", "fork", "posix_spawn", "posix_spawnp", "execv", "execve", "execvp"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _fail_hard)
    return tmp_path


def _config(root, text):
    (Path(root) / "config.yaml").write_text(text, encoding="utf-8")


def _store_token(root):
    provider_token.save_token(TOKEN, home=str(Path(root) / "home"))


def _plant_unusable_token(root):
    app_dir = Path(root) / "home" / ".config" / "ostack-agent"
    app_dir.mkdir(parents=True, mode=0o700)
    path = app_dir / "provider-token"
    path.write_text(TOKEN + "\n")
    os.chmod(path, 0o644)  # group/other bits: load_token refuses it


def _tree(root):
    return sorted((str(p.relative_to(root)), p.stat().st_mtime_ns) for p in Path(root).rglob("*"))


def _no_secret_in(result):
    for secret in (TOKEN, KEY, BASE_URL, "llm.example.test"):
        assert secret not in result.stdout
        assert secret not in result.stderr
        assert secret not in result.output


def _lines_ok(result):
    for line in result.stdout.splitlines():
        assert line.isascii() and line.isprintable()
        assert len(line) <= agent_app.MAX_LINE_CHARS


def _status(env_root, extra_env=None):
    before = _tree(env_root)
    result = runner.invoke(agent_cli.app, ["status"], env=extra_env)
    assert _tree(env_root) == before  # nothing written, nothing touched
    _no_secret_in(result)
    _lines_ok(result)
    assert result.stderr == ""
    return result


# --------------------------------------------------------------------------
# status: output per provider and login state
# --------------------------------------------------------------------------


def test_claude_code_without_model_not_logged_in(env):
    _config(env, CLAUDE_CFG)
    result = _status(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "provider: claude-code",
        "model: chosen by the Claude CLI",
        "login: not logged in (run 'ostack-agent login')",
    ]


def test_claude_code_with_model_logged_in(env):
    _config(env, CLAUDE_MODEL_CFG)
    _store_token(env)
    result = _status(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "provider: claude-code",
        "model: claude-sonnet-x",
        "login: logged in",
    ]


def test_openai_compat_key_set_shows_only_the_name(env):
    _config(env, OPENAI_CFG)
    _store_token(env)
    result = _status(env, {KEY_ENV: KEY})
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "provider: openai-compat",
        "model: test-model-1",
        f"api_key_env: {KEY_ENV} (set)",
        "login: logged in",
    ]


@pytest.mark.parametrize("value", [None, ""])
def test_openai_compat_key_not_set(env, value):
    _config(env, OPENAI_CFG)
    result = _status(env, {KEY_ENV: value})
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "provider: openai-compat",
        "model: test-model-1",
        f"api_key_env: {KEY_ENV} (not set)",
        "login: not logged in (run 'ostack-agent login')",
    ]


def test_openai_compat_without_api_key_env(env):
    _config(env, OPENAI_CFG.replace(f"  api_key_env: {KEY_ENV}\n", ""))
    result = _status(env)
    assert result.exit_code == 0
    assert "api_key_env: - (not configured)" in result.stdout.splitlines()


def test_no_agent_section(env):
    _config(env, NO_AGENT_CFG)
    result = _status(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "provider: - (no agent section in config.yaml)",
        "login: not logged in (run 'ostack-agent login')",
    ]


def test_no_config_file_is_no_agent_section(env, monkeypatch):
    monkeypatch.delenv("OSTACK_CONFIG")
    result = _status(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[0] == agent_cli.STATUS_NO_AGENT


def test_missing_explicit_config_is_unusable_without_path(env):
    # $OSTACK_CONFIG points to a missing file: the error text (with the path) is not shown.
    result = _status(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[0] == agent_cli.STATUS_CONFIG_UNUSABLE
    assert "missing" not in result.stdout and str(env) not in result.stdout


@pytest.mark.parametrize(
    "text",
    [
        # A key pasted into the config: refused by the loader, never shown.
        f"agent:\n  provider: openai-compat\n  base_url: {BASE_URL}\n"
        f"  model: m\n  api_key: {KEY}\n",
        f"agent:\n  provider: openai-compat\n  base_url: {BASE_URL}?k={KEY}\n  model: m\n",
        f"platform: [unclosed {TOKEN}\n",
        "agent:\n  provider: claude-code\n  base_url: " + BASE_URL + "\n",
    ],
)
def test_config_error_is_one_fixed_line_and_login_still_shown(env, text):
    _config(env, text)
    _store_token(env)
    result = _status(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines() == [
        agent_cli.STATUS_CONFIG_UNUSABLE,
        "login: logged in",
    ]
    assert str(env) not in result.output


def test_unusable_token_exits_1(env):
    _config(env, CLAUDE_CFG)
    _plant_unusable_token(env)
    result = _status(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines() == [
        "provider: claude-code",
        "model: chosen by the Claude CLI",
        "login: stored token unusable (run 'ostack-agent logout' and 'ostack-agent login')",
    ]


def test_no_home_is_unusable_token(env, monkeypatch):
    _config(env, CLAUDE_CFG)

    def no_home():
        raise KeyError("uid")

    monkeypatch.setattr(provider_token, "passwd_home", no_home)
    result = _status(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[-1] == agent_cli.STATUS_TOKEN_UNUSABLE


def test_config_error_and_unusable_token(env):
    _config(env, "agent: [\n")
    _plant_unusable_token(env)
    result = _status(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines() == [
        agent_cli.STATUS_CONFIG_UNUSABLE,
        agent_cli.STATUS_TOKEN_UNUSABLE,
    ]


def test_paths_are_never_printed(env):
    _config(env, CLAUDE_CFG)
    _store_token(env)
    result = _status(env)
    for text in (str(env), "provider-token", ".config", "config.yaml\n"):
        assert text not in result.stdout


def test_token_state_read_through_load_token(env, monkeypatch):
    _config(env, CLAUDE_CFG)
    calls = []

    def fake_load(home=None):
        calls.append(home)
        return TOKEN

    monkeypatch.setattr(provider_token, "load_token", fake_load)
    result = _status(env)
    assert calls == [None]
    assert result.stdout.splitlines()[-1] == "login: logged in"


def test_status_lines_scrub_secrets_and_cap(monkeypatch):
    # A line that would carry the key (defence in depth) is scrubbed and capped.
    monkeypatch.setattr(agent_cli, "STATUS_PROVIDER", "provider: {provider} " + KEY + "x" * 500)
    monkeypatch.setattr(provider_token, "load_token", lambda home=None: None)
    from ostack_agent.config import AgentConfig, Config

    cfg = Config(
        agent=AgentConfig(
            provider="openai-compat", model="m1", base_url=BASE_URL, api_key_env=KEY_ENV
        )
    )
    monkeypatch.setattr(agent_cli, "load_config", lambda: cfg)
    code, lines = agent_cli.status_lines({KEY_ENV: KEY})
    assert code == 0
    assert all(KEY not in line and len(line) <= agent_app.MAX_LINE_CHARS for line in lines)


# --------------------------------------------------------------------------
# status: nesting guard and refused arguments, before any read
# --------------------------------------------------------------------------


@pytest.mark.parametrize("var", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
def test_nested_session_exits_1_before_reading(env, monkeypatch, var):
    monkeypatch.setattr(agent_cli, "load_config", _fail_hard)
    monkeypatch.setattr(provider_token, "load_token", _fail_hard)
    monkeypatch.setattr(provider_token, "passwd_home", _fail_hard)
    result = runner.invoke(agent_cli.app, ["status"], env={var: "1"})
    assert result.exit_code == 1
    assert result.stdout == ""


@pytest.mark.parametrize(
    "args",
    [
        ["status", "X"],
        ["status", TOKEN],
        ["status", "--token", TOKEN],
        ["status", f"--token={TOKEN}"],
        ["status", "--", TOKEN],
        ["status", "-x"],
    ],
)
def test_status_arguments_refused_without_echo(env, monkeypatch, args):
    monkeypatch.setattr(agent_cli, "load_config", _fail_hard)
    monkeypatch.setattr(provider_token, "load_token", _fail_hard)
    monkeypatch.setattr(provider_token, "passwd_home", _fail_hard)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == agent_cli.STATUS_NO_ARGUMENTS + "\n"
    _no_secret_in(result)


def test_status_help(env):
    result = runner.invoke(agent_cli.app, ["status", "--help"])
    assert result.exit_code == 0
    assert "login state" in " ".join(result.stdout.split())


# --------------------------------------------------------------------------
# unknown top-level commands and options: fixed line, never echoed
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [TOKEN],
        [TOKEN, "login"],
        [TOKEN, "status"],
        ["--bogus"],
        [f"--{TOKEN}"],
        [f"--bogus={TOKEN}"],
        ["-x"],
        [f"-{TOKEN}"],
        ["--bogus", TOKEN],
        ["logs"],
        ["statuss"],
        ["Login"],
    ],
)
def test_unknown_command_is_fixed_and_not_echoed(env, monkeypatch, args):
    monkeypatch.setattr(agent_cli, "load_config", _fail_hard)
    monkeypatch.setattr(cli, "load_config", _fail_hard)
    monkeypatch.setattr(provider_token, "load_token", _fail_hard)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == "ostack-agent: unknown command (see 'ostack-agent --help')\n"
    for arg in args:
        assert arg not in result.stderr
    assert "Did you mean" not in result.output


def test_unknown_command_text_is_fixed():
    assert agent_cli.UNKNOWN_COMMAND == "ostack-agent: unknown command (see 'ostack-agent --help')"
    assert agent_cli.UNKNOWN_COMMAND.isascii() and agent_cli.UNKNOWN_COMMAND.isprintable()


@pytest.mark.parametrize("args", [["--help"], ["--version"], ["status", "--help"]])
def test_help_and_version_still_work(env, args):
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0
    assert result.stderr == ""


# --------------------------------------------------------------------------
# no credential probe (M5.5 R4-e5c: only the chats run it)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("cfg", [CLAUDE_MODEL_CFG, OPENAI_CFG, NO_AGENT_CFG])
@pytest.mark.parametrize("args", [["status"], ["logout"], ["audit"], ["audit", "--json"]])
def test_status_logout_audit_never_probe_the_credential(env, monkeypatch, cfg, args):
    calls = []
    monkeypatch.setattr(agent_app, "credential_probe", lambda: calls.append(()) or "admin")
    monkeypatch.setattr(agent_app, "chat_credential_role", _fail_hard)
    _config(env, cfg)
    _store_token(env)
    result = runner.invoke(agent_cli.app, args, env={KEY_ENV: KEY})
    assert result.exit_code in (0, 1), result.output
    assert calls == []
    assert "credential:" not in result.output
