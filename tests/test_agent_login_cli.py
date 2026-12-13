"""Tests of ``ostack-agent login``/``logout``/``status`` with the Claude CLI's
own login (R5-1c).

On a terminal, ``login`` hands the terminal to ``claude auth login``
(hook ``agent_cli.claude_auth_login``) and then asks ``claude auth status``
(hook ``agent_cli.claude_logged_in``). These tests install recording fakes
of the hooks; :mod:`ostack_agent.claude_auth` itself is tested with a fake
``claude`` script in ``test_claude_auth.py``.
"""

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, claude_auth, cli, launcher, provider_token

runner = CliRunner()

TOKEN = "sk-ant-oat01-LEAKMARK0123456789abcdefABCDEF_-xyz"  # noqa: S105 - fake value
CLAUDE = "/opt/fake/bin/claude"


def _fail_hard(*args, **kwargs):
    pytest.fail("login reached a config, provider or forbidden path", pytrace=False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(h))
    monkeypatch.setattr(launcher, "_home_dir", lambda uid: str(h))
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing-config.yaml"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    monkeypatch.setenv("OS_PASSWORD", "OSPASSMARK")
    monkeypatch.chdir(tmp_path)
    for name in ("load_config", "launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, name, _fail_hard)
    for name in ("agent_loop_config", "claude_code_config", "claude_popen", "new_audit_log"):
        monkeypatch.setattr(agent_app, name, _fail_hard)
    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", _fail_hard)
    monkeypatch.setattr(agent_cli, "_read_token_line", _fail_hard)
    monkeypatch.setattr(agent_cli, "find_claude", lambda: CLAUDE)
    return h


class Fakes:
    def __init__(self, monkeypatch, result=0, state=True, logout_ok=True):
        self.calls = []
        self.result = result
        self.state = state
        self.logout_ok = logout_ok
        monkeypatch.setattr(agent_cli, "claude_auth_login", self.login)
        monkeypatch.setattr(agent_cli, "claude_logged_in", self.logged_in)
        monkeypatch.setattr(agent_cli, "claude_auth_logout", self.logout)

    def login(self, claude, env):
        self.calls.append(("login", claude, dict(env)))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result

    def logged_in(self, claude, env):
        self.calls.append(("status", claude, dict(env)))
        return self.state

    def logout(self, claude, env):
        self.calls.append(("logout", claude, dict(env)))
        return self.logout_ok


def _token_file(home):
    return Path(home) / ".config" / "ostack-agent" / "provider-token"


def _no_leak(result):
    for text in (result.stdout, result.stderr, result.output):
        assert "LEAKMARK" not in text and "OSPASSMARK" not in text


def test_login_hands_the_terminal_to_claude_auth_login(home, monkeypatch):
    fakes = Fakes(monkeypatch)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 0, result.output
    assert result.stdout == agent_cli.LOGIN_CLI_SAVED + "\n"
    assert result.stderr == agent_cli.LOGIN_START + "\n"
    assert [c[0] for c in fakes.calls] == ["login", "status"]
    for _, claude, env in fakes.calls:
        assert claude == CLAUDE
        assert "OS_PASSWORD" not in env
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
        assert env[launcher.SESSION_ENV_MARKER] == "1"
    assert not _token_file(home).exists()
    _no_leak(result)


def test_login_removes_an_older_pasted_token(home, monkeypatch):
    provider_token.save_token(TOKEN)
    Fakes(monkeypatch)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 0, result.output
    assert result.stderr == agent_cli.LOGIN_START + "\n" + agent_cli.LOGIN_TOKEN_REPLACED + "\n"
    assert not _token_file(home).exists()
    _no_leak(result)


@pytest.mark.parametrize(
    "result_value, state, message",
    [
        (0, False, "LOGIN_NOT_LOGGED_IN"),
        (0, None, "LOGIN_NOT_LOGGED_IN"),
        (1, False, "LOGIN_NOT_LOGGED_IN"),
        (1, True, "LOGIN_NOT_LOGGED_IN"),
        (-1, True, "LOGIN_NOT_LOGGED_IN"),
        (claude_auth.TIMED_OUT, True, "LOGIN_TIMED_OUT"),
        (claude_auth.CANCELLED, True, "LOGIN_CANCELLED"),
        (KeyboardInterrupt(), True, "LOGIN_CANCELLED"),
    ],
)
def test_login_failures(home, monkeypatch, result_value, state, message):
    provider_token.save_token(TOKEN)
    Fakes(monkeypatch, result=result_value, state=state)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == agent_cli.LOGIN_START + "\n" + getattr(agent_cli, message) + "\n"
    # Nothing changes on failure: the older token stays.
    assert _token_file(home).exists()
    _no_leak(result)


def test_login_without_claude(home, monkeypatch):
    fakes = Fakes(monkeypatch)
    monkeypatch.setattr(agent_cli, "find_claude", lambda: "relative/claude")
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_NO_CLAUDE + "\n"
    assert fakes.calls == []


def test_login_messages_are_fixed_and_name_the_manual_flow():
    for message in (
        agent_cli.LOGIN_NO_CLAUDE,
        agent_cli.LOGIN_TIMED_OUT,
        agent_cli.LOGIN_NOT_LOGGED_IN,
    ):
        assert message.startswith("ostack-agent: login: ")
        assert "ostack-agent login --manual" in message


def test_manual_and_pipe_never_start_claude(home, monkeypatch):
    fakes = Fakes(monkeypatch)
    monkeypatch.setattr(agent_cli, "read_hidden", lambda prompt: TOKEN)
    result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 0, result.output
    assert fakes.calls == []
    assert _token_file(home).read_text() == TOKEN + "\n"
    _no_leak(result)


def test_logout_removes_token_and_logs_the_cli_out(home, monkeypatch):
    provider_token.save_token(TOKEN)
    fakes = Fakes(monkeypatch)
    monkeypatch.setattr(agent_cli, "cli_login_present", lambda: True)
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 0, result.output
    assert result.stdout == agent_cli.LOGGED_OUT + "\n"
    assert [c[0] for c in fakes.calls] == ["logout"]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in fakes.calls[0][2]
    assert not _token_file(home).exists()


def test_logout_cli_only(home, monkeypatch):
    fakes = Fakes(monkeypatch)
    monkeypatch.setattr(agent_cli, "cli_login_present", lambda: True)
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 0
    assert result.stdout == agent_cli.LOGGED_OUT + "\n"
    assert [c[0] for c in fakes.calls] == ["logout"]


def test_logout_nothing_to_do_runs_no_process(home, monkeypatch):
    fakes = Fakes(monkeypatch)
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 0
    assert result.stdout == agent_cli.NOT_LOGGED_IN + "\n"
    assert fakes.calls == []


def test_logout_cli_failure(home, monkeypatch):
    Fakes(monkeypatch, logout_ok=False)
    monkeypatch.setattr(agent_cli, "cli_login_present", lambda: True)
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGOUT_CLI_FAILED + "\n"


def test_status_shows_the_cli_login(home, monkeypatch):
    monkeypatch.setattr(agent_cli, "cli_login_present", lambda: True)
    code, lines = agent_cli.status_lines(os.environ)
    assert agent_cli.STATUS_LOGGED_IN_CLI in lines
    provider_token.save_token(TOKEN)
    code, lines = agent_cli.status_lines(os.environ)
    assert agent_cli.STATUS_LOGGED_IN in lines


def test_cli_login_present_uses_lstat_of_the_passwd_home(home, monkeypatch):
    assert agent_cli._cli_login_present() is False
    target = home / ".claude"
    target.mkdir()
    (target / ".credentials.json").write_text("{}")
    assert agent_cli._cli_login_present() is True
    (target / ".credentials.json").unlink()
    (target / ".credentials.json").symlink_to(home / "elsewhere")
    assert agent_cli._cli_login_present() is False
