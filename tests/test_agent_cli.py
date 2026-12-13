"""Tests for the ``ostack-agent`` entry point (M5: agent app vs. ``ostack`` tool).

``ostack-agent`` (``agent_cli.app``) must start exactly what ``ostack chat``
/ ``ostack ask`` start (same preflight, argv, cwd and environment), and it
must not expose the read-only tool commands. No real ``claude`` is run: the
launch hooks of :mod:`ostack_agent.cli` are replaced by recording fakes here
(and by hard-failing hooks in ``tests/conftest.py`` otherwise).
"""

import ast
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import __version__, agent_app, agent_cli, cli
from ostack_agent.launcher import PROFILE_REL, SECRET_ENV_VARS
from tests.test_cli_launcher import (
    CLAUDE,
    PERSONA_ARGS,
    REPO_PROFILE,
    Recorder,
    _preflight,
    after_note,
)

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
SKILLS_DIR = ROOT / ".claude" / "skills"

runner = CliRunner()


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    root = tmp_path / "deploy"
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / PROFILE_REL)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"platform: rhosp\ndeploy_root: {root}\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # A secret variable present: both entry points must drop it the same way.
    monkeypatch.setenv("OS_PASSWORD", "not-a-real-secret")
    monkeypatch.chdir(tmp_path)
    return root


def _launch(monkeypatch, app, args, returncode=0):
    """Invoke ``app`` with recording hooks; return (result, calls)."""
    rec = Recorder(returncode=returncode)
    monkeypatch.setattr(cli, "launcher_exec", rec.exec_hook)
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    result = runner.invoke(app, args)
    return result, rec.calls


# --------------------------------------------------------------------------
# 1. no arguments == `ostack chat`; 2. chat/ask identical to ostack chat/ask
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "agent_args, ostack_args, user",
    [
        ([], ["chat"], "ostack-agent"),
        (["chat"], ["chat"], "ostack-agent"),
        (["chat", "--allow-user", "stack"], ["chat", "--allow-user", "stack"], "stack"),
    ],
)
def test_chat_identical_to_ostack_chat(deploy, monkeypatch, agent_args, ostack_args, user):
    _preflight(monkeypatch, name=user)
    agent, agent_calls = _launch(monkeypatch, agent_cli.app, agent_args)
    os.chdir(deploy.parent)
    tool, tool_calls = _launch(monkeypatch, cli.app, ostack_args)
    assert agent.exit_code == tool.exit_code == 0, agent.output + tool.output
    assert len(agent_calls) == len(tool_calls) == 1
    assert agent_calls == tool_calls
    call = agent_calls[0]
    assert call["path"] == CLAUDE
    assert call["argv"] == [CLAUDE, "--settings", str(deploy / PROFILE_REL), *PERSONA_ARGS]
    assert call["cwd"] == str(deploy)
    assert "OS_PASSWORD" not in call["env"]
    assert agent.stderr == after_note(tool.stderr)
    assert "not-a-real-secret" not in agent.output


def test_no_args_runs_preflight_failure_like_ostack_chat(deploy, monkeypatch):
    _preflight(monkeypatch, euid=0, name="root")
    agent, agent_calls = _launch(monkeypatch, agent_cli.app, [])
    tool, tool_calls = _launch(monkeypatch, cli.app, ["chat"])
    assert agent.exit_code == tool.exit_code == 1
    assert agent_calls == tool_calls == []
    assert agent.stderr == after_note(tool.stderr) != ""


QUESTION = "why is vm1 in ERROR?"


@pytest.mark.parametrize(
    "args",
    [
        ["ask", QUESTION],
        ["ask", "--json", QUESTION],
        ["ask", "--allow-user", "stack", QUESTION],
        ["ask", "--", "-p is a flag; what does it do?"],
        ["ask", "--", "--dangerously-skip-permissions"],
        ["ask", "explain --dangerously-skip-permissions please"],
    ],
)
def test_ask_identical_to_ostack_ask(deploy, monkeypatch, args):
    _preflight(monkeypatch, name="stack" if "--allow-user" in args else "ostack-agent")
    agent, agent_calls = _launch(monkeypatch, agent_cli.app, args)
    tool, tool_calls = _launch(monkeypatch, cli.app, args)
    assert agent.exit_code == tool.exit_code == 0, agent.output + tool.output
    assert len(agent_calls) == 1
    assert agent_calls == tool_calls
    call = agent_calls[0]
    question = args[-1]
    assert call["input"] == question.encode("utf-8")
    assert question not in call["argv"]
    assert "--dangerously-skip-permissions" not in call["argv"]
    assert call["cwd"] == str(deploy)
    assert agent.stderr == after_note(tool.stderr)


@pytest.mark.parametrize("returncode, expected", [(0, 0), (1, 1), (3, 3), (-9, 137)])
def test_ask_exit_code_passthrough(deploy, monkeypatch, returncode, expected):
    _preflight(monkeypatch)
    agent, _ = _launch(monkeypatch, agent_cli.app, ["ask", QUESTION], returncode)
    tool, _ = _launch(monkeypatch, cli.app, ["ask", QUESTION], returncode)
    assert agent.exit_code == tool.exit_code == expected


@pytest.mark.parametrize(
    "args",
    [
        ["ask", "-p"],
        ["ask", "--dangerously-skip-permissions"],
        ["ask", ""],
        ["ask", "   "],
        ["ask", "x" * (cli.MAX_QUESTION_LEN + 1)],
        ["ask"],
    ],
)
def test_ask_invalid_question_exits_2_like_ostack(deploy, monkeypatch, args):
    _preflight(monkeypatch)
    agent, agent_calls = _launch(monkeypatch, agent_cli.app, args)
    tool, tool_calls = _launch(monkeypatch, cli.app, args)
    assert agent.exit_code == tool.exit_code == 2
    assert agent_calls == tool_calls == []


def test_chat_reuses_cli_function_and_ask_dispatches():
    commands = {c.name: c.callback for c in agent_cli.app.registered_commands}
    # chat and ask choose between the agent loop (openai-compat) and
    # cli.run_chat / cli.run_ask (tests/test_agent_app.py, tests/test_agent_app_chat.py).
    # eval: tests/test_agent_eval_cli.py. login/logout: tests/test_agent_login.py.
    # status: tests/test_agent_status.py. audit: tests/test_agent_cli_audit.py.
    assert commands == {
        "chat": agent_cli.chat,
        "ask": agent_cli.ask,
        "eval": agent_cli.eval_command,
        "login": agent_cli.login,
        "logout": agent_cli.logout,
        "status": agent_cli.status,
        "doctor": agent_cli.doctor_command,
        "audit": agent_cli.audit_command,
    }


def _write_agent(deploy, agent):
    path = deploy.parent / "config.yaml"
    path.write_text(f"platform: rhosp\ndeploy_root: {deploy}\n{agent}", encoding="utf-8")


CHAT_ROUTES = [([], None), (["chat"], None), (["chat", "--allow-user", "stack"], "stack")]


@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_chat_routes_claude_code_to_claude_chat(deploy, monkeypatch, args, allow_user):
    _write_agent(deploy, "agent:\n  provider: claude-code\n")
    calls = []

    def fake(cfg, **kw):
        calls.append((cfg.agent.provider, kw))
        return 3

    monkeypatch.setattr(agent_app, "run_chat_claude_code", fake)
    monkeypatch.setattr(agent_app, "run_chat", _fail_hard)
    monkeypatch.setattr(cli, "run_chat", _fail_hard)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 3, result.output
    assert calls == [("claude-code", {"allow_user": allow_user})]


@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_chat_routes_openai_compat_to_agent_chat(deploy, monkeypatch, args, allow_user):
    _write_agent(
        deploy, "agent:\n  provider: openai-compat\n  base_url: http://127.0.0.1:9/v1\n  model: m\n"
    )
    calls = []
    monkeypatch.setattr(
        agent_app, "run_chat", lambda cfg, **kw: calls.append(cfg.agent.provider) or 0
    )
    monkeypatch.setattr(agent_app, "run_chat_claude_code", _fail_hard)
    monkeypatch.setattr(cli, "run_chat", _fail_hard)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0, result.output
    assert calls == ["openai-compat"]


@pytest.mark.parametrize("agent", ["", "agent:\n  provider: nope\n", "agent: [1]\n"])
@pytest.mark.parametrize("args, allow_user", CHAT_ROUTES)
def test_chat_without_valid_agent_is_ostack_chat(deploy, monkeypatch, agent, args, allow_user):
    _write_agent(deploy, agent)
    calls = []
    monkeypatch.setattr(agent_app, "run_chat", _fail_hard)
    monkeypatch.setattr(agent_app, "run_chat_claude_code", _fail_hard)
    monkeypatch.setattr(cli, "run_chat", lambda **kw: calls.append(kw))
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0, result.output
    assert calls == [{"allow_user": allow_user}]


@pytest.mark.parametrize("args", [["chat"], ["ask", "why is vm1 in ERROR?"]])
def test_ostack_chat_ask_ignore_claude_code_agent(deploy, monkeypatch, args):
    _write_agent(deploy, "agent:\n  provider: claude-code\n")
    for name in ("run_chat", "run_chat_claude_code", "run_ask", "run_ask_claude_code"):
        monkeypatch.setattr(agent_app, name, _fail_hard)
    _preflight(monkeypatch)
    result, calls = _launch(monkeypatch, cli.app, args)
    assert result.exit_code == 0, result.output
    assert len(calls) == 1 and calls[0]["argv"][0] == CLAUDE
    assert "--settings" in calls[0]["argv"] and "stream-json" not in calls[0]["argv"]


# --------------------------------------------------------------------------
# 3. --version / --help
# --------------------------------------------------------------------------


def test_version(monkeypatch, tmp_path):
    # A developer checkout may hold a BUILD_COMMIT file: point at none.
    monkeypatch.setattr(agent_cli.version_info, "BUILD_COMMIT_PATH", str(tmp_path / "none"))
    result = runner.invoke(agent_cli.app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"ostack-agent {__version__}"


def test_version_with_build_commit(monkeypatch, tmp_path):
    path = tmp_path / "BUILD_COMMIT"
    path.write_bytes(b"0123456789abcdef0123456789abcdef01234567\n")
    monkeypatch.setattr(agent_cli.version_info, "BUILD_COMMIT_PATH", str(path))
    result = runner.invoke(agent_cli.app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == f"ostack-agent {__version__} (commit 0123456789ab)\n"


def _help_commands(text):
    section = text.split("Commands:", 1)[1]
    return [m.group(1) for m in re.finditer(r"^\s{2}(\S+)\s", section, flags=re.M)]


def test_help_lists_only_agent_commands():
    result = runner.invoke(agent_cli.app, ["--help"])
    assert result.exit_code == 0
    assert _help_commands(result.stdout) == [
        "chat",
        "ask",
        "eval",
        "login",
        "logout",
        "status",
        "doctor",
        "audit",
    ]
    flat = " ".join(result.stdout.split())
    assert "are in 'ostack'" in flat


def test_help_does_not_launch(monkeypatch):
    # conftest hooks fail hard if claude would be started.
    result = runner.invoke(agent_cli.app, ["--help"])
    assert result.exit_code == 0


# --------------------------------------------------------------------------
# 4. tool subcommands are usage errors
# --------------------------------------------------------------------------


def _fail_hard(*args, **kwargs):
    pytest.fail("ostack-agent reached a tool or launch path", pytrace=False)


@pytest.mark.parametrize(
    "args",
    [
        ["detect"],
        ["detect", "--json"],
        ["info", "server"],
        ["info", "server", "vm1"],
        ["events", "server", "vm1"],
        ["logs", "nova-api", "--since", "1h"],
        ["cp-health"],
        ["node", "ctl0", "uptime"],
        ["os", "server", "list"],
        ["os", "--help"],
        ["shell"],
        ["exec", "id"],
    ],
)
def test_tool_subcommands_rejected(monkeypatch, args):
    for hook in ("launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, hook, _fail_hard)
    monkeypatch.setattr(cli, "connection_factory", _fail_hard)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", _fail_hard)
    monkeypatch.setattr(cli, "rhoso_adapter_factory", _fail_hard)
    monkeypatch.setattr(cli, "platform_detector", _fail_hard)
    monkeypatch.setattr(cli, "load_config", _fail_hard)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 2, result.output
    # A fixed line that never repeats the argument (tests/test_agent_status.py).
    assert result.stdout == ""
    assert result.stderr == agent_cli.UNKNOWN_COMMAND + "\n"


# --------------------------------------------------------------------------
# 5. `ostack chat` / `ostack ask` still work but print a deprecation note;
#    `ostack-agent` (including its fallback to them) never does
# --------------------------------------------------------------------------

NOTES = {"chat": cli.CHAT_DEPRECATION_NOTE, "ask": cli.ASK_DEPRECATION_NOTE}


def test_deprecation_note_text_is_fixed():
    assert cli.CHAT_DEPRECATION_NOTE == "ostack chat: note: deprecated, use 'ostack-agent chat'"
    assert cli.ASK_DEPRECATION_NOTE == "ostack ask: note: deprecated, use 'ostack-agent ask'"
    for note in NOTES.values():
        assert "\n" not in note and "\x1b" not in note
        assert note.isascii() and note.isprintable()


@pytest.mark.parametrize("args", [["chat"], ["ask", QUESTION], ["ask", "--json", QUESTION]])
def test_ostack_launcher_prints_one_note_on_stderr(deploy, monkeypatch, args):
    monkeypatch.delenv("OS_PASSWORD")
    _preflight(monkeypatch)
    result, calls = _launch(monkeypatch, cli.app, args)
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert result.stderr == NOTES[args[0]] + "\n"
    assert "deprecat" not in result.stdout.lower()
    assert QUESTION not in result.stderr


@pytest.mark.parametrize("json_out", [False, True])
def test_ostack_ask_stdout_is_claude_output_only(deploy, monkeypatch, json_out):
    monkeypatch.delenv("OS_PASSWORD")
    _preflight(monkeypatch)
    claude_out = '{"result": "ok"}\n' if json_out else "vm1 is in ERROR because ...\n"

    def run_hook(argv, input, cwd, env):  # noqa: A002 - mirrors subprocess.run
        sys.stdout.write(claude_out)
        return 0

    monkeypatch.setattr(cli, "launcher_run", run_hook)
    args = ["ask", "--json", QUESTION] if json_out else ["ask", QUESTION]
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert result.stdout == claude_out
    assert result.stderr == cli.ASK_DEPRECATION_NOTE + "\n"


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
@pytest.mark.parametrize("args", [["chat"], ["ask", QUESTION]])
def test_nesting_guard_before_note(monkeypatch, marker, args):
    monkeypatch.setenv(marker, "1")
    monkeypatch.setattr(cli, "load_config", _fail_hard)
    for hook in ("launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, hook, _fail_hard)
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 1, result.output
    assert "deprecat" not in result.output.lower()
    assert result.stderr.startswith("ostack: ") and result.stderr.count("\n") == 1


@pytest.mark.parametrize("question", ["", "   ", "x" * (cli.MAX_QUESTION_LEN + 1)])
def test_note_before_question_validation(deploy, hooks_fail, question):
    result = runner.invoke(cli.app, ["ask", question])
    assert result.exit_code == 2
    first, rest = result.stderr.split("\n", 1)
    assert first == cli.ASK_DEPRECATION_NOTE
    assert rest.startswith("ostack ask: question is")


@pytest.mark.parametrize("args", [["chat"], ["ask", QUESTION]])
def test_note_before_config_read(deploy, hooks_fail, args):
    (deploy.parent / "config.yaml").write_text("platform: [\n", encoding="utf-8")
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 1
    first, rest = result.stderr.split("\n", 1)
    assert first == NOTES[args[0]]
    assert rest.startswith("ostack: ")


@pytest.fixture
def hooks_fail(monkeypatch):
    for hook in ("launcher_exec", "launcher_run"):
        monkeypatch.setattr(cli, hook, _fail_hard)


@pytest.mark.parametrize("args", [[], ["chat"], ["ask", QUESTION], ["ask", "--json", QUESTION]])
def test_ostack_agent_fallback_prints_no_note(deploy, monkeypatch, args):
    _write_agent(deploy, "")  # no `agent:` section: the ostack chat/ask fallback
    _preflight(monkeypatch)
    result, calls = _launch(monkeypatch, agent_cli.app, args)
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert "deprecat" not in result.output.lower()


@pytest.mark.parametrize("agent", ["", "agent:\n  provider: nope\n"])
@pytest.mark.parametrize("args", [[], ["chat"], ["ask", QUESTION], ["ask", ""]])
def test_ostack_agent_fallback_failures_print_no_note(deploy, monkeypatch, args, agent):
    _write_agent(deploy, agent)
    _preflight(monkeypatch, euid=0, name="root")
    result, calls = _launch(monkeypatch, agent_cli.app, args)
    assert result.exit_code in (1, 2)
    assert calls == []
    assert "deprecat" not in result.output.lower()


def test_ostack_help_marks_chat_and_ask_deprecated():
    flat = " ".join(runner.invoke(cli.app, ["--help"]).stdout.split())
    assert "Deprecated: use ostack-agent chat." in flat
    assert "Deprecated: use ostack-agent ask." in flat
    for name in ("chat", "ask"):
        result = runner.invoke(cli.app, [name, "--help"])
        assert result.exit_code == 0
        assert f"Deprecated: use ostack-agent {name}." in " ".join(result.stdout.split())


@pytest.mark.parametrize("args", [["--help"], ["chat", "--help"], ["ask", "--help"]])
def test_ostack_agent_help_not_deprecated(args):
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0
    assert "deprecat" not in result.output.lower()


def test_ostack_still_lists_chat_and_ask():
    result = runner.invoke(cli.app, ["--help"])
    assert result.exit_code == 0
    commands = _help_commands(result.stdout)
    assert "chat" in commands and "ask" in commands
    assert "detect" in commands


# --------------------------------------------------------------------------
# 6. profile and skills never name `ostack-agent` as a command
# --------------------------------------------------------------------------


def test_profile_does_not_allow_ostack_agent():
    allow = json.loads(REPO_PROFILE.read_text(encoding="utf-8"))["permissions"]["allow"]
    assert not any("ostack-agent" in rule for rule in allow)


def test_skills_do_not_call_ostack_agent():
    offenders = []
    for path in SKILLS_DIR.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("ostack-agent") or "`ostack-agent" in stripped:
                offenders.append((path.name, stripped))
    assert offenders == []


# --------------------------------------------------------------------------
# 7. import direction: agent app -> tool, never tool -> agent app
# --------------------------------------------------------------------------


def _imported_modules(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * node.level) + (node.module or "")
            names.add(mod)
            names.update(f"{mod}.{alias.name}" if mod else alias.name for alias in node.names)
    return names


def test_no_tool_module_imports_agent_cli():
    offenders = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel == "agent_cli.py":
            continue
        for name in _imported_modules(path):
            if "agent_cli" in name:
                offenders.append((rel, name))
    assert offenders == []


def test_agent_cli_imports_only_typer_cli_and_agent_app():
    for name in _imported_modules(PKG / "agent_cli.py"):
        top = name.split(".")[0]
        # os: the environment of `status`; click: only the fallback for an
        # older typer without its own copy (AgentGroup's UsageError).
        # stat: S_ISREG of the Claude CLI login file in `status` (R5-1c).
        allowed = (
            "getpass",
            "os",
            "stat",
            "sys",
            "typer",
            "typing",
            "warnings",
            "click",
            "ostack_agent",
        )
        assert top in allowed, name
        if top == "ostack_agent":
            assert name in (
                "ostack_agent",
                "ostack_agent.__version__",
                "ostack_agent.cli",
                "ostack_agent.agent_app",
                "ostack_agent.config",
                "ostack_agent.config.Config",
                # `ostack-agent status` (M5.2 item 13c).
                "ostack_agent.config.ConfigError",
                "ostack_agent.config.load_config",
                # SIGHUP/SIGTERM guard of the claude-code paths (4c-2b-1).
                "ostack_agent.exit_signals",
                "ostack_agent.exit_signals.ExitSignals",
                # Token store of login/logout (M5.2 item 13a).
                "ostack_agent.provider_token",
                # Local checks of `ostack-agent doctor` (R3-24a).
                "ostack_agent.doctor",
                # Reader and renderers of `ostack-agent audit` (M5.4 item 1f-b).
                "ostack_agent.audit",
                "ostack_agent.normalize",
                # Build commit of `--version` (M5.4 item 3a).
                "ostack_agent.version",
                # `login`/`logout` (R5-1c): the shared claude lookup and
                # launch env, and the `claude auth` runner.
                "ostack_agent.launcher",
                "ostack_agent.claude_auth",
                # Inside _chat_openai_compat only (see the test below).
                "ostack_agent.tui",
                "ostack_agent.tui.run",
            ), name


def test_agent_cli_imports_tui_only_inside_a_function():
    tree = ast.parse((PKG / "agent_cli.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            assert not any("tui" in n.split(".") for n in names), names
    lazy = []
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            for node in ast.walk(func):
                if isinstance(node, ast.ImportFrom) and node.module == "ostack_agent.tui":
                    lazy.append(func.name)
    assert lazy == ["_full_screen_or_line"]  # shared by both chat providers (4c-2b-2)


def test_entry_points():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = text.split("[project.scripts]\n", 1)[1].split("\n\n", 1)[0]
    assert section.splitlines() == [
        'ostack-agent = "ostack_agent.agent_cli:app"',
        'ostack = "ostack_agent.cli:app"',
    ]
