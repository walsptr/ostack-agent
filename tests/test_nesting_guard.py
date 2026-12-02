"""Tests for the M5 nesting guard.

An agent session must never start a nested agent session. Two layers:
the runtime profile denies ``ostack chat``/``ostack ask``/``ostack-agent``
(``tests/test_runtime_settings.py``), and every agent entry point refuses
to start when ``OSTACK_AGENT_SESSION`` (set by ``launcher.launch_env`` in
every launched session) or ``CLAUDECODE`` (set by Claude Code in its tool
shell) is in the environment. ``tests/conftest.py`` removes both variables
from every test; the tests below set them explicitly. All values are fake.
"""

import shutil
from typing import Any, List

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, launcher
from ostack_agent.launcher import (
    NESTED_ENV_VARS,
    PROFILE_REL,
    SECRET_ENV_VARS,
    SESSION_ENV_MARKER,
    launch_env,
    nested_session_problem,
)
from tests.fake_cloud import FakeConnection
from tests.test_cli_launcher import REPO_PROFILE, Recorder, _preflight

runner = CliRunner()

FAKE_VALUE = "hunter2"
MESSAGE = "refusing to start an agent session inside an agent session"

AGENT_SECTIONS = {
    "none": "",
    "openai-compat": "agent:\n  provider: openai-compat\n  base_url: http://127.0.0.1:9/v1\n"
    "  model: m\n",
    "claude-code": "agent:\n  provider: claude-code\n  model: m\n",
}

OSTACK_ENTRY_POINTS = [["chat"], ["ask", "why?"], ["ask", "--json", "why?"]]
AGENT_ENTRY_POINTS = [
    [],
    ["chat"],
    ["ask", "why?"],
    ["ask", "--json", "why?"],
    ["eval"],
    ["eval", "--json", "no-valid-host"],
]


# --------------------------------------------------------------------------
# 1. nested_session_problem
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", NESTED_ENV_VARS)
@pytest.mark.parametrize("value", ["1", "", FAKE_VALUE])
def test_problem_when_marker_present(name, value):
    problem = nested_session_problem({"PATH": "/usr/bin", name: value})
    assert problem == MESSAGE
    assert FAKE_VALUE not in problem


def test_problem_with_both_markers():
    environ = {SESSION_ENV_MARKER: FAKE_VALUE, "CLAUDECODE": FAKE_VALUE}
    assert nested_session_problem(environ) == MESSAGE


@pytest.mark.parametrize(
    "environ",
    [{}, {"PATH": "/usr/bin"}, {"OSTACK_AGENT": "1", "CLAUDE": "1", "claudecode": "1"}],
)
def test_no_problem_without_marker(environ):
    assert nested_session_problem(environ) is None


def test_nested_env_vars():
    assert SESSION_ENV_MARKER == "OSTACK_AGENT_SESSION"
    assert NESTED_ENV_VARS == ("OSTACK_AGENT_SESSION", "CLAUDECODE")


# --------------------------------------------------------------------------
# 2. launch_env sets the marker
# --------------------------------------------------------------------------


@pytest.mark.parametrize("existing", [None, "", "0", FAKE_VALUE])
def test_launch_env_sets_marker(existing):
    environ = {"PATH": "/usr/bin", "OS_PASSWORD": "fake-os-password-value"}
    if existing is not None:
        environ[SESSION_ENV_MARKER] = existing
    original = dict(environ)
    env = launch_env(environ, "/v/bin")
    assert env[SESSION_ENV_MARKER] == "1"
    assert not any(name in env for name in SECRET_ENV_VARS)
    assert environ == original


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    root = tmp_path / "deploy"
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / PROFILE_REL)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path, root, monkeypatch, "")
    return root


def _write_config(tmp_path, root, monkeypatch, agent):
    path = tmp_path / "config.yaml"
    path.write_text(f"platform: rhosp\ndeploy_root: {root}\n{agent}", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(path))


@pytest.mark.parametrize("args", [["chat"], ["ask", "why?"]])
def test_ostack_launch_passes_marker_to_claude(deploy, monkeypatch, args):
    _preflight(monkeypatch)
    rec = Recorder()
    monkeypatch.setattr(cli, "launcher_exec", rec.exec_hook)
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert len(rec.calls) == 1
    assert rec.calls[0]["env"][SESSION_ENV_MARKER] == "1"


# --------------------------------------------------------------------------
# 3. every agent entry point refuses inside a session, before the config
# --------------------------------------------------------------------------


class Forbidden:
    """Hooks that record and fail: nothing may run once the guard refuses."""

    def __init__(self) -> None:
        self.calls: List[str] = []

    def hook(self, name: str) -> Any:
        def _fail(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            pytest.fail(f"{name} called inside an agent session", pytrace=False)

        return _fail


def _forbid_everything(monkeypatch) -> Forbidden:
    forbidden = Forbidden()
    monkeypatch.setattr(cli, "load_config", forbidden.hook("cli.load_config"))
    for name in ("launcher_preflight", "launcher_exec", "launcher_run"):
        monkeypatch.setattr(cli, name, forbidden.hook(f"cli.{name}"))
    for name in (
        "agent_loop_config",
        "claude_code_config",
        "run_ask",
        "run_chat",
        "run_ask_claude_code",
        "run_chat_claude_code",
        "run_eval_command",
        "claude_popen",
        "claude_preflight",
    ):
        monkeypatch.setattr(agent_app, name, forbidden.hook(f"agent_app.{name}"))
    for name in ("preflight", "agent_preflight"):
        monkeypatch.setattr(launcher, name, forbidden.hook(f"launcher.{name}"))
    return forbidden


def _assert_refused(result, prog, forbidden):
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert result.stderr == f"{prog}: {MESSAGE}\n"
    assert FAKE_VALUE not in result.output
    assert forbidden.calls == []


@pytest.mark.parametrize("marker", NESTED_ENV_VARS)
@pytest.mark.parametrize("agent", sorted(AGENT_SECTIONS))
@pytest.mark.parametrize("args", OSTACK_ENTRY_POINTS)
def test_ostack_chat_ask_refused(deploy, tmp_path, monkeypatch, marker, agent, args):
    _write_config(tmp_path, deploy, monkeypatch, AGENT_SECTIONS[agent])
    monkeypatch.setenv(marker, FAKE_VALUE)
    forbidden = _forbid_everything(monkeypatch)
    result = runner.invoke(cli.app, args)
    _assert_refused(result, "ostack", forbidden)


@pytest.mark.parametrize("marker", NESTED_ENV_VARS)
@pytest.mark.parametrize("agent", sorted(AGENT_SECTIONS))
@pytest.mark.parametrize("args", AGENT_ENTRY_POINTS)
def test_ostack_agent_refused(deploy, tmp_path, monkeypatch, marker, agent, args):
    _write_config(tmp_path, deploy, monkeypatch, AGENT_SECTIONS[agent])
    monkeypatch.setenv(marker, FAKE_VALUE)
    forbidden = _forbid_everything(monkeypatch)
    result = runner.invoke(agent_cli.app, args)
    _assert_refused(result, "ostack-agent", forbidden)


@pytest.mark.parametrize("marker", NESTED_ENV_VARS)
def test_empty_marker_value_refuses(deploy, monkeypatch, marker):
    monkeypatch.setenv(marker, "")
    forbidden = _forbid_everything(monkeypatch)
    _assert_refused(runner.invoke(cli.app, ["chat"]), "ostack", forbidden)
    _assert_refused(runner.invoke(agent_cli.app, []), "ostack-agent", forbidden)


@pytest.mark.parametrize(
    "app, args",
    [
        (cli.app, ["--help"]),
        (cli.app, ["--version"]),
        (cli.app, ["chat", "--help"]),
        (cli.app, ["ask", "--help"]),
        (agent_cli.app, ["--help"]),
        (agent_cli.app, ["--version"]),
        (agent_cli.app, ["chat", "--help"]),
        (agent_cli.app, ["ask", "--help"]),
    ],
)
def test_help_and_version_still_work(monkeypatch, app, args):
    monkeypatch.setenv(SESSION_ENV_MARKER, "1")
    monkeypatch.setenv("CLAUDECODE", "1")
    forbidden = _forbid_everything(monkeypatch)
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert MESSAGE not in result.output
    assert forbidden.calls == []


# --------------------------------------------------------------------------
# 4. the read-only tool commands are not affected
# --------------------------------------------------------------------------


@pytest.fixture
def in_session(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    monkeypatch.setenv(SESSION_ENV_MARKER, "1")
    monkeypatch.setenv("CLAUDECODE", "1")


def test_detect_works_inside_session(in_session):
    result = runner.invoke(cli.app, ["detect"])
    assert result.exit_code == 0, result.output
    assert "rhosp" in result.stdout
    assert MESSAGE not in result.output


def test_info_server_works_inside_session(in_session, monkeypatch):
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    result = runner.invoke(cli.app, ["info", "server"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0].split()[0] == "id"
    assert MESSAGE not in result.output
