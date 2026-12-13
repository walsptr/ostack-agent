"""Tests for ``ostack-agent login`` / ``logout`` (M5.2 item 13a).

Every test uses a temporary home installed as the passwd home of the token
store; the real ``~/.config`` is never touched (``tests/conftest.py``). No
config file exists, every config reader and every way to start a process
fails hard: login/logout need neither. The token is a fake planted value
that must never appear in any output.
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, provider_token

runner = CliRunner()

TOKEN = "planted-fake-token-0123456789_ABC"  # noqa: S105 - fake value


def _fail_hard(*args, **kwargs):
    pytest.fail("login/logout reached a config, provider or process path", pytrace=False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(h))
    # Point HOME/XDG elsewhere: the store must not follow them.
    monkeypatch.setenv("HOME", str(tmp_path / "env-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing-config.yaml"))
    monkeypatch.chdir(tmp_path)
    for name in ("load_config", "launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, name, _fail_hard)
    for name in ("agent_loop_config", "claude_code_config", "claude_popen"):
        monkeypatch.setattr(agent_app, name, _fail_hard)
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _fail_hard)
    for name in ("system", "fork", "posix_spawn", "posix_spawnp", "execv", "execve", "execvp"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _fail_hard)
    # Default: not a terminal; getpass must not be used then.
    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: False)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: False)
    # The one-step flow is never reached by these paste-flow tests.
    monkeypatch.setattr(agent_cli, "find_claude", _fail_hard)
    monkeypatch.setattr(agent_cli, "claude_auth_login", _fail_hard)
    monkeypatch.setattr(agent_cli, "read_hidden", _fail_hard)
    return h


def _token_file(home):
    return Path(home) / ".config" / "ostack-agent" / "provider-token"


def _no_token_in(result):
    assert TOKEN not in result.stdout
    assert TOKEN not in result.stderr
    assert TOKEN not in result.output


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


# --------------------------------------------------------------------------
# login
# --------------------------------------------------------------------------


def test_login_from_stdin_line(home, tmp_path):
    result = runner.invoke(agent_cli.app, ["login"], input=TOKEN + "\n")
    assert result.exit_code == 0, result.output
    assert result.stdout == "ostack-agent: login saved\n"
    assert result.stderr == ""
    _no_token_in(result)
    path = _token_file(home)
    assert path.read_text() == TOKEN + "\n"
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    assert not (tmp_path / "env-home").exists() and not (tmp_path / "xdg").exists()


def test_login_stdin_without_newline_and_crlf(home):
    assert runner.invoke(agent_cli.app, ["login"], input=TOKEN).exit_code == 0
    assert provider_token.load_token(str(home)) == TOKEN
    assert runner.invoke(agent_cli.app, ["login"], input=TOKEN + "\r\n").exit_code == 0
    assert provider_token.load_token(str(home)) == TOKEN


def test_login_reads_only_one_line(home):
    result = runner.invoke(agent_cli.app, ["login"], input=TOKEN + "\nsecond-line-ignored\n")
    assert result.exit_code == 0
    assert provider_token.load_token(str(home)) == TOKEN


def test_login_tty_uses_getpass_and_prints_fixed_hint(home, monkeypatch):
    prompts = []

    def fake_getpass(prompt):
        prompts.append(prompt)
        return TOKEN

    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", fake_getpass)
    result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 0, result.output
    assert prompts == [agent_cli.LOGIN_PROMPT]
    assert result.stderr == agent_cli.LOGIN_HINT + "\n"
    assert "claude setup-token" in agent_cli.LOGIN_HINT
    assert result.stdout == agent_cli.LOGIN_SAVED + "\n"
    _no_token_in(result)
    assert provider_token.load_token(str(home)) == TOKEN


def test_read_hidden_default_is_getpass():
    import getpass

    assert agent_cli.read_hidden is getpass.getpass


@pytest.mark.parametrize("exc", [EOFError(), KeyboardInterrupt()])
def test_login_tty_cancel(home, monkeypatch, exc):
    def cancel(prompt):
        raise exc

    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", cancel)
    result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 1
    assert result.stderr.endswith(agent_cli.LOGIN_CANCELLED + "\n")
    assert result.stdout == ""
    assert _tree(home) == []


@pytest.mark.parametrize("text", ["", "\n", "   \n"])
def test_login_empty(home, text):
    result = runner.invoke(agent_cli.app, ["login"], input=text)
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_EMPTY + "\n"
    assert result.stdout == ""
    assert _tree(home) == []


@pytest.mark.parametrize(
    "text",
    [
        "short\n",
        "planted fake token 0123456789\n",
        "planted-fake-token-0123456789;rm\n",
        "planted-fake-token-0123456789\x1b[31m\n",
        "planted-fake-token-0123456789" + "x" * 1000 + "\n",
    ],
)
def test_login_invalid_token(home, text):
    result = runner.invoke(agent_cli.app, ["login"], input=text)
    assert result.exit_code == 1
    assert result.stderr == f"ostack-agent: {provider_token.ERR_INVALID}\n"
    assert result.stdout == ""
    assert "planted" not in result.output
    assert _tree(home) == []


def test_login_line_too_long(home):
    result = runner.invoke(agent_cli.app, ["login"], input="a" * 5000 + "\n")
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_TOO_LONG + "\n"
    assert _tree(home) == []


def test_login_line_of_exactly_4096_bytes_reaches_validation(home):
    result = runner.invoke(agent_cli.app, ["login"], input="a" * 4096 + "\n")
    assert result.exit_code == 1
    assert result.stderr == f"ostack-agent: {provider_token.ERR_INVALID}\n"


def test_login_write_failure(home):
    app_dir = Path(home) / ".config" / "ostack-agent"
    app_dir.mkdir(parents=True)
    os.chmod(app_dir, 0o777)  # noqa: S103 - the unsafe directory under test
    try:
        result = runner.invoke(agent_cli.app, ["login"], input=TOKEN + "\n")
    finally:
        os.chmod(app_dir, 0o700)
    assert result.exit_code == 1
    assert result.stderr == f"ostack-agent: {provider_token.ERR_DIR}\n"
    assert result.stdout == ""
    _no_token_in(result)
    assert list(app_dir.iterdir()) == []


def test_login_overwrites_previous_token(home):
    assert (
        runner.invoke(agent_cli.app, ["login"], input="old-fake-token-0123456789\n").exit_code == 0
    )
    result = runner.invoke(agent_cli.app, ["login"], input=TOKEN + "\n")
    assert result.exit_code == 0
    assert provider_token.load_token(str(home)) == TOKEN


# --------------------------------------------------------------------------
# logout
# --------------------------------------------------------------------------


def test_logout_removes_token(home):
    provider_token.save_token(TOKEN, str(home))
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 0
    assert result.stdout == "ostack-agent: logged out\n"
    assert result.stderr == ""
    assert not _token_file(home).exists()


def test_logout_without_token(home):
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 0
    assert result.stdout == "ostack-agent: not logged in\n"
    assert _tree(home) == []


def test_logout_failure(home):
    _token_file(home).mkdir(parents=True)
    result = runner.invoke(agent_cli.app, ["logout"])
    assert result.exit_code == 1
    assert result.stderr == f"ostack-agent: {provider_token.ERR_REMOVE}\n"
    assert result.stdout == ""


def test_logout_ignores_stdin(home):
    provider_token.save_token(TOKEN, str(home))
    result = runner.invoke(agent_cli.app, ["logout"], input="anything\n")
    assert result.exit_code == 0
    assert TOKEN not in result.output


# --------------------------------------------------------------------------
# nesting guard, usage
# --------------------------------------------------------------------------


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
@pytest.mark.parametrize("args", [["login"], ["logout"]])
def test_nesting_guard_first(home, monkeypatch, marker, args):
    if args == ["logout"]:
        provider_token.save_token(TOKEN, str(home))
    before = _tree(home)
    monkeypatch.setenv(marker, "1")
    monkeypatch.setattr(agent_cli, "stdin_isatty", _fail_hard)
    result = runner.invoke(agent_cli.app, args, input=TOKEN + "\n")
    assert result.exit_code == 1
    assert result.stderr.startswith("ostack-agent: ") and result.stderr.count("\n") == 1
    assert result.stdout == ""
    _no_token_in(result)
    assert _tree(home) == before


class _NoRead:
    """stdin that fails the test when read."""

    def __getattr__(self, name):
        pytest.fail("stdin was read", pytrace=False)


@pytest.mark.parametrize(
    "extra",
    [
        ["extra"],
        [TOKEN],
        ["--", TOKEN],
        [f"--token={TOKEN}"],
        ["-t", TOKEN],
        [TOKEN, "second", TOKEN],
        ["--help-not", TOKEN],
    ],
)
@pytest.mark.parametrize("tty", [False, True])
def test_login_arguments_refused_without_echo(home, monkeypatch, extra, tty):
    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: tty)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: tty)
    monkeypatch.setattr(agent_cli, "_read_token_line", _fail_hard)
    monkeypatch.setattr(agent_cli.sys, "stdin", _NoRead())
    result = runner.invoke(agent_cli.app, ["login", *extra])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == agent_cli.LOGIN_NO_ARGUMENTS + "\n"
    _no_token_in(result)
    assert _tree(home) == []


# --------------------------------------------------------------------------
# login --manual (M5.5 R4-a1): the same paste flow, byte for byte
# --------------------------------------------------------------------------


@pytest.mark.parametrize("stdin_text", [TOKEN + "\n", TOKEN + "\r\n", "\n", "bad token\n"])
def test_login_manual_from_stdin_is_the_same_flow(home, stdin_text):
    plain = runner.invoke(agent_cli.app, ["login"], input=stdin_text)
    tree_plain = _tree(home)
    provider_token.remove_token(str(home))
    manual = runner.invoke(agent_cli.app, ["login", "--manual"], input=stdin_text)
    assert (manual.exit_code, manual.stdout, manual.stderr) == (
        plain.exit_code,
        plain.stdout,
        plain.stderr,
    )
    assert _tree(home) == tree_plain
    _no_token_in(manual)


def test_login_manual_from_stdin_saves(home):
    result = runner.invoke(agent_cli.app, ["login", "--manual"], input=TOKEN + "\n")
    assert result.exit_code == 0, result.output
    assert result.stdout == agent_cli.LOGIN_SAVED + "\n"
    assert result.stderr == ""
    assert provider_token.load_token(str(home)) == TOKEN


def test_login_manual_tty_uses_getpass_and_the_same_hint(home, monkeypatch):
    prompts = []

    def fake_getpass(prompt):
        prompts.append(prompt)
        return TOKEN

    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", fake_getpass)
    result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 0, result.output
    assert prompts == [agent_cli.LOGIN_PROMPT]
    assert result.stderr == agent_cli.LOGIN_HINT + "\n"
    assert result.stdout == agent_cli.LOGIN_SAVED + "\n"
    _no_token_in(result)


@pytest.mark.parametrize("exc", [EOFError, KeyboardInterrupt])
def test_login_manual_cancel(home, monkeypatch, exc):
    def cancel(prompt):
        raise exc()

    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", cancel)
    result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_HINT + "\n" + agent_cli.LOGIN_CANCELLED + "\n"
    assert _tree(home) == []


@pytest.mark.parametrize(
    "extra",
    [
        ["--manual", "--manual"],
        ["--manual", TOKEN],
        [TOKEN, "--manual"],
        ["--manual", f"--token={TOKEN}"],
        [f"--manual={TOKEN}"],
        ["--manual="],
        ["-m"],
        ["--MANUAL"],
        ["manual"],
        ["--", "--manual", TOKEN],
    ],
)
@pytest.mark.parametrize("tty", [False, True])
def test_login_manual_with_other_arguments_refused_without_echo(home, monkeypatch, extra, tty):
    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: tty)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: tty)
    monkeypatch.setattr(agent_cli, "_read_token_line", _fail_hard)
    monkeypatch.setattr(agent_cli.sys, "stdin", _NoRead())
    result = runner.invoke(agent_cli.app, ["login", *extra])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == agent_cli.LOGIN_NO_ARGUMENTS + "\n"
    _no_token_in(result)
    assert _tree(home) == []


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
def test_login_manual_nesting_guard(home, monkeypatch, marker):
    monkeypatch.setenv(marker, "1")
    monkeypatch.setattr(agent_cli, "stdin_isatty", _fail_hard)
    result = runner.invoke(agent_cli.app, ["login", "--manual"], input=TOKEN + "\n")
    assert result.exit_code == 1
    assert result.stdout == ""
    _no_token_in(result)
    assert _tree(home) == []


def test_login_help_mentions_manual(home):
    result = runner.invoke(agent_cli.app, ["login", "--help"])
    assert result.exit_code == 0
    assert "--manual" in result.stdout
    flat = " ".join(result.stdout.split())
    assert "claude auth login" in flat
    assert "claude setup-token" in flat
    assert _tree(home) == []


@pytest.mark.parametrize("extra", [["extra"], [TOKEN], [f"--x={TOKEN}"]])
def test_logout_arguments_refused_without_echo(home, extra):
    provider_token.save_token(TOKEN, str(home))
    before = _tree(home)
    result = runner.invoke(agent_cli.app, ["logout", *extra])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == agent_cli.LOGOUT_NO_ARGUMENTS + "\n"
    _no_token_in(result)
    assert _tree(home) == before


def test_login_without_arguments_after_double_dash_still_reads(home):
    result = runner.invoke(agent_cli.app, ["login", "--"], input=TOKEN + "\n")
    assert result.exit_code == 0
    assert provider_token.load_token(str(home)) == TOKEN


# --------------------------------------------------------------------------
# getpass falling back to echoed input
# --------------------------------------------------------------------------


def test_getpass_warning_is_a_read_failure(home, monkeypatch):
    import getpass
    import warnings

    filters_before = list(warnings.filters)
    reached = []

    def echoing_getpass(prompt):
        # What getpass does when it cannot turn echo off: warn, then read
        # with echo. The warning must stop it before anything is read.
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning, 2)
        reached.append(prompt)
        return TOKEN

    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", echoing_getpass)
    result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_HINT + "\n" + agent_cli.LOGIN_READ_FAILED + "\n"
    assert result.stdout == ""
    assert reached == []
    _no_token_in(result)
    assert _tree(home) == []
    # The filter was changed only for the call.
    assert warnings.filters == filters_before


def test_other_warnings_do_not_fail_login(home, monkeypatch):
    import warnings

    def noisy_getpass(prompt):
        warnings.warn("unrelated", RuntimeWarning, 2)
        return TOKEN

    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", noisy_getpass)
    with pytest.warns(RuntimeWarning):
        result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 0, result.output
    assert provider_token.load_token(str(home)) == TOKEN


def test_login_help_does_not_read_or_write(home):
    for args in (["login", "--help"], ["logout", "--help"]):
        result = runner.invoke(agent_cli.app, args)
        assert result.exit_code == 0
        assert "token" in result.stdout
    assert _tree(home) == []
