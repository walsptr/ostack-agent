"""Tests for ostack_agent.launcher (preflight checks, fixed argv and env).

No real ``claude`` is ever run: euid, user name and ``which`` are
injected; the deploy root is a temporary directory with a copy of the
repository runtime profile.
"""

import ast
import dataclasses
import hashlib
import inspect
import os
import re
import shutil
import sys
from pathlib import Path

import pytest

from ostack_agent import launcher
from ostack_agent.launcher import (
    LOCAL_SETTINGS_REL,
    PROFILE_REL,
    PROFILE_SHA256,
    SKILLS_REL,
    LaunchError,
    Preflight,
    ask_argv,
    chat_argv,
    launch_env,
    preflight,
)

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
REPO_PROFILE = ROOT / "runtime" / "claude-settings.json"
CLAUDE = "/opt/fake/bin/claude"
VENV_BIN = "/opt/venv/bin"

FORBIDDEN_FLAGS = (
    "--dangerously-skip-permissions",
    "--permission-mode",
    "--add-dir",
    "--allowedTools",
    "--allowed-tools",
)


@pytest.fixture
def deploy(tmp_path):
    root = tmp_path / "deploy"
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / PROFILE_REL)
    return root


class FakeWhich:
    def __init__(self, result=CLAUDE):
        self.result = result
        self.calls = []

    def __call__(self, cmd, mode=os.F_OK | os.X_OK, path=None):
        self.calls.append((cmd, path))
        return self.result


def run(deploy_root, allow_user=None, euid=1001, name="ostack-agent", which=None, **kw):
    kw.setdefault("environ", {"PATH": "/usr/bin:/bin", "HOME": "/home/x"})
    kw.setdefault("venv_bin", VENV_BIN)
    return preflight(
        None if deploy_root is None else str(deploy_root),
        allow_user,
        geteuid=lambda: euid,
        username=lambda uid: name,
        which=which if which is not None else FakeWhich(),
        **kw,
    )


# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------


def test_constants():
    assert PROFILE_REL == "runtime/claude-settings.json"
    assert SKILLS_REL == ".claude/skills"
    assert LOCAL_SETTINGS_REL == ".claude/settings.local.json"


def test_profile_hash_matches_repo_profile():
    assert hashlib.sha256(REPO_PROFILE.read_bytes()).hexdigest() == PROFILE_SHA256


# --------------------------------------------------------------------------
# success
# --------------------------------------------------------------------------


def test_preflight_ok(deploy):
    which = FakeWhich()
    pre = run(deploy, which=which)
    assert isinstance(pre, Preflight)
    assert pre.claude == CLAUDE
    assert pre.deploy_root == str(deploy)
    assert pre.profile == str(deploy / PROFILE_REL)
    assert os.path.isabs(pre.profile) and os.path.isabs(pre.deploy_root)
    assert pre.warning is None
    # claude is looked up on the PATH that will be used (venv bin first).
    assert which.calls == [("claude", VENV_BIN + os.pathsep + "/usr/bin:/bin")]


def test_preflight_result_is_frozen(deploy):
    pre = run(deploy)
    with pytest.raises(dataclasses.FrozenInstanceError):
        pre.claude = "/opt/other/claude"  # type: ignore[misc]


def test_preflight_default_deploy_root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    root = home / "ostack-agent"
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / PROFILE_REL)
    monkeypatch.setenv("HOME", str(home))
    pre = run(None)
    assert pre.deploy_root == str(root)


def test_preflight_real_read_profile_default(deploy):
    # The default reader (O_NOFOLLOW, fstat) accepts the real profile.
    assert run(deploy).profile.endswith(PROFILE_REL)


# --------------------------------------------------------------------------
# failures: one test per check
# --------------------------------------------------------------------------


def test_claude_not_found(deploy):
    with pytest.raises(LaunchError, match="claude CLI not found"):
        run(deploy, which=FakeWhich(None))


def test_claude_relative_path_rejected(deploy):
    with pytest.raises(LaunchError, match="relative"):
        run(deploy, which=FakeWhich("bin/claude"))


def test_deploy_root_missing(tmp_path):
    with pytest.raises(LaunchError, match="deploy root is not a directory"):
        run(tmp_path / "nope")


def test_deploy_root_is_file(tmp_path):
    f = tmp_path / "file"
    f.write_text("x", encoding="utf-8")
    with pytest.raises(LaunchError, match="deploy root is not a directory"):
        run(f)


def test_deploy_root_relative(tmp_path):
    with pytest.raises(LaunchError, match="absolute"):
        run("relative/dir")


def test_skills_missing(deploy):
    shutil.rmtree(deploy / SKILLS_REL)
    with pytest.raises(LaunchError, match="skills directory"):
        run(deploy)


def test_skills_not_dir(deploy):
    shutil.rmtree(deploy / SKILLS_REL)
    (deploy / SKILLS_REL).write_text("x", encoding="utf-8")
    with pytest.raises(LaunchError, match="skills directory"):
        run(deploy)


def test_profile_missing(deploy):
    (deploy / PROFILE_REL).unlink()
    with pytest.raises(LaunchError, match="runtime profile not found"):
        run(deploy)


def test_profile_not_regular_file(deploy):
    (deploy / PROFILE_REL).unlink()
    (deploy / PROFILE_REL).mkdir()
    with pytest.raises(LaunchError, match="not a regular file"):
        run(deploy)


def test_profile_symlink_rejected_even_if_target_matches(deploy, tmp_path):
    target = tmp_path / "real-profile.json"
    shutil.copyfile(REPO_PROFILE, target)
    (deploy / PROFILE_REL).unlink()
    (deploy / PROFILE_REL).symlink_to(target)
    with pytest.raises(LaunchError, match="symlink"):
        run(deploy)


def test_profile_hash_mismatch_message_has_no_content(deploy):
    marker = "ZZ-content-marker-ZZ"
    (deploy / PROFILE_REL).write_text(
        '{"permissions": {"allow": ["Bash(*)"]}, "x": "' + marker + '"}', encoding="utf-8"
    )
    with pytest.raises(LaunchError, match="sha256 mismatch") as info:
        run(deploy)
    assert marker not in str(info.value)
    assert "Bash(*)" not in str(info.value)


def test_profile_read_error(deploy):
    def boom(path):
        raise PermissionError("denied")

    with pytest.raises(LaunchError, match="cannot read runtime profile"):
        run(deploy, read_profile=boom)


def test_profile_too_large(deploy, monkeypatch):
    monkeypatch.setattr(launcher, "MAX_PROFILE_BYTES", 10)
    with pytest.raises(LaunchError, match="too large"):
        run(deploy)


def test_local_settings_present(deploy):
    (deploy / LOCAL_SETTINGS_REL).write_text("{}", encoding="utf-8")
    with pytest.raises(LaunchError, match="settings.local.json exists"):
        run(deploy)


def test_local_settings_broken_symlink(deploy):
    (deploy / LOCAL_SETTINGS_REL).symlink_to(deploy / "does-not-exist")
    with pytest.raises(LaunchError, match="settings.local.json exists"):
        run(deploy)


def test_root_refused(deploy):
    with pytest.raises(LaunchError, match="root"):
        run(deploy, euid=0, name="root")


@pytest.mark.parametrize("allow", ["root", "ostack-agent", "stack", "anything"])
def test_root_refused_with_any_allow_user(deploy, allow):
    with pytest.raises(LaunchError, match="root"):
        run(deploy, allow_user=allow, euid=0, name="root")


def test_root_name_with_nonzero_euid_refused(deploy):
    with pytest.raises(LaunchError, match="root"):
        run(deploy, euid=1001, name="root")


def test_stack_refused(deploy):
    with pytest.raises(LaunchError, match="'stack'"):
        run(deploy, name="stack")


def test_allow_user_stack_allows_stack_with_warning(deploy):
    pre = run(deploy, allow_user="stack", name="stack")
    assert pre.warning and "WARNING" in pre.warning and "stack" in pre.warning


def test_allow_user_other_does_not_open_stack(deploy):
    with pytest.raises(LaunchError, match="'stack'"):
        run(deploy, allow_user="other", name="stack")


def test_allow_user_is_exact_match(deploy):
    with pytest.raises(LaunchError, match="'stack'"):
        run(deploy, allow_user="Stack", name="stack")
    with pytest.raises(LaunchError, match="'stack'"):
        run(deploy, allow_user="stack ", name="stack")


def test_allow_user_root_always_error(deploy):
    with pytest.raises(LaunchError, match="cannot allow root"):
        run(deploy, allow_user="root", name="ostack-agent")


def test_allow_user_empty_error(deploy):
    with pytest.raises(LaunchError):
        run(deploy, allow_user="", name="stack")


def test_allow_user_not_matching_normal_user_no_warning(deploy):
    assert run(deploy, allow_user="other").warning is None


def test_user_checked_before_filesystem(tmp_path):
    # A refused user fails even when nothing else is set up.
    with pytest.raises(LaunchError, match="'stack'"):
        run(tmp_path / "nope", name="stack")


# --------------------------------------------------------------------------
# argv
# --------------------------------------------------------------------------


@pytest.fixture
def pre():
    return Preflight(claude=CLAUDE, profile="/d/" + PROFILE_REL, deploy_root="/d")


def test_chat_argv(pre):
    assert chat_argv(pre) == [CLAUDE, "--settings", "/d/" + PROFILE_REL]


def test_ask_argv(pre):
    assert ask_argv(pre, False) == [CLAUDE, "-p", "--settings", "/d/" + PROFILE_REL]
    assert ask_argv(pre) == ask_argv(pre, False)


def test_ask_argv_json(pre):
    assert ask_argv(pre, True) == [
        CLAUDE,
        "-p",
        "--settings",
        "/d/" + PROFILE_REL,
        "--output-format",
        "json",
    ]


def test_argv_builders_take_no_question():
    assert list(inspect.signature(chat_argv).parameters) == ["pre"]
    assert list(inspect.signature(ask_argv).parameters) == ["pre", "json_out"]


@pytest.mark.parametrize("json_out", [False, True])
def test_argv_never_has_forbidden_flags(pre, json_out):
    for argv in (chat_argv(pre), ask_argv(pre, json_out)):
        for flag in FORBIDDEN_FLAGS:
            assert not any(a == flag or a.startswith(flag + "=") for a in argv)
        assert argv.count("--settings") == 1


def test_source_reads_no_extra_args_env():
    source = (PKG / "launcher.py").read_text(encoding="utf-8")
    assert "CLAUDE_ARGS" not in source
    tree = ast.parse(source)
    # The only environment variable name used as a string literal is PATH.
    env_like = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"[A-Z][A-Z0-9_]+", node.value)
    }
    assert env_like <= {"PATH"}
    assert "getenv" not in source
    # Every option-like string literal is one of the fixed argv options.
    options = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("-")
    }
    assert options == {"-p", "--settings", "--output-format"}


# --------------------------------------------------------------------------
# env
# --------------------------------------------------------------------------


def test_launch_env_prepends_venv_bin():
    environ = {"PATH": "/usr/bin:/bin", "LANG": "C"}
    env = launch_env(environ, "/v/bin")
    assert env["PATH"] == "/v/bin" + os.pathsep + "/usr/bin:/bin"
    assert env["LANG"] == "C"
    assert environ == {"PATH": "/usr/bin:/bin", "LANG": "C"}
    assert env is not environ


@pytest.mark.parametrize("environ", [{}, {"PATH": ""}])
def test_launch_env_empty_path(environ):
    before = dict(environ)
    assert launch_env(environ, "/v/bin")["PATH"] == "/v/bin"
    assert environ == before


def test_launch_env_default_venv_bin_is_executable_dir(monkeypatch):
    monkeypatch.setattr(sys, "executable", "/venv/bin/python3")
    assert launch_env({"PATH": "/usr/bin"})["PATH"] == "/venv/bin" + os.pathsep + "/usr/bin"


def test_default_venv_bin_does_not_resolve_symlinks(tmp_path, monkeypatch):
    real = tmp_path / "real" / "python3"
    real.parent.mkdir()
    real.write_text("", encoding="utf-8")
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python3").symlink_to(real)
    monkeypatch.setattr(sys, "executable", str(venv_bin / "python3"))
    assert launcher.default_venv_bin() == str(venv_bin)


# --------------------------------------------------------------------------
# imports
# --------------------------------------------------------------------------

STDLIB_ALLOWED = {
    "hashlib",
    "os",
    "pwd",
    "shutil",
    "stat",
    "sys",
    "dataclasses",
    "typing",
}


def _imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                names.add("." * node.level + (node.module or ""))
                names.update(
                    "." * node.level + alias.name for alias in node.names if not node.module
                )
            else:
                mod = node.module or ""
                names.add(mod)
                names.update(f"{mod}.{alias.name}" for alias in node.names)
    return names


def test_launcher_imports_only_stdlib_and_config():
    for name in _imports(PKG / "launcher.py"):
        top = name.split(".")[0]
        if top == "ostack_agent":
            assert name in ("ostack_agent", "ostack_agent.config") or name.startswith(
                "ostack_agent.config."
            ), name
        else:
            assert top in STDLIB_ALLOWED, name


def test_only_cli_imports_launcher():
    offenders = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel in ("cli.py", "launcher.py"):
            continue
        for name in _imports(path):
            if name.endswith("launcher") or ".launcher." in name or name == ".launcher":
                offenders.append((rel, name))
    assert offenders == []
