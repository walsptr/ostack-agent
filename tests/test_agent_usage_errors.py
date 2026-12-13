"""Usage errors of ``ostack-agent chat``/``ask``/``eval`` (M5.2 item 13d).

A usage error is one fixed stderr line that never repeats an argument (a
token pasted in the wrong place must not be printed), exit 2, nothing on
stdout, before the nesting guard, the config, the token and any process.
Valid calls are unchanged. The token is a fake planted value.
"""

import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest
import typer.core
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, provider_token

runner = CliRunner()

TOKEN = "sk-ant-oat01-" + "Zq7Xw2Vb9Kp4Lm8Nc3Rt6Yh1Uj5Ge0Df7Sa2Wq9E"  # noqa: S105 - fake value
ROOT = Path(__file__).resolve().parents[1]

INVALID = {
    "chat": "ostack-agent chat: invalid arguments (see 'ostack-agent chat --help')\n",
    "ask": "ostack-agent ask: invalid arguments (see 'ostack-agent ask --help')\n",
    "eval": "ostack-agent eval: invalid arguments (see 'ostack-agent eval --help')\n",
}


def _fail_hard(*args, **kwargs):
    pytest.fail("a usage error reached a guard, config, token or process path", pytrace=False)


def _no_processes(monkeypatch) -> None:
    for name in ("launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, name, _fail_hard)
    monkeypatch.setattr(agent_app, "claude_popen", _fail_hard)
    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _fail_hard)
    for name in ("system", "fork", "posix_spawn", "posix_spawnp", "execv", "execve", "execvp"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _fail_hard)


@pytest.fixture
def strict(tmp_path, monkeypatch):
    """Every config, token, guard and process hook fails hard."""
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.chdir(tmp_path)
    _no_processes(monkeypatch)
    for name in ("agent_loop_config", "claude_code_config", "load_provider_token", "load_config"):
        monkeypatch.setattr(agent_app, name, _fail_hard)
    for name in ("run_ask", "run_chat", "run_eval_command", "run_ask_claude_code"):
        monkeypatch.setattr(agent_app, name, _fail_hard)
    monkeypatch.setattr(agent_cli, "load_config", _fail_hard)
    monkeypatch.setattr(cli, "load_config", _fail_hard)
    monkeypatch.setattr(cli, "run_ask", _fail_hard)
    monkeypatch.setattr(cli, "run_chat", _fail_hard)
    monkeypatch.setattr(cli, "refuse_nested_session", _fail_hard)
    monkeypatch.setattr(provider_token, "load_token", _fail_hard)
    monkeypatch.setattr(provider_token, "passwd_home", _fail_hard)
    monkeypatch.setattr(agent_cli, "stdio_isatty", _fail_hard)
    return tmp_path


def _not_echoed(result, args: List[str]) -> None:
    for text in (result.stdout, result.stderr, result.output):
        assert TOKEN not in text
        assert TOKEN[:20] not in text
        assert "Did you mean" not in text
        assert "No such option" not in text and "unexpected extra" not in text
    for arg in args:
        # Fixed words that also occur in the fixed line itself.
        if arg not in ("chat", "ask", "eval", "--", "q", "stack"):
            assert arg not in result.stderr


# --------------------------------------------------------------------------
# 1 + 2. fixed line, exit 2, no echo; before guard, config, token, process
# --------------------------------------------------------------------------

USAGE_CASES = [
    # extra argument
    ["chat", TOKEN],
    ["chat", "--allow-user", "stack", TOKEN],
    ["ask", "q", TOKEN],
    ["ask", "q", "--", TOKEN],
    # unknown option
    ["chat", f"--{TOKEN}"],
    ["chat", f"-{TOKEN}"],
    ["ask", f"--{TOKEN}", "q"],
    ["ask", "q", f"--{TOKEN}"],
    # unknown option with a value
    ["chat", f"--x={TOKEN}"],
    ["ask", f"--x={TOKEN}", "q"],
    # invalid or missing option value
    ["chat", "--allow-user"],
    ["ask", "q", "--allow-user"],
    ["ask", f"--json={TOKEN}", "q"],
    ["eval", f"--json={TOKEN}"],
    ["eval", f"--report={TOKEN}"],
    ["eval", "--dir"],
    ["eval", "--allow-user"],
    # ask without a question
    ["ask"],
    ["ask", "--json"],
]


@pytest.mark.parametrize("args", USAGE_CASES)
def test_usage_error_is_one_fixed_line(strict, args):
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert result.stderr == INVALID[args[0]]
    _not_echoed(result, args)


@pytest.mark.parametrize(
    "args",
    [
        ["eval", "--min-score", TOKEN],
        ["eval", f"--x={TOKEN}"],
        ["eval", TOKEN],
        ["eval", f"--{TOKEN}"],
        ["eval", "--", f"-{TOKEN}"],
    ],
)
def test_eval_unknown_option_or_bad_name_is_not_echoed(strict, args):
    # Unknown eval options are collected as scenario names (old behaviour):
    # the fixed bad-name line, before the guard and the config.
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert result.stderr == agent_app.EVAL_BAD_NAME + "\n"
    _not_echoed(result, args)


def test_invalid_arguments_lines_are_fixed():
    for command, line in INVALID.items():
        assert agent_cli.invalid_arguments(command) + "\n" == line
        assert line.isascii() and line.rstrip("\n").isprintable()
    assert agent_cli.ARGUMENT_CHECKED_COMMANDS == ("chat", "ask", "eval", "doctor", "audit")
    # A name that is not a known constant never reaches the line.
    assert agent_cli.invalid_arguments(TOKEN) == agent_cli.UNKNOWN_COMMAND


@pytest.mark.parametrize("command", ["chat", "ask", "eval"])
def test_subcommands_use_agent_command(command):
    click_group = typer.main.get_command(agent_cli.app)
    assert isinstance(click_group.commands[command], agent_cli.AgentCommand)


# --------------------------------------------------------------------------
# 3. valid calls are unchanged
# --------------------------------------------------------------------------


@pytest.fixture
def recorded(tmp_path, monkeypatch) -> Dict[str, Any]:
    """No agent config: chat/ask fall back to cli.run_chat/run_ask (recorded)."""
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.delenv("OSTACK_AGENT_SESSION", raising=False)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.chdir(tmp_path)
    _no_processes(monkeypatch)
    calls: Dict[str, Any] = {}
    monkeypatch.setattr(agent_app, "agent_loop_config", lambda: None)
    monkeypatch.setattr(agent_app, "claude_code_config", lambda: None)
    monkeypatch.setattr(cli, "run_ask", lambda **kw: calls.setdefault("ask", kw))
    monkeypatch.setattr(cli, "run_chat", lambda **kw: calls.setdefault("chat", kw))

    def fake_eval(names, **kw):
        calls["eval"] = (list(names), kw)
        return 0

    monkeypatch.setattr(agent_app, "run_eval_command", fake_eval)
    return calls


def test_ask_leading_dash_question(recorded):
    result = runner.invoke(agent_cli.app, ["ask", "--", "-why is vm1 down"])
    assert result.exit_code == 0, result.output
    assert recorded["ask"] == {
        "question": "-why is vm1 down",
        "json_out": False,
        "allow_user": None,
    }


def test_ask_question_then_json(recorded):
    result = runner.invoke(agent_cli.app, ["ask", "q", "--json"])
    assert result.exit_code == 0, result.output
    assert recorded["ask"] == {"question": "q", "json_out": True, "allow_user": None}


def test_chat_allow_user(recorded):
    result = runner.invoke(agent_cli.app, ["chat", "--allow-user", "stack"])
    assert result.exit_code == 0, result.output
    assert recorded["chat"] == {"allow_user": "stack"}


def test_eval_names_and_options(recorded):
    args = ["eval", "--dir", "d", "--json", "--report", "--allow-user", "stack", "a", "b-1"]
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0, result.output
    names, kw = recorded["eval"]
    assert names == ["a", "b-1"]
    assert kw == {"scenario_dir": "d", "json_out": True, "show_report": True, "allow_user": "stack"}


@pytest.mark.parametrize("command", ["chat", "ask", "eval"])
def test_help_still_works(recorded, command):
    result = runner.invoke(agent_cli.app, [command, "--help"])
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.stdout
    assert result.stderr == ""


# --------------------------------------------------------------------------
# 4. UsageError classes of typer's click copy and of click itself
# --------------------------------------------------------------------------


def _fake_click(name: str):
    exc_mod = types.ModuleType(name + ".exceptions")
    exc_mod.UsageError = type("UsageError", (Exception,), {})  # type: ignore[attr-defined]
    mod = types.ModuleType(name)
    mod.exceptions = exc_mod  # type: ignore[attr-defined]
    return mod


def test_usage_error_classes_both_distinct_in_order():
    first, second = _fake_click("a"), _fake_click("b")
    assert agent_cli.usage_error_classes([first, second]) == (
        first.exceptions.UsageError,
        second.exceptions.UsageError,
    )


def test_usage_error_classes_without_duplicates():
    mod = _fake_click("a")
    alias = types.ModuleType("alias")
    alias.exceptions = mod.exceptions  # type: ignore[attr-defined]
    assert agent_cli.usage_error_classes([mod, alias, mod]) == (mod.exceptions.UsageError,)


def test_usage_error_classes_skips_missing_and_non_classes():
    bad = types.ModuleType("bad")
    bad.exceptions = types.SimpleNamespace(UsageError="not a class")  # type: ignore[attr-defined]
    empty = types.ModuleType("empty")
    mod = _fake_click("c")
    assert agent_cli.usage_error_classes([None, bad, empty, mod]) == (mod.exceptions.UsageError,)
    assert agent_cli.usage_error_classes([]) == ()


def test_usage_errors_include_typer_copy_and_click():
    assert typer.core._click.exceptions.UsageError in agent_cli.USAGE_ERRORS
    try:
        import click
    except ImportError:
        return
    assert click.exceptions.UsageError in agent_cli.USAGE_ERRORS
    assert len(set(agent_cli.USAGE_ERRORS)) == len(agent_cli.USAGE_ERRORS)


def test_click_modules_fallback_without_typer_copy(monkeypatch):
    fake = _fake_click("click")
    monkeypatch.delattr(typer.core, "_click")
    monkeypatch.delitem(sys.modules, "typer.core._click", raising=False)
    monkeypatch.setitem(sys.modules, "click", fake)
    assert agent_cli.click_modules() == [fake]
    assert agent_cli.usage_error_classes(agent_cli.click_modules()) == (fake.exceptions.UsageError,)


def test_click_modules_both_present(monkeypatch):
    fake = _fake_click("click")
    monkeypatch.setitem(sys.modules, "click", fake)
    assert agent_cli.click_modules() == [typer.core._click, fake]


def test_click_modules_without_click(monkeypatch):
    monkeypatch.setitem(sys.modules, "click", None)
    assert agent_cli.click_modules() == [typer.core._click]


def test_click_usage_error_of_both_copies_is_caught(strict, monkeypatch):
    fake = _fake_click("click")
    classes = agent_cli.usage_error_classes([typer.core._click, fake])
    monkeypatch.setattr(agent_cli, "USAGE_ERRORS", classes)

    def raise_click_usage_error(self, ctx, args):
        raise fake.exceptions.UsageError(f"No such option: {TOKEN}")

    monkeypatch.setattr(agent_cli.TyperCommand, "parse_args", raise_click_usage_error)
    result = runner.invoke(agent_cli.app, ["chat", TOKEN])
    assert result.exit_code == 2
    assert result.stderr == INVALID["chat"]
    _not_echoed(result, ["chat", TOKEN])


# --------------------------------------------------------------------------
# 5. usage error (exit 2) before the nesting guard (exit 1)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
@pytest.mark.parametrize(
    "args,stderr",
    [
        (["chat", TOKEN], INVALID["chat"]),
        (["ask"], INVALID["ask"]),
        (["ask", f"--x={TOKEN}", "q"], INVALID["ask"]),
        (["eval", "--dir"], INVALID["eval"]),
        (["eval", "--min-score", TOKEN], agent_app.EVAL_BAD_NAME + "\n"),
        ([TOKEN], agent_cli.UNKNOWN_COMMAND + "\n"),
        (["--bogus"], agent_cli.UNKNOWN_COMMAND + "\n"),
        (["logs"], agent_cli.UNKNOWN_COMMAND + "\n"),
    ],
)
def test_usage_error_before_nesting_guard(recorded, monkeypatch, marker, args, stderr):
    monkeypatch.setenv(marker, "1")
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert result.stderr == stderr
    assert recorded == {}


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
@pytest.mark.parametrize("args", [[], ["chat"], ["ask", "q"], ["eval"], ["eval", "a"]])
def test_valid_call_inside_session_hits_the_guard(recorded, monkeypatch, marker, args):
    monkeypatch.setenv(marker, "1")
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 1, result.output
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1
    assert recorded == {}


# --------------------------------------------------------------------------
# 6. README: whose login it is
# --------------------------------------------------------------------------


def _login_section() -> str:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    start = text.index("### `ostack-agent login` / `ostack-agent logout` (provider login)")
    end = text.index("\n### ", start + 1)
    return " ".join(text[start:end].split())


def test_readme_login_owner_and_storage():
    section = _login_section()
    assert "**Whose login this is.**" in section
    assert "Claude account of the operator who logs in (`claude auth login`" in section
    assert "per OS user, only for the `ostack-agent` user" in section
    assert "`~/.config/ostack-agent/provider-token` with mode `600`" in section


def test_readme_login_provider_and_model_visible():
    section = _login_section()
    assert "the provider and the model are shown in the start banner" in section
    assert "status bar of the full-screen chat" in section
    assert "`ostack-agent status`" in section


def test_readme_login_shared_use_needs_a_suitable_plan():
    section = _login_section()
    assert "shared use needs a plan or account whose terms allow it" in section
    assert "not a personal subscription" in section


def test_readme_documents_subcommand_usage_errors():
    text = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert "`ostack-agent chat: invalid arguments (see 'ostack-agent chat --help')` (exit 2" in text
    assert "before the nesting check below" in text


def test_agents_md_mentions_subcommand_usage_errors():
    text = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    assert (
        "every usage error of `chat`/`ask`/`eval`/`doctor`/`audit` is also exit 2 with a fixed line"
        in text
    )
