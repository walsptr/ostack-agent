"""Tests of the one-step ``ostack-agent login`` (M5.5 R4-a3).

With stdin and stderr on a terminal and no argument, ``login`` runs
``claude setup-token`` through :func:`ostack_agent.setup_token_runner.run_setup_token`
(hook ``agent_cli.setup_token_run``). Most tests install a fake runner; the
fake-claude tests install the real runner and a fake ``claude`` script in a
temporary passwd home (``~/.local/bin/claude``, found by the shared
``launcher.find_claude``). The planted token must never appear in any
output, argv, environment or file other than the provider token file.
"""

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, launcher, provider_token, setup_token_runner
from ostack_agent.setup_token_runner import SetupTokenResult

runner = CliRunner()

TOKEN = "sk-ant-oat01-LEAKMARK0123456789abcdefABCDEF_-xyz"  # noqa: S105 - fake value
URL = "https://claude.ai/oauth/authorize?code=true&client_id=fake-id&state=STATEMARK"
CODE = "CODEMARK-abc123#state-XYZ"
LEAKS = ("LEAKMARK", "CODEMARK", "sk-ant-")
REAL_READ_TOKEN_LINE = agent_cli._read_token_line

FAKE_CLAUDE = r"""#!{python}
import json, os, sys

TOKEN = {token!r}
URL = {url!r}
CODE = {code!r}
RECORD = {record!r}
ESC = "\x1b"
mode = os.environ.get("FAKE_MODE", "ok")

with open(RECORD, "w") as f:
    json.dump({{"argv": sys.argv, "env": dict(os.environ)}}, f)


def out(text):
    sys.stdout.write(text)
    sys.stdout.flush()


out(ESC + "[2J" + ESC + "[1mNOISEMARK Browser didn't open? Use the url below:" + ESC + "[0m\n")
out(URL + "\n\nPaste code here if prompted > ")
line = sys.stdin.readline().rstrip("\n").rstrip("\r")
if mode == "ok" and line == CODE and sys.argv[1:] == ["setup-token"]:
    out("\nNOISEMARK Long-lived token:\n\n" + TOKEN + "\n\nStore it safely.\n")
    sys.exit(0)
out("\nNOISEMARK error\n")
sys.exit(3)
"""


def _fail_hard(*args, **kwargs):
    pytest.fail("login reached a config, provider or forbidden path", pytrace=False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(h))
    monkeypatch.setattr(launcher, "_home_dir", lambda uid: str(h))
    monkeypatch.setenv("HOME", str(tmp_path / "env-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing-config.yaml"))
    monkeypatch.chdir(tmp_path)
    for name in ("load_config", "launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, name, _fail_hard)
    for name in ("agent_loop_config", "claude_code_config", "claude_popen", "new_audit_log"):
        monkeypatch.setattr(agent_app, name, _fail_hard)
    monkeypatch.setattr(agent_cli, "load_config", _fail_hard, raising=False)
    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: True)
    monkeypatch.setattr(agent_cli, "read_hidden", _fail_hard)
    monkeypatch.setattr(agent_cli, "_read_token_line", _fail_hard)
    return h


def _token_file(home):
    return Path(home) / ".config" / "ostack-agent" / "provider-token"


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


def _no_leak(result):
    for text in (result.stdout, result.stderr, result.output):
        for mark in LEAKS:
            assert mark not in text


class FakeRun:
    """Records the call; calls on_url and read_code like the real runner."""

    def __init__(self, outcome, token=None, call_url=True, call_code=True):
        self.outcome = outcome
        self.token = token
        self.call_url = call_url
        self.call_code = call_code
        self.calls = []
        self.code = None

    def __call__(self, claude_path, env, on_url, read_code, **kwargs):
        self.calls.append((claude_path, dict(env), kwargs))
        if self.call_url:
            on_url(URL)
        if self.call_code:
            try:
                self.code = read_code()
            except KeyboardInterrupt:
                return SetupTokenResult(setup_token_runner.CANCELLED)
            except Exception:
                return SetupTokenResult(setup_token_runner.FAILED)
        return SetupTokenResult(self.outcome, self.token)


def _install(monkeypatch, fake, claude="/opt/fake/bin/claude", code=CODE):
    monkeypatch.setattr(agent_cli, "find_claude", lambda: claude)
    monkeypatch.setattr(agent_cli, "setup_token_run", fake)
    prompts = []

    def read_hidden(prompt):
        prompts.append(prompt)
        return code

    monkeypatch.setattr(agent_cli, "read_hidden", read_hidden)
    return prompts


URL_LINES = agent_cli.LOGIN_OPEN_URL + "\n" + URL + "\n"
# After a code was read: the fixed "finishing sign-in" line (R5-1b).
CODE_LINES = URL_LINES + agent_cli.LOGIN_FINISHING + "\n"


# --------------------------------------------------------------------------
# fake runner: wiring and outcome mapping
# --------------------------------------------------------------------------


def test_ok_saves_token(home, monkeypatch):
    monkeypatch.setenv("OS_PASSWORD", "OSPASSMARK")
    fake = FakeRun(setup_token_runner.OK, TOKEN)
    prompts = _install(monkeypatch, fake)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 0, result.output
    assert result.stdout == agent_cli.LOGIN_SAVED + "\n"
    assert result.stderr == CODE_LINES
    _no_leak(result)
    assert prompts == [agent_cli.LOGIN_CODE_PROMPT]
    assert fake.code == CODE
    [(path, env, kwargs)] = fake.calls
    assert path == "/opt/fake/bin/claude"
    assert kwargs == {"timeout_s": 600.0}
    assert "OS_PASSWORD" not in env
    assert env[launcher.SESSION_ENV_MARKER] == "1"
    assert env == launcher.launch_env(os.environ)
    path = _token_file(home)
    assert path.read_text() == TOKEN + "\n"
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600


def test_code_is_stripped(home, monkeypatch):
    fake = FakeRun(setup_token_runner.OK, TOKEN)
    _install(monkeypatch, fake, code="  " + CODE + "  ")
    assert runner.invoke(agent_cli.app, ["login"]).exit_code == 0
    assert fake.code == CODE


@pytest.mark.parametrize(
    "outcome",
    [
        setup_token_runner.INVALID_CODE,
        setup_token_runner.CODE_REFUSED,
        setup_token_runner.TIMEOUT,
        setup_token_runner.NO_URL,
        setup_token_runner.NO_TOKEN,
        setup_token_runner.FAILED,
        setup_token_runner.TOO_MUCH_OUTPUT,
    ],
)
def test_non_ok_outcomes(home, monkeypatch, outcome):
    call = outcome != setup_token_runner.NO_URL
    fake = FakeRun(outcome, call_url=call, call_code=call)
    _install(monkeypatch, fake)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stdout == ""
    message = agent_cli.LOGIN_OUTCOME_MESSAGES[outcome]
    assert result.stderr == (CODE_LINES if call else "") + message + "\n"
    assert "ostack-agent login" in message
    assert message.startswith("ostack-agent: login: ")
    _no_leak(result)
    assert _tree(home) == []


def test_every_non_ok_outcome_has_a_distinct_fixed_message():
    expected = setup_token_runner.OUTCOMES - {setup_token_runner.OK, setup_token_runner.CANCELLED}
    assert set(agent_cli.LOGIN_OUTCOME_MESSAGES) == expected
    messages = list(agent_cli.LOGIN_OUTCOME_MESSAGES.values())
    assert len(set(messages)) == len(messages)
    assert "timed out" in agent_cli.LOGIN_OUTCOME_MESSAGES[setup_token_runner.TIMEOUT]
    refused = agent_cli.LOGIN_OUTCOME_MESSAGES[setup_token_runner.CODE_REFUSED]
    assert "did not accept the authorization code" in refused


def test_cancelled_outcome(home, monkeypatch):
    _install(monkeypatch, FakeRun(setup_token_runner.CANCELLED, call_code=False))
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == URL_LINES + agent_cli.LOGIN_CANCELLED + "\n"
    assert _tree(home) == []


class _OddResult:
    outcome = "weird"
    token = TOKEN


def test_unknown_outcome_is_failed(home, monkeypatch):
    _install(monkeypatch, lambda *args, **kwargs: _OddResult())
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == (agent_cli.LOGIN_OUTCOME_MESSAGES[setup_token_runner.FAILED] + "\n")


def test_ctrl_c_while_reading_code(home, monkeypatch):
    fake = FakeRun(setup_token_runner.OK, TOKEN)
    _install(monkeypatch, fake)

    def interrupt(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr(agent_cli, "read_hidden", interrupt)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == URL_LINES + agent_cli.LOGIN_CANCELLED + "\n"
    assert _tree(home) == []


def test_ctrl_c_escaping_the_runner(home, monkeypatch):
    def run(*args, **kwargs):
        raise KeyboardInterrupt

    _install(monkeypatch, run)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_CANCELLED + "\n"


def test_eof_while_reading_code_is_cancelled(home, monkeypatch):
    _install(monkeypatch, FakeRun(setup_token_runner.OK, TOKEN))

    def eof(prompt):
        raise EOFError

    monkeypatch.setattr(agent_cli, "read_hidden", eof)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == URL_LINES + agent_cli.LOGIN_CANCELLED + "\n"


def test_echoing_getpass_fallback_is_a_read_failure(home, monkeypatch):
    import getpass
    import warnings

    reached = []

    def echoing(prompt):
        warnings.warn("Can not control echo on the terminal.", getpass.GetPassWarning, 2)
        reached.append(prompt)
        return CODE

    _install(monkeypatch, FakeRun(setup_token_runner.OK, TOKEN))
    monkeypatch.setattr(agent_cli, "read_hidden", echoing)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == URL_LINES + agent_cli.LOGIN_READ_FAILED + "\n"
    assert reached == []
    assert _tree(home) == []


@pytest.mark.parametrize("exc", [TypeError("env must map str to str"), ValueError("x")])
def test_runner_argument_errors(home, monkeypatch, exc):
    def run(*args, **kwargs):
        raise exc

    _install(monkeypatch, run)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_RUN_ERROR + "\n"
    assert "--manual" in agent_cli.LOGIN_RUN_ERROR


def test_save_error(home, monkeypatch):
    _install(monkeypatch, FakeRun(setup_token_runner.OK, TOKEN))
    app_dir = Path(home) / ".config" / "ostack-agent"
    app_dir.mkdir(parents=True)
    os.chmod(app_dir, 0o777)  # noqa: S103 - the unsafe directory under test
    try:
        result = runner.invoke(agent_cli.app, ["login"])
    finally:
        os.chmod(app_dir, 0o700)
    assert result.exit_code == 1
    assert result.stderr == CODE_LINES + f"ostack-agent: {provider_token.ERR_DIR}\n"
    _no_leak(result)
    assert list(app_dir.iterdir()) == []


@pytest.mark.parametrize(
    "finder_error", [launcher.LaunchError("claude CLI /secret/path not found"), OSError("x")]
)
def test_claude_not_found(home, monkeypatch, finder_error):
    def finder():
        raise finder_error

    monkeypatch.setattr(agent_cli, "find_claude", finder)
    monkeypatch.setattr(agent_cli, "setup_token_run", _fail_hard)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == agent_cli.LOGIN_NO_CLAUDE + "\n"
    assert "/secret/path" not in result.stderr
    assert "ostack-agent login --manual" in agent_cli.LOGIN_NO_CLAUDE


@pytest.mark.parametrize("path", ["claude", "bin/claude", "", None])
def test_claude_relative_path_refused(home, monkeypatch, path):
    monkeypatch.setattr(agent_cli, "find_claude", lambda: path)
    monkeypatch.setattr(agent_cli, "setup_token_run", _fail_hard)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.LOGIN_NO_CLAUDE + "\n"


def test_default_finder_uses_shared_launcher_helper(home, monkeypatch):
    calls = []

    def find(passwd_home, environ, *args, **kwargs):
        calls.append((passwd_home, environ))
        return "/abs/claude"

    monkeypatch.setattr(launcher, "find_claude", find)
    assert agent_cli._find_claude() == "/abs/claude"
    assert calls == [(str(home), os.environ)]


def test_hooks_default_to_the_real_helpers():
    assert agent_cli.find_claude is agent_cli._find_claude
    assert agent_cli.stderr_isatty is agent_cli._stderr_isatty


def test_real_runner_is_the_module_default():
    # conftest replaces the hook; the module source binds the real runner.
    source = Path(agent_cli.__file__).read_text(encoding="utf-8")
    assert "setup_token_run: Callable[..., setup_token_runner.SetupTokenResult] = (\n" in source
    assert "    setup_token_runner.run_setup_token\n)" in source


# --------------------------------------------------------------------------
# when the one-step flow is NOT used
# --------------------------------------------------------------------------


@pytest.mark.parametrize("stdin_tty,stderr_tty", [(False, True), (False, False)])
def test_stdin_not_a_terminal_reads_a_line(home, monkeypatch, stdin_tty, stderr_tty):
    monkeypatch.setattr(agent_cli, "stdin_isatty", lambda: stdin_tty)
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: stderr_tty)
    monkeypatch.setattr(agent_cli, "find_claude", _fail_hard)
    monkeypatch.setattr(agent_cli, "setup_token_run", _fail_hard)
    monkeypatch.setattr(agent_cli, "_read_token_line", REAL_READ_TOKEN_LINE)
    result = runner.invoke(agent_cli.app, ["login"], input=TOKEN + "\n")
    assert result.exit_code == 0, result.output
    assert result.stdout == agent_cli.LOGIN_SAVED + "\n"
    assert provider_token.load_token(str(home)) == TOKEN


def test_stderr_not_a_terminal_uses_the_paste_prompt(home, monkeypatch):
    monkeypatch.setattr(agent_cli, "stderr_isatty", lambda: False)
    monkeypatch.setattr(agent_cli, "find_claude", _fail_hard)
    monkeypatch.setattr(agent_cli, "setup_token_run", _fail_hard)
    monkeypatch.setattr(agent_cli, "read_hidden", lambda prompt: TOKEN)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 0, result.output
    assert result.stderr == agent_cli.LOGIN_HINT + "\n"


def test_manual_on_a_terminal_never_runs_claude(home, monkeypatch):
    monkeypatch.setattr(agent_cli, "find_claude", _fail_hard)
    monkeypatch.setattr(agent_cli, "setup_token_run", _fail_hard)
    monkeypatch.setattr(agent_cli, "read_hidden", lambda prompt: TOKEN)
    result = runner.invoke(agent_cli.app, ["login", "--manual"])
    assert result.exit_code == 0, result.output
    assert result.stderr == agent_cli.LOGIN_HINT + "\n"
    assert provider_token.load_token(str(home)) == TOKEN


@pytest.mark.parametrize("extra", [["x"], [TOKEN], ["--manual", "--manual"]])
def test_arguments_refused_before_the_runner(home, monkeypatch, extra):
    monkeypatch.setattr(agent_cli, "find_claude", _fail_hard)
    monkeypatch.setattr(agent_cli, "setup_token_run", _fail_hard)
    result = runner.invoke(agent_cli.app, ["login", *extra])
    assert result.exit_code == 2
    assert result.stderr == agent_cli.LOGIN_NO_ARGUMENTS + "\n"
    _no_leak(result)


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
def test_nesting_guard_before_the_runner(home, monkeypatch, marker):
    monkeypatch.setenv(marker, "1")
    monkeypatch.setattr(agent_cli, "stdin_isatty", _fail_hard)
    monkeypatch.setattr(agent_cli, "stderr_isatty", _fail_hard)
    monkeypatch.setattr(agent_cli, "find_claude", _fail_hard)
    monkeypatch.setattr(agent_cli, "setup_token_run", _fail_hard)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert _tree(home) == []


def test_login_does_not_read_config_yaml(home, monkeypatch, tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("agent: [broken\n")
    os.chmod(cfg, 0)
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    opened = []
    real_open = open

    def tracking_open(file, *args, **kwargs):
        opened.append(os.fspath(file) if not isinstance(file, int) else file)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr("builtins.open", tracking_open)
    _install(monkeypatch, FakeRun(setup_token_runner.OK, TOKEN))
    try:
        result = runner.invoke(agent_cli.app, ["login"])
    finally:
        os.chmod(cfg, 0o600)
    assert result.exit_code == 0, result.output
    assert str(cfg) not in opened
    assert provider_token.load_token(str(home)) == TOKEN


# --------------------------------------------------------------------------
# real runner, fake `claude` script
# --------------------------------------------------------------------------


@pytest.fixture
def fake_claude(home, tmp_path, monkeypatch):
    bindir = home / ".local" / "bin"
    bindir.mkdir(parents=True)
    script = bindir / "claude"
    record = tmp_path / "record.json"
    script.write_text(
        FAKE_CLAUDE.format(
            python=sys.executable, token=TOKEN, url=URL, code=CODE, record=str(record)
        )
    )
    script.chmod(0o700)
    monkeypatch.setattr(agent_cli, "find_claude", agent_cli._find_claude)
    monkeypatch.setattr(agent_cli, "setup_token_run", setup_token_runner.run_setup_token)
    # PATH has a decoy that must never be used (the passwd-home claude wins).
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    monkeypatch.setenv("PATH", str(decoy) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("OS_PASSWORD", "OSPASSMARK")
    return script, record


def _scan_files(root, *skip):
    """No file below ``root`` but ``skip`` (token file, fake script) holds the token."""
    for path in Path(root).rglob("*"):
        if path.is_file() and not path.is_symlink() and path not in skip:
            data = path.read_bytes()
            for mark in (b"LEAKMARK", b"sk-ant-oat01-LEAK"):
                assert mark not in data, str(path.relative_to(root))


def test_fake_claude_one_step_login(home, fake_claude, monkeypatch, tmp_path):
    script, record = fake_claude
    prompts = []

    def read_hidden(prompt):
        prompts.append(prompt)
        return CODE

    monkeypatch.setattr(agent_cli, "read_hidden", read_hidden)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 0, result.output
    assert result.stdout == agent_cli.LOGIN_SAVED + "\n"
    assert result.stderr == CODE_LINES
    assert "NOISEMARK" not in result.output
    _no_leak(result)
    assert prompts == [agent_cli.LOGIN_CODE_PROMPT]
    seen = json.loads(record.read_text())
    assert seen["argv"] == [str(script), "setup-token"]
    env = seen["env"]
    assert "OS_PASSWORD" not in env
    assert env[launcher.SESSION_ENV_MARKER] == "1"
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert all("LEAKMARK" not in k and "LEAKMARK" not in v for k, v in env.items())
    token_path = _token_file(home)
    assert token_path.read_text() == TOKEN + "\n"
    assert stat.S_IMODE(os.lstat(token_path).st_mode) == 0o600
    _scan_files(tmp_path, token_path, script)
    # No audit log, no other state written.
    assert not (home / ".local" / "state").exists()
    assert _tree(home / ".config") == ["ostack-agent", "ostack-agent/provider-token"]


def test_fake_claude_bad_code_fails_closed(home, fake_claude, monkeypatch, tmp_path):
    monkeypatch.setattr(agent_cli, "read_hidden", lambda prompt: "WRONG-code-123")
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr in (
        CODE_LINES + agent_cli.LOGIN_OUTCOME_MESSAGES[setup_token_runner.FAILED] + "\n",
        CODE_LINES + agent_cli.LOGIN_OUTCOME_MESSAGES[setup_token_runner.NO_TOKEN] + "\n",
    )
    assert "NOISEMARK" not in result.output
    _no_leak(result)
    assert not _token_file(home).exists()
    _scan_files(tmp_path, fake_claude[0])


def test_fake_claude_ctrl_c_while_reading_code(home, fake_claude, monkeypatch, tmp_path):
    def interrupt(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr(agent_cli, "read_hidden", interrupt)
    result = runner.invoke(agent_cli.app, ["login"])
    assert result.exit_code == 1
    assert result.stderr == URL_LINES + agent_cli.LOGIN_CANCELLED + "\n"
    assert not _token_file(home).exists()
    _scan_files(tmp_path, fake_claude[0])


def test_finishing_line_matches_the_after_code_timeout():
    minutes = int(setup_token_runner.AFTER_CODE_TIMEOUT_S // 60)
    assert f"(up to {minutes} minutes)" in agent_cli.LOGIN_FINISHING
