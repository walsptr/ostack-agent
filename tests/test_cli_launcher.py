"""Tests for ``ostack chat`` / ``ostack ask`` (CLI wiring of the launcher).

No real ``claude`` is ever run: ``cli.launcher_exec`` / ``cli.launcher_run``
are replaced by recording fakes here (and by hard-failing hooks in
``tests/conftest.py`` otherwise). The real :func:`launcher.preflight` runs
against a temporary deploy root with a copy of the repository profile; only
euid, user name and ``which`` are injected.
"""

import functools
import os
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import cli, launcher
from ostack_agent.cli import app
from ostack_agent.launcher import (
    LOCAL_SETTINGS_REL,
    PROFILE_REL,
    PROJECT_SETTINGS_REL,
    SECRET_ENV_VARS,
    USER_SETTINGS_REL,
)
from ostack_agent.persona import CLAUDE_CODE_PROMPT

ROOT = Path(__file__).resolve().parent.parent
REPO_PROFILE = ROOT / "runtime" / "claude-settings.json"
CLAUDE = "/opt/fake/bin/claude"
# The fixed persona argument of every claude-code launch (M5.2 item 8).
PERSONA_ARGS = ["--append-system-prompt", CLAUDE_CODE_PROMPT]

runner = CliRunner()


class Recorder:
    """Fake exec/run hook recording each call and the cwd at call time."""

    def __init__(self, returncode=0, raises=None):
        self.calls = []
        self.returncode = returncode
        self.raises = raises

    def exec_hook(self, path, argv, env):
        self.calls.append({"path": path, "argv": list(argv), "env": env, "cwd": os.getcwd()})
        if self.raises is not None:
            raise self.raises

    def run_hook(self, argv, input, cwd, env):  # noqa: A002 - mirrors subprocess.run
        self.calls.append({"argv": list(argv), "input": input, "cwd": cwd, "env": env})
        if self.raises is not None:
            raise self.raises
        return self.returncode


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    root = tmp_path / "deploy"
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / PROFILE_REL)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"platform: rhosp\ndeploy_root: {root}\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    # Fake HOME: the user settings check never looks at the real home.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # `ostack chat` changes the cwd; monkeypatch restores it after the test.
    monkeypatch.chdir(tmp_path)
    return root


def _preflight(monkeypatch, euid=1001, name="ostack-agent", which=None, **kw):
    """Real preflight with injected user and ``which``."""
    if which is None:

        def which(cmd, path=None):  # type: ignore[no-redef]
            return CLAUDE

    monkeypatch.setattr(
        cli,
        "launcher_preflight",
        functools.partial(
            launcher.preflight,
            geteuid=lambda: euid,
            username=lambda uid: name,
            which=which,
            **kw,
        ),
    )


@pytest.fixture
def hooks(monkeypatch):
    rec = Recorder()
    monkeypatch.setattr(cli, "launcher_exec", rec.exec_hook)
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    return rec


def _venv_path_prefix():
    return launcher.default_venv_bin() + os.pathsep


NOTE_LINES = (cli.CHAT_DEPRECATION_NOTE + "\n", cli.ASK_DEPRECATION_NOTE + "\n")


def after_note(stderr):
    """stderr of ``ostack chat``/``ask`` without its leading deprecation note."""
    assert stderr.startswith(NOTE_LINES), stderr
    return stderr.split("\n", 1)[1]


# --------------------------------------------------------------------------
# help
# --------------------------------------------------------------------------


def test_help_lists_chat_and_ask():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "chat" in result.output
    assert "ask" in result.output


def test_default_run_hook_no_shell_no_capture(monkeypatch):
    seen = {}

    class Proc:
        returncode = 7

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["kwargs"] = kwargs
        return Proc()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    code = cli._default_launcher_run([CLAUDE, "-p"], b"q", "/opt/deploy", {"PATH": "/x"})
    assert code == 7
    assert seen["argv"] == [CLAUDE, "-p"]
    assert seen["kwargs"] == {
        "input": b"q",
        "cwd": "/opt/deploy",
        "env": {"PATH": "/x"},
        "check": False,
    }


def test_default_exec_hook_uses_execve(monkeypatch):
    seen = []
    monkeypatch.setattr(cli.os, "execve", lambda *a: seen.append(a))
    cli._default_launcher_exec(CLAUDE, [CLAUDE], {"PATH": "/x"})
    assert seen == [(CLAUDE, [CLAUDE], {"PATH": "/x"})]


# --------------------------------------------------------------------------
# chat
# --------------------------------------------------------------------------


def test_chat_execs_claude_with_fixed_argv(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["chat"])
    assert result.exit_code == 0, result.output
    assert len(hooks.calls) == 1
    call = hooks.calls[0]
    assert call["path"] == CLAUDE and os.path.isabs(call["path"])
    assert call["argv"] == [CLAUDE, "--settings", str(deploy / PROFILE_REL), *PERSONA_ARGS]
    assert call["cwd"] == str(deploy)
    assert call["env"]["PATH"].startswith(_venv_path_prefix())
    assert result.stderr == cli.CHAT_DEPRECATION_NOTE + "\n"


def test_chat_exec_oserror_exits_1(deploy, monkeypatch):
    _preflight(monkeypatch)
    rec = Recorder(raises=PermissionError("denied"))
    monkeypatch.setattr(cli, "launcher_exec", rec.exec_hook)
    result = runner.invoke(app, ["chat"])
    assert result.exit_code == 1
    assert "cannot start claude" in result.stderr


# --------------------------------------------------------------------------
# ask
# --------------------------------------------------------------------------

QUESTION = "why is vm1 in ERROR?"


def test_ask_runs_claude_with_question_on_stdin(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["ask", QUESTION])
    assert result.exit_code == 0, result.output
    assert len(hooks.calls) == 1
    call = hooks.calls[0]
    assert call["argv"] == [CLAUDE, "-p", "--settings", str(deploy / PROFILE_REL), *PERSONA_ARGS]
    assert call["input"] == QUESTION.encode("utf-8")
    assert call["cwd"] == str(deploy)
    assert call["env"]["PATH"].startswith(_venv_path_prefix())
    assert QUESTION not in call["argv"]
    # claude's stdout is not captured or rewritten by ostack.
    assert result.stdout == ""


def test_ask_json_adds_output_format(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["ask", "--json", QUESTION])
    assert result.exit_code == 0, result.output
    assert hooks.calls[0]["argv"] == [
        CLAUDE,
        "-p",
        "--settings",
        str(deploy / PROFILE_REL),
        *PERSONA_ARGS,
        "--output-format",
        "json",
    ]


def test_ask_utf8_question(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    question = "kenapa vm1 gagal? é中"
    result = runner.invoke(app, ["ask", question])
    assert result.exit_code == 0
    assert hooks.calls[0]["input"] == question.encode("utf-8")


@pytest.mark.parametrize("returncode,expected", [(0, 0), (3, 3), (-9, 137), (-15, 143)])
def test_ask_exit_code_passthrough(deploy, monkeypatch, returncode, expected):
    _preflight(monkeypatch)
    rec = Recorder(returncode=returncode)
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    result = runner.invoke(app, ["ask", QUESTION])
    assert result.exit_code == expected
    assert len(rec.calls) == 1


def test_ask_keyboard_interrupt_exits_130(deploy, monkeypatch):
    _preflight(monkeypatch)
    rec = Recorder(raises=KeyboardInterrupt())
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    result = runner.invoke(app, ["ask", QUESTION])
    assert result.exit_code == 130


def test_ask_run_oserror_exits_1(deploy, monkeypatch):
    _preflight(monkeypatch)
    rec = Recorder(raises=FileNotFoundError("gone"))
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    result = runner.invoke(app, ["ask", QUESTION])
    assert result.exit_code == 1
    assert "cannot start claude" in result.stderr


@pytest.mark.parametrize(
    "question",
    ["--dangerously-skip-permissions", "-p --permission-mode x", "--settings /tmp/x.json"],
)
def test_ask_option_like_question_only_on_stdin(deploy, hooks, monkeypatch, question):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["ask", "--", question])
    assert result.exit_code == 0, result.output
    call = hooks.calls[0]
    assert call["argv"] == [CLAUDE, "-p", "--settings", str(deploy / PROFILE_REL), *PERSONA_ARGS]
    assert not any(question in arg for arg in call["argv"])
    for word in question.split():
        if word.startswith("-") and word not in ("-p", "--settings", "--append-system-prompt"):
            assert word not in call["argv"]
    assert call["input"] == question.encode("utf-8")


def test_ask_option_like_question_without_dashdash_is_rejected(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["ask", "--dangerously-skip-permissions"])
    assert result.exit_code == 2
    assert hooks.calls == []


@pytest.mark.parametrize("question", ["", "   ", "\n\t"])
def test_ask_empty_question_exits_2(deploy, hooks, monkeypatch, question):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["ask", "--", question])
    assert result.exit_code == 2
    assert "question is empty" in result.stderr
    assert hooks.calls == []


def test_ask_too_long_question_exits_2_without_echo(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    question = "secretword " * 800  # 8800 characters
    result = runner.invoke(app, ["ask", question])
    assert result.exit_code == 2
    assert "too long" in result.stderr
    assert "secretword" not in result.output
    assert hooks.calls == []


def test_ask_max_length_question_accepted(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    question = "x" * cli.MAX_QUESTION_LEN
    result = runner.invoke(app, ["ask", question])
    assert result.exit_code == 0
    assert len(hooks.calls) == 1


def test_ask_non_utf8_question_exits_2(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["ask", "bad \udcff byte"])
    assert result.exit_code == 2
    assert "not valid UTF-8" in result.stderr
    assert hooks.calls == []


def test_ask_has_no_passthrough_options(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    result = runner.invoke(app, ["ask", "--permission-mode", "x", QUESTION])
    assert result.exit_code == 2
    assert hooks.calls == []


def test_ask_ignores_env_for_argv(deploy, hooks, monkeypatch):
    _preflight(monkeypatch)
    monkeypatch.setenv("CLAUDE_ARGS", "--dangerously-skip-permissions")
    monkeypatch.setenv("OSTACK_CLAUDE_ARGS", "--dangerously-skip-permissions")
    result = runner.invoke(app, ["ask", QUESTION])
    assert result.exit_code == 0
    assert hooks.calls[0]["argv"] == [
        CLAUDE,
        "-p",
        "--settings",
        str(deploy / PROFILE_REL),
        *PERSONA_ARGS,
    ]


# --------------------------------------------------------------------------
# hardening: secret env variables, user settings warning, project settings
# --------------------------------------------------------------------------

COMMANDS = [["chat"], ["ask", QUESTION]]


def _secret_value(name):
    return "s3cr3t-value-" + name.lower()


@pytest.mark.parametrize("args", COMMANDS)
def test_secret_env_removed_and_named_only(deploy, hooks, monkeypatch, args):
    _preflight(monkeypatch)
    for name in SECRET_ENV_VARS:
        monkeypatch.setenv(name, _secret_value(name))
    monkeypatch.setenv("OS_CLOUD", "reader-cloud")
    monkeypatch.setenv("OS_REGION_NAME", "regionOne")
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    env = hooks.calls[0]["env"]
    for name in SECRET_ENV_VARS:
        assert name not in env
        value = _secret_value(name)
        assert not any(value in v for v in env.values())
        assert value not in result.stderr
        assert value not in result.stdout
        assert name in result.stderr
    assert env["OS_CLOUD"] == "reader-cloud"
    assert env["OS_REGION_NAME"] == "regionOne"
    # The process environment is not changed.
    assert os.environ["OS_PASSWORD"] == _secret_value("OS_PASSWORD")
    warnings = [line for line in result.stderr.splitlines() if "not passing" in line]
    assert len(warnings) == 1 and warnings[0].startswith("WARNING: ")


@pytest.mark.parametrize("args", COMMANDS)
def test_no_secret_warning_without_secret_env(deploy, hooks, monkeypatch, args):
    _preflight(monkeypatch)
    monkeypatch.setenv("OS_CLOUD", "reader-cloud")
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "not passing" not in result.stderr
    assert hooks.calls[0]["env"]["OS_CLOUD"] == "reader-cloud"


@pytest.mark.parametrize("args", COMMANDS)
def test_user_settings_warning_printed_before_launch(deploy, monkeypatch, tmp_path, args):
    home = tmp_path / "home"
    (home / ".claude").mkdir()
    (home / USER_SETTINGS_REL).write_text(
        '{"permissions": {"allow": ["Bash(ZZ-user-ZZ:*)"]}}', encoding="utf-8"
    )
    _preflight(monkeypatch)
    seen = {}

    def hook(*a, **k):
        # Recorded at launch time: the warning must already be printed.
        seen["launched"] = True
        return 0

    monkeypatch.setattr(cli, "launcher_exec", hook)
    monkeypatch.setattr(cli, "launcher_run", hook)
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert seen == {"launched": True}
    assert "WARNING" in result.stderr
    assert str(home / USER_SETTINGS_REL) in result.stderr
    assert "ZZ-user-ZZ" not in result.output


@pytest.mark.parametrize("args", COMMANDS)
def test_user_settings_harmless_no_warning(deploy, hooks, monkeypatch, tmp_path, args):
    home = tmp_path / "home"
    (home / ".claude").mkdir()
    (home / USER_SETTINGS_REL).write_text('{"theme":"auto"}', encoding="utf-8")
    _preflight(monkeypatch)
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "settings.json" not in result.stderr


@pytest.mark.parametrize("args", COMMANDS)
def test_user_settings_absent_no_warning(deploy, hooks, monkeypatch, args):
    _preflight(monkeypatch)
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert after_note(result.stderr) == ""


@pytest.mark.parametrize("args", COMMANDS)
def test_project_settings_identical_copy_launches(deploy, hooks, monkeypatch, args):
    shutil.copyfile(REPO_PROFILE, deploy / PROJECT_SETTINGS_REL)
    _preflight(monkeypatch)
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert len(hooks.calls) == 1


# --------------------------------------------------------------------------
# preflight failures: one test per check, for chat and ask
# --------------------------------------------------------------------------


def _assert_refused(result, hooks, text):
    assert result.exit_code == 1, result.output
    assert text in result.stderr
    assert after_note(result.stderr).startswith("ostack: ")
    assert hooks.calls == []


@pytest.mark.parametrize("args", COMMANDS)
def test_no_claude_on_path(deploy, hooks, monkeypatch, tmp_path, args):
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    _preflight(
        monkeypatch,
        which=shutil.which,
        environ={"PATH": str(empty)},
        venv_bin=str(empty),
    )
    _assert_refused(runner.invoke(app, args), hooks, "claude CLI not found on PATH")


@pytest.mark.parametrize("args", COMMANDS)
def test_profile_missing(deploy, hooks, monkeypatch, args):
    (deploy / PROFILE_REL).unlink()
    _preflight(monkeypatch)
    _assert_refused(runner.invoke(app, args), hooks, "runtime profile not found")


@pytest.mark.parametrize("args", COMMANDS)
def test_profile_hash_mismatch(deploy, hooks, monkeypatch, args):
    profile = deploy / PROFILE_REL
    profile.write_bytes(profile.read_bytes() + b"\n")
    _preflight(monkeypatch)
    _assert_refused(runner.invoke(app, args), hooks, "sha256 mismatch")


@pytest.mark.parametrize("args", COMMANDS)
def test_local_settings_present(deploy, hooks, monkeypatch, args):
    (deploy / LOCAL_SETTINGS_REL).write_text("{}", encoding="utf-8")
    _preflight(monkeypatch)
    _assert_refused(runner.invoke(app, args), hooks, "settings.local.json exists")


@pytest.mark.parametrize("args", COMMANDS)
def test_project_settings_different_refused(deploy, hooks, monkeypatch, args):
    (deploy / PROJECT_SETTINGS_REL).write_text('{"marker": "ZZ-proj-ZZ"}', encoding="utf-8")
    _preflight(monkeypatch)
    result = runner.invoke(app, args)
    _assert_refused(result, hooks, "not an exact copy of the runtime profile")
    assert "ZZ-proj-ZZ" not in result.output


@pytest.mark.parametrize("args", COMMANDS)
def test_project_settings_symlink_refused(deploy, hooks, monkeypatch, args):
    (deploy / PROJECT_SETTINGS_REL).symlink_to(deploy / PROFILE_REL)
    _preflight(monkeypatch)
    _assert_refused(runner.invoke(app, args), hooks, "not an exact copy")


@pytest.mark.parametrize("args", COMMANDS)
def test_refuses_euid_0(deploy, hooks, monkeypatch, args):
    _preflight(monkeypatch, euid=0, name="ostack-agent")
    _assert_refused(runner.invoke(app, args), hooks, "refusing to run as root")


@pytest.mark.parametrize("args", COMMANDS)
def test_refuses_stack_user(deploy, hooks, monkeypatch, args):
    _preflight(monkeypatch, name="stack")
    _assert_refused(runner.invoke(app, args), hooks, "refusing to run as user 'stack'")


@pytest.mark.parametrize("args", COMMANDS)
def test_allow_user_root_refused(deploy, hooks, monkeypatch, args):
    _preflight(monkeypatch, euid=0, name="root")
    argv = [args[0], "--allow-user", "root"] + args[1:]
    _assert_refused(runner.invoke(app, argv), hooks, "allow_user cannot allow root")


@pytest.mark.parametrize("args", COMMANDS)
def test_allow_user_stack_warns_and_launches(deploy, hooks, monkeypatch, args):
    _preflight(monkeypatch, name="stack")
    argv = [args[0], "--allow-user", "stack"] + args[1:]
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    assert "WARNING" in result.stderr and "lab tests only" in result.stderr
    assert len(hooks.calls) == 1


@pytest.mark.parametrize("args", COMMANDS)
def test_invalid_config_exits_1(deploy, hooks, monkeypatch, tmp_path, args):
    bad = tmp_path / "bad.yaml"
    bad.write_text("deploy_root: relative/path\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(bad))
    _preflight(monkeypatch)
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert "deploy_root" in result.stderr
    assert hooks.calls == []


@pytest.mark.parametrize("args", COMMANDS)
def test_missing_config_file_exits_1(deploy, hooks, monkeypatch, tmp_path, args):
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    _preflight(monkeypatch)
    result = runner.invoke(app, args)
    assert result.exit_code == 1
    assert hooks.calls == []


# --------------------------------------------------------------------------
# conftest guard
# --------------------------------------------------------------------------


def test_conftest_hooks_fail_hard(deploy, monkeypatch):
    # Without a recording fake the autouse hooks refuse to start claude.
    _preflight(monkeypatch)
    for args in COMMANDS:
        with pytest.raises(pytest.fail.Exception, match="real claude"):
            runner.invoke(app, args)
