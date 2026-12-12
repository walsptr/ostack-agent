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
    AUTOUPDATE_ENV_VARS,
    CLAUDE_INSTALL_REL,
    LOCAL_SETTINGS_REL,
    NESTED_ENV_VARS,
    PROFILE_REL,
    PROFILE_SHA256,
    PROJECT_SETTINGS_REL,
    SECRET_ENV_VARS,
    SKILLS_REL,
    USER_SETTINGS_REL,
    LaunchError,
    Preflight,
    ask_argv,
    chat_argv,
    launch_env,
    preflight,
    secret_env_names,
)
from ostack_agent.persona import CLAUDE_CODE_PROMPT

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
REPO_PROFILE = ROOT / "runtime" / "claude-settings.json"
CLAUDE = "/opt/fake/bin/claude"
PERSONA_ARGS = ["--append-system-prompt", CLAUDE_CODE_PROMPT]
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


@pytest.fixture
def home(tmp_path):
    """Fake home directory (the real home is never read)."""
    path = tmp_path / "home"
    path.mkdir()
    return path


def run(deploy_root, allow_user=None, euid=1001, name="ostack-agent", which=None, **kw):
    # HOME points to a directory that does not exist unless a test passes one.
    kw.setdefault("environ", {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent/fake-home"})
    kw.setdefault("home_dir", lambda uid: "/nonexistent/passwd-home")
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
    assert PROJECT_SETTINGS_REL == ".claude/settings.json"
    assert USER_SETTINGS_REL == ".claude/settings.json"
    for name in ("OS_PASSWORD", "OS_TOKEN", "OS_AUTH_TOKEN", "OS_APPLICATION_CREDENTIAL_SECRET"):
        assert name in SECRET_ENV_VARS
    assert "OS_CLOUD" not in SECRET_ENV_VARS
    assert isinstance(SECRET_ENV_VARS, tuple)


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
    assert pre.warnings == ()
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


# --------------------------------------------------------------------------
# project .claude/settings.json: only an exact copy of the profile
# --------------------------------------------------------------------------


def test_project_settings_absent_ok(deploy):
    assert not (deploy / PROJECT_SETTINGS_REL).exists()
    assert run(deploy).warnings == ()


def test_project_settings_identical_copy_ok(deploy):
    shutil.copyfile(REPO_PROFILE, deploy / PROJECT_SETTINGS_REL)
    assert run(deploy).profile == str(deploy / PROFILE_REL)


def test_project_settings_different_content_refused_without_content(deploy):
    marker = "ZZ-project-marker-ZZ"
    (deploy / PROJECT_SETTINGS_REL).write_text(
        '{"permissions": {"allow": ["Bash(*)"]}, "x": "' + marker + '"}', encoding="utf-8"
    )
    with pytest.raises(LaunchError, match="not an exact copy of the runtime profile") as info:
        run(deploy)
    assert marker not in str(info.value)
    assert "Bash(*)" not in str(info.value)


def test_project_settings_one_byte_more_refused(deploy):
    (deploy / PROJECT_SETTINGS_REL).write_bytes(REPO_PROFILE.read_bytes() + b"\n")
    with pytest.raises(LaunchError, match="not an exact copy"):
        run(deploy)


def test_project_settings_symlink_to_identical_copy_refused(deploy, tmp_path):
    target = tmp_path / "copy.json"
    shutil.copyfile(REPO_PROFILE, target)
    (deploy / PROJECT_SETTINGS_REL).symlink_to(target)
    with pytest.raises(LaunchError, match="not an exact copy"):
        run(deploy)


def test_project_settings_symlink_to_profile_refused(deploy):
    (deploy / PROJECT_SETTINGS_REL).symlink_to(deploy / PROFILE_REL)
    with pytest.raises(LaunchError, match="not an exact copy"):
        run(deploy)


def test_project_settings_broken_symlink_refused(deploy):
    (deploy / PROJECT_SETTINGS_REL).symlink_to(deploy / "does-not-exist")
    with pytest.raises(LaunchError, match="not an exact copy"):
        run(deploy)


def test_project_settings_directory_refused(deploy):
    (deploy / PROJECT_SETTINGS_REL).mkdir()
    with pytest.raises(LaunchError, match="not an exact copy"):
        run(deploy)


def test_project_settings_read_error_refused(deploy):
    shutil.copyfile(REPO_PROFILE, deploy / PROJECT_SETTINGS_REL)
    project = str(deploy / PROJECT_SETTINGS_REL)

    def reader(path):
        if path == project:
            raise PermissionError("denied")
        return launcher._read_profile(path)

    with pytest.raises(LaunchError, match="cannot check"):
        run(deploy, read_profile=reader)


def test_project_settings_too_large_refused(deploy, monkeypatch):
    (deploy / PROJECT_SETTINGS_REL).write_bytes(b" " * 64)
    real_read = launcher._read_profile

    def reader(path):
        # The profile is read first with the normal cap; then lower the cap.
        if not path.endswith(PROFILE_REL):
            monkeypatch.setattr(launcher, "MAX_PROFILE_BYTES", 10)
        return real_read(path)

    with pytest.raises(LaunchError, match="too large"):
        run(deploy, read_profile=reader)


# --------------------------------------------------------------------------
# user ~/.claude/settings.json: warning only (fake HOME)
# --------------------------------------------------------------------------


def _env_with_home(home):
    return {"PATH": "/usr/bin:/bin", "HOME": str(home)}


def test_user_settings_absent_no_warning(deploy, home):
    assert run(deploy, environ=_env_with_home(home)).warnings == ()


RISKY_ALLOW = '{"permissions": {"allow": ["Bash(ssh:*)"]}}'
WARNING_TAIL = (
    "exists; Claude Code merges it with the runtime profile and "
    "its allow rules can widen the permissions; keep no allow rules there"
)


def _write_user_settings(home, content):
    (home / ".claude").mkdir(exist_ok=True)
    path = home / USER_SETTINGS_REL
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _expected_warning(home):
    return f"WARNING: {home / USER_SETTINGS_REL} {WARNING_TAIL}"


@pytest.mark.parametrize(
    "content",
    [
        '{"theme":"auto"}',
        "{}",
        '{"permissions":{}}',
        '{"permissions":{"allow":[],"additionalDirectories":[]}}',
        '{"permissions":{"deny":["Bash(rm:*)"]}}',
        '{"permissions":{"defaultMode":"default"}}',
        '{"permissions":{"disableBypassPermissionsMode":"disable"}}',
        '{"permissions":{"ask":["Bash(ostack:*)"],"deny":[]}}',
        '{"$schema":"https://json.schemastore.org/claude-code-settings.json","theme":"dark"}',
        '{"theme":"dark","permissions":{"allow":[],"deny":[],"ask":[]}}',
        ' \n{"theme": "auto"}\n',
    ],
)
def test_user_settings_harmless_no_warning(deploy, home, content):
    _write_user_settings(home, content)
    assert run(deploy, environ=_env_with_home(home)).warnings == ()


@pytest.mark.parametrize(
    "content",
    [
        RISKY_ALLOW,
        '{"permissions":{"allow":"Bash"}}',
        '{"permissions":{"allow":{}}}',
        '{"permissions":{"allow":null}}',
        '{"permissions":{"additionalDirectories":["/"]}}',
        '{"permissions":{"additionalDirectories":"/"}}',
        '{"permissions":{"defaultMode":"bypassPermissions"}}',
        '{"permissions":{"defaultMode":"acceptEdits"}}',
        '{"permissions":{"defaultMode":null}}',
        '{"permissions":{"defaultMode":"Default"}}',
        '{"permissions":[]}',
        '{"permissions":null}',
        '{"permissions":"allow"}',
        '{"hooks":{}}',
        '{"hooks":{"PreToolUse":[]}}',
        '{"apiKeyHelper":"/bin/true"}',
        '{"env":{}}',
        '{"env":{"PATH":"/tmp"}}',
        '{"theme":"auto","permissions":{"deny":[]},"env":null}',
        '{"permissions":{"disableBypassPermissionsMode":"enable"}}',
        '{"permissions":{"disableBypassPermissionsMode":true}}',
        '{"permissions":{"unknownSubkey":[]}}',
        '{"permissions":{"allowedTools":["Bash"]}}',
        '{"statusLine":{"type":"command","command":"/bin/true"}}',
        '{"enabledPlugins":{"x@y":true}}',
        '{"extraKnownMarketplaces":{}}',
        '{"enableAllProjectMcpServers":true}',
        '{"enabledMcpjsonServers":["x"]}',
        '{"otelHeadersHelper":"/bin/true"}',
        '{"awsAuthRefresh":"/bin/true"}',
        '{"awsCredentialExport":"/bin/true"}',
        '{"model":"x"}',
        '{"theme":"auto","someUnknownKey":1}',
        # duplicate keys: parsers could disagree on which value wins
        '{"permissions":{"allow":["Bash"]},"permissions":{}}',
        '{"permissions":{"allow":["Bash"],"allow":[]}}',
    ],
)
def test_user_settings_risky_warns(deploy, home, content):
    _write_user_settings(home, content)
    assert run(deploy, environ=_env_with_home(home)).warnings == (_expected_warning(home),)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"{",
        b"not json",
        b"[]",
        b"null",
        b'"text"',
        b"42",
        b'{"theme":"auto"} {}',
        b'\xff\xfe{"theme":"auto"}',
        b'{"theme":"\xe9"}',
        b'\xef\xbb\xbf{"theme":"auto"}',
        b"[" * 50000,
    ],
)
def test_user_settings_unparsable_warns(deploy, home, content):
    _write_user_settings(home, content)
    assert run(deploy, environ=_env_with_home(home)).warnings == (_expected_warning(home),)


def test_user_settings_risky_warning_has_no_content(deploy, home):
    marker = "ZZ-user-marker-ZZ"
    _write_user_settings(
        home,
        '{"permissions":{"allow":["Bash(' + marker + ':*)"],"defaultMode":"' + marker + '"},'
        '"env":{"' + marker + '":"' + marker + '"},"apiKeyHelper":"' + marker + '"}',
    )
    pre = run(deploy, environ=_env_with_home(home))
    assert len(pre.warnings) == 1
    warning = pre.warnings[0]
    assert warning.startswith("WARNING: ")
    assert str(home / USER_SETTINGS_REL) in warning
    assert marker not in warning


@pytest.mark.parametrize(
    "content",
    [
        '{"autoUpdatesChannel":"stable"}',
        '{"autoUpdatesChannel":"latest"}',
        '{"spinnerTipsEnabled":false}',
        '{"spinnerTipsEnabled":true}',
        '{"autoUpdatesChannel":"stable","spinnerTipsEnabled":false}',
        '{"$schema":"https://json.schemastore.org/claude-code-settings.json","theme":"dark",'
        '"autoUpdatesChannel":"stable","permissions":{"deny":[]}}',
        '{"theme":"auto","spinnerTipsEnabled":true,"permissions":{"allow":[],"ask":[]}}',
    ],
)
def test_user_settings_inert_cli_keys_no_warning(deploy, home, content):
    assert launcher.user_settings_risky(content.encode("utf-8")) is False
    _write_user_settings(home, content)
    assert run(deploy, environ=_env_with_home(home)).warnings == ()


@pytest.mark.parametrize(
    "content",
    [
        '{"autoUpdatesChannel":"beta"}',
        '{"autoUpdatesChannel":""}',
        '{"autoUpdatesChannel":"Stable"}',
        '{"autoUpdatesChannel":1}',
        '{"autoUpdatesChannel":null}',
        '{"autoUpdatesChannel":true}',
        '{"autoUpdatesChannel":["stable"]}',
        '{"autoUpdatesChannel":{"a":1}}',
        '{"spinnerTipsEnabled":1}',
        '{"spinnerTipsEnabled":0}',
        '{"spinnerTipsEnabled":"true"}',
        '{"spinnerTipsEnabled":null}',
        '{"autoUpdatesChannel":"stable","autoUpdatesChannel":"stable"}',
        '{"spinnerTipsEnabled":false,"spinnerTipsEnabled":false}',
        '{"autoUpdatesChannel":"stable","hooks":{}}',
        '{"autoUpdatesChannel":"stable","env":{}}',
        '{"autoUpdatesChannel":"stable","model":"x"}',
        '{"autoUpdatesChannel":"stable","someUnknownKey":1}',
        '{"spinnerTipsEnabled":false,"permissions":{"allow":["Bash"]}}',
    ],
)
def test_user_settings_inert_cli_keys_bad_value_warns(deploy, home, content):
    assert launcher.user_settings_risky(content.encode("utf-8")) is True
    _write_user_settings(home, content)
    assert run(deploy, environ=_env_with_home(home)).warnings == (_expected_warning(home),)


def test_user_settings_accepted_top_level_keys_locked():
    accepted = set(launcher.HARMLESS_USER_SETTINGS_KEYS) | {
        key for key, _ in launcher.INERT_USER_SETTINGS_VALUES
    }
    assert accepted == {
        "$schema",
        "theme",
        "permissions",
        "autoUpdatesChannel",
        "spinnerTipsEnabled",
    }
    for key in (
        "model",
        "env",
        "hooks",
        "apiKeyHelper",
        "statusLine",
        "outputStyle",
        "enabledPlugins",
    ):
        assert key not in accepted
        content = '{"autoUpdatesChannel":"stable","' + key + '":"x"}'
        assert launcher.user_settings_risky(content.encode("utf-8")) is True


def test_user_settings_invalid_inert_value_warning_has_no_content(deploy, home):
    marker = "ZZ-user-marker-ZZ"
    _write_user_settings(home, '{"autoUpdatesChannel":"' + marker + '"}')
    (warning,) = run(deploy, environ=_env_with_home(home)).warnings
    assert warning == _expected_warning(home)
    assert marker not in warning


def test_user_settings_unparsable_warning_has_no_content(deploy, home):
    marker = "ZZ-user-marker-ZZ"
    _write_user_settings(home, '{"' + marker + '": ')
    (warning,) = run(deploy, environ=_env_with_home(home)).warnings
    assert marker not in warning


def test_user_settings_size_cap_boundary(deploy, home):
    cap = launcher.MAX_USER_SETTINGS_BYTES
    assert cap == 64 * 1024
    prefix, suffix = '{"theme":"', '"}'
    filler = "a" * (cap - len(prefix) - len(suffix))
    _write_user_settings(home, prefix + filler + suffix)
    assert (home / USER_SETTINGS_REL).stat().st_size == cap
    assert run(deploy, environ=_env_with_home(home)).warnings == ()
    _write_user_settings(home, prefix + filler + "a" + suffix)
    assert run(deploy, environ=_env_with_home(home)).warnings == (_expected_warning(home),)


def test_user_settings_injected_reader_oversize_result_warns(deploy, home):
    _write_user_settings(home, "{}")
    data = b'{"theme":"' + b"a" * launcher.MAX_USER_SETTINGS_BYTES + b'"}'
    pre = run(deploy, environ=_env_with_home(home), read_user_settings=lambda path: data)
    assert pre.warnings == (_expected_warning(home),)


@pytest.mark.parametrize(
    "exc",
    [PermissionError("denied"), OSError("io"), LaunchError("file is too large: x")],
)
def test_user_settings_read_error_warns(deploy, home, exc):
    _write_user_settings(home, "{}")

    def reader(path):
        raise exc

    pre = run(deploy, environ=_env_with_home(home), read_user_settings=reader)
    assert pre.warnings == (_expected_warning(home),)


def test_user_settings_reader_gets_the_path(deploy, home):
    _write_user_settings(home, "{}")
    seen = []

    def reader(path):
        seen.append(path)
        return b'{"theme":"auto"}'

    assert run(deploy, environ=_env_with_home(home), read_user_settings=reader).warnings == ()
    assert seen == [str(home / USER_SETTINGS_REL)]


def test_user_settings_absent_reader_not_called(deploy, home):
    def reader(path):
        raise AssertionError("must not read a missing file")

    assert run(deploy, environ=_env_with_home(home), read_user_settings=reader).warnings == ()


def test_user_settings_lstat_error_warns(deploy, home):
    user_path = str(home / USER_SETTINGS_REL)

    def lstat_fn(path):
        if path == user_path:
            raise PermissionError("denied")
        return os.lstat(path)

    pre = run(deploy, environ=_env_with_home(home), lstat_fn=lstat_fn)
    assert pre.warnings == (_expected_warning(home),)


def test_user_settings_broken_symlink_warns(deploy, home):
    (home / ".claude").mkdir()
    (home / USER_SETTINGS_REL).symlink_to(home / "nope")
    assert run(deploy, environ=_env_with_home(home)).warnings == (_expected_warning(home),)


def test_user_settings_symlink_to_harmless_file_warns_without_reading(deploy, home):
    target = home / "harmless.json"
    target.write_text('{"theme":"auto"}', encoding="utf-8")
    (home / ".claude").mkdir()
    (home / USER_SETTINGS_REL).symlink_to(target)

    def reader(path):
        raise AssertionError("must not read through a symlink")

    pre = run(deploy, environ=_env_with_home(home), read_user_settings=reader)
    assert pre.warnings == (_expected_warning(home),)


def test_user_settings_directory_warns(deploy, home):
    (home / USER_SETTINGS_REL).mkdir(parents=True)
    assert run(deploy, environ=_env_with_home(home)).warnings == (_expected_warning(home),)


def test_read_user_settings_does_not_follow_symlink(tmp_path):
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(target)
    with pytest.raises(OSError):
        launcher._read_user_settings(str(link))
    assert launcher._read_user_settings(str(target)) == b"{}"


def test_read_user_settings_size_cap(tmp_path):
    path = tmp_path / "big.json"
    path.write_bytes(b"a" * (launcher.MAX_USER_SETTINGS_BYTES + 1))
    with pytest.raises(LaunchError, match="too large"):
        launcher._read_user_settings(str(path))
    path.write_bytes(b"a" * launcher.MAX_USER_SETTINGS_BYTES)
    assert len(launcher._read_user_settings(str(path))) == launcher.MAX_USER_SETTINGS_BYTES


def test_read_user_settings_fifo_does_not_block(tmp_path):
    # Simulates a FIFO swapped in after lstat: the open must not wait for a
    # writer (O_NONBLOCK) and the non-regular file is then rejected.
    import signal

    fifo = tmp_path / "fifo.json"
    os.mkfifo(fifo)

    def timeout(signum, frame):
        raise AssertionError("open of a FIFO blocked")

    old = signal.signal(signal.SIGALRM, timeout)
    signal.alarm(5)
    try:
        with pytest.raises(LaunchError, match="not a regular file"):
            launcher._read_user_settings(str(fifo))
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_user_settings_fifo_warns(deploy, home):
    (home / ".claude").mkdir()
    os.mkfifo(home / USER_SETTINGS_REL)
    assert run(deploy, environ=_env_with_home(home)).warnings == (_expected_warning(home),)


def test_read_user_settings_rejects_non_regular(tmp_path):
    with pytest.raises((OSError, LaunchError)):
        launcher._read_user_settings(str(tmp_path))


def test_preflight_default_reader_is_capped_nofollow_reader():
    default = inspect.signature(preflight).parameters["read_user_settings"].default
    assert default is launcher._read_user_settings


def test_agent_preflight_does_not_read_user_settings():
    params = inspect.signature(launcher.agent_preflight).parameters
    assert "read_user_settings" not in params
    assert "lstat_fn" not in params
    source = inspect.getsource(launcher.agent_preflight)
    assert "_user_settings_warning" not in source
    assert "USER_SETTINGS_REL" not in source


def test_user_settings_harmless_keeps_project_checks(deploy, home):
    _write_user_settings(home, '{"theme":"auto"}')
    (deploy / LOCAL_SETTINGS_REL).write_text("{}", encoding="utf-8")
    with pytest.raises(LaunchError, match="settings.local.json"):
        run(deploy, environ=_env_with_home(home))
    (deploy / LOCAL_SETTINGS_REL).unlink()
    (deploy / PROJECT_SETTINGS_REL).write_text('{"theme":"auto"}', encoding="utf-8")
    with pytest.raises(LaunchError, match="not an exact copy"):
        run(deploy, environ=_env_with_home(home))


def test_user_settings_warning_after_allow_user_warning(deploy, home):
    _write_user_settings(home, RISKY_ALLOW)
    pre = run(deploy, allow_user="stack", name="stack", environ=_env_with_home(home))
    assert len(pre.warnings) == 2
    assert "allow_user" in pre.warnings[0]
    assert "settings.json" in pre.warnings[1]


def test_user_settings_uses_passwd_home_when_home_unset(deploy, home):
    _write_user_settings(home, RISKY_ALLOW)
    seen = []

    def home_dir(uid):
        seen.append(uid)
        return str(home)

    pre = run(deploy, environ={"PATH": "/usr/bin"}, home_dir=home_dir, euid=4242)
    assert seen == [4242]
    assert len(pre.warnings) == 1


def test_user_settings_relative_home_ignored(deploy):
    assert run(deploy, environ={"PATH": "/usr/bin", "HOME": "rel"}).warnings == ()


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
    assert len(pre.warnings) == 1
    assert "WARNING" in pre.warnings[0] and "stack" in pre.warnings[0]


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
    assert run(deploy, allow_user="other").warnings == ()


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
    assert chat_argv(pre) == [CLAUDE, "--settings", "/d/" + PROFILE_REL, *PERSONA_ARGS]


def test_ask_argv(pre):
    assert ask_argv(pre, False) == [CLAUDE, "-p", "--settings", "/d/" + PROFILE_REL, *PERSONA_ARGS]
    assert ask_argv(pre) == ask_argv(pre, False)


def test_ask_argv_json(pre):
    assert ask_argv(pre, True) == [
        CLAUDE,
        "-p",
        "--settings",
        "/d/" + PROFILE_REL,
        *PERSONA_ARGS,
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
    # The only environment variable names used as string literals are PATH,
    # HOME (user settings lookup), the secret names that are removed and the
    # nesting-guard names (only tested for presence, never used as arguments)
    # and the auto-update names that are only ever set, never read.
    env_like = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"[A-Z][A-Z0-9_]+", node.value)
    }
    allowed = {"PATH", "HOME"} | set(SECRET_ENV_VARS) | set(NESTED_ENV_VARS)
    allowed |= {name for name, _value in AUTOUPDATE_ENV_VARS}
    assert env_like <= allowed
    assert "getenv" not in source
    # Every option-like string literal is one of the fixed argv options.
    options = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith("-")
    }
    assert options == {"-p", "--settings", "--output-format", "--append-system-prompt"}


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


def test_launch_env_removes_secret_variables():
    environ = {
        "PATH": "/usr/bin",
        "OS_CLOUD": "reader",
        "OS_REGION_NAME": "regionOne",
        "LANG": "C",
    }
    for name in SECRET_ENV_VARS:
        environ[name] = "SECRETVALUE-" + name
    before = dict(environ)
    env = launch_env(environ, "/v/bin")
    for name in SECRET_ENV_VARS:
        assert name not in env
    assert not any("SECRETVALUE" in v for v in env.values())
    assert env["OS_CLOUD"] == "reader"
    assert env["OS_REGION_NAME"] == "regionOne"
    assert env["LANG"] == "C"
    assert environ == before


def test_secret_env_names_returns_names_only():
    environ = {"OS_PASSWORD": "pw-value", "OS_CLOUD": "reader", "OS_TOKEN": ""}
    names = secret_env_names(environ)
    assert names == ["OS_PASSWORD", "OS_TOKEN"]
    assert "pw-value" not in names
    assert secret_env_names({"PATH": "/x"}) == []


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
# installed Claude CLI at ~/.local/bin/claude (passwd home, never HOME)
# --------------------------------------------------------------------------


def _install_claude(passwd_home, mode=0o755):
    path = passwd_home / CLAUDE_INSTALL_REL
    path.parent.mkdir(parents=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _passwd_home(tmp_path):
    path = tmp_path / "passwd-home"
    path.mkdir()
    return path


def test_install_constants():
    assert CLAUDE_INSTALL_REL == ".local/bin/claude"
    assert AUTOUPDATE_ENV_VARS == (("DISABLE_AUTOUPDATER", "1"),)


def test_installed_claude_preferred_over_which(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    installed = _install_claude(passwd)
    which = FakeWhich("/usr/bin/claude")
    pre = run(deploy, which=which, home_dir=lambda uid: str(passwd))
    assert pre.claude == str(installed)
    assert os.path.isabs(pre.claude)
    assert which.calls == []


def test_installed_claude_uses_passwd_home_not_environ_home(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    installed = _install_claude(passwd)
    other = tmp_path / "other-home"
    _install_claude(other)
    seen = []

    def home_dir(uid):
        seen.append(uid)
        return str(passwd)

    pre = run(
        deploy,
        euid=4242,
        environ={"PATH": "/usr/bin", "HOME": str(other)},
        home_dir=home_dir,
    )
    assert pre.claude == str(installed)
    assert seen == [4242]


def test_installed_claude_symlink_to_executable_accepted(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    target = passwd / ".local" / "share" / "claude" / "versions" / "9.9.9"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    target.chmod(0o755)
    link = passwd / CLAUDE_INSTALL_REL
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    which = FakeWhich()
    pre = run(deploy, which=which, home_dir=lambda uid: str(passwd))
    # The symlink path itself is used (not resolved), so an update of the
    # installer's link is picked up by the next launch.
    assert pre.claude == str(link)
    assert which.calls == []


def test_installed_claude_missing_falls_back_to_which(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    which = FakeWhich()
    pre = run(deploy, which=which, home_dir=lambda uid: str(passwd))
    assert pre.claude == CLAUDE
    assert which.calls == [("claude", VENV_BIN + os.pathsep + "/usr/bin:/bin")]


def test_installed_claude_missing_which_relative_still_rejected(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    with pytest.raises(LaunchError, match="relative"):
        run(deploy, which=FakeWhich("bin/claude"), home_dir=lambda uid: str(passwd))
    with pytest.raises(LaunchError, match="claude CLI not found"):
        run(deploy, which=FakeWhich(None), home_dir=lambda uid: str(passwd))


@pytest.mark.parametrize("home_value", ["", "relative/home"])
def test_installed_claude_unusable_passwd_home_falls_back(deploy, home_value):
    which = FakeWhich()
    pre = run(deploy, which=which, home_dir=lambda uid: home_value)
    assert pre.claude == CLAUDE
    assert len(which.calls) == 1


def test_installed_claude_dangling_symlink_refused(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    link = passwd / CLAUDE_INSTALL_REL
    link.parent.mkdir(parents=True)
    link.symlink_to(passwd / "missing-version")
    which = FakeWhich()
    with pytest.raises(LaunchError, match="dangling symlink") as info:
        run(deploy, which=which, home_dir=lambda uid: str(passwd))
    assert str(link) in str(info.value)
    assert which.calls == []


def test_installed_claude_directory_refused(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    (passwd / CLAUDE_INSTALL_REL).mkdir(parents=True)
    which = FakeWhich()
    with pytest.raises(LaunchError, match="not a regular file"):
        run(deploy, which=which, home_dir=lambda uid: str(passwd))
    assert which.calls == []


def test_installed_claude_not_executable_refused(deploy, tmp_path):
    passwd = _passwd_home(tmp_path)
    installed = _install_claude(passwd, mode=0o644)
    seen = []

    def access_fn(path, mode):
        seen.append((path, mode))
        return False

    which = FakeWhich()
    with pytest.raises(LaunchError, match="not executable") as info:
        run(deploy, which=which, home_dir=lambda uid: str(passwd), access_fn=access_fn)
    assert seen == [(str(installed), os.X_OK)]
    assert "#!/bin/sh" not in str(info.value)
    assert which.calls == []


def _fake_stats(install_path, lstat_result=None, stat_result=None):
    """lstat/stat fakes: only the install path is faked, the rest is real."""

    def lstat_fn(path):
        if path == install_path:
            if isinstance(lstat_result, BaseException):
                raise lstat_result
            return lstat_result
        return os.lstat(path)

    def stat_fn(path):
        if path == install_path:
            if isinstance(stat_result, BaseException):
                raise stat_result
            return stat_result
        return os.stat(path)

    return lstat_fn, stat_fn


def _mode_result(mode):
    return os.stat_result((mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))


FAKE_PW_HOME = "/nonexistent/fake-passwd"
FAKE_INSTALL = FAKE_PW_HOME + "/" + CLAUDE_INSTALL_REL


def test_fake_install_symlink_to_executable_selected(deploy):
    lstat_fn, stat_fn = _fake_stats(FAKE_INSTALL, _mode_result(0o120777), _mode_result(0o100755))
    which = FakeWhich("/usr/bin/claude")
    pre = run(
        deploy,
        which=which,
        home_dir=lambda uid: FAKE_PW_HOME,
        lstat_fn=lstat_fn,
        stat_fn=stat_fn,
        access_fn=lambda path, mode: path == FAKE_INSTALL and mode == os.X_OK,
    )
    assert pre.claude == FAKE_INSTALL
    assert which.calls == []


@pytest.mark.parametrize(
    "lstat_result, stat_result, access, message",
    [
        (PermissionError(13, "denied"), None, True, "cannot check the installed"),
        (_mode_result(0o120777), FileNotFoundError(2, "gone"), True, "dangling symlink"),
        (_mode_result(0o120777), PermissionError(13, "denied"), True, "cannot be checked"),
        (_mode_result(0o100755), _mode_result(0o040755), True, "not a regular file"),
        (_mode_result(0o100755), _mode_result(0o010644), True, "not a regular file"),
        (_mode_result(0o100644), _mode_result(0o100644), False, "not executable"),
    ],
)
def test_fake_install_unusable_refused(deploy, lstat_result, stat_result, access, message):
    lstat_fn, stat_fn = _fake_stats(FAKE_INSTALL, lstat_result, stat_result)
    which = FakeWhich()
    with pytest.raises(LaunchError, match=message):
        run(
            deploy,
            which=which,
            home_dir=lambda uid: FAKE_PW_HOME,
            lstat_fn=lstat_fn,
            stat_fn=stat_fn,
            access_fn=lambda path, mode: access,
        )
    assert which.calls == []


def test_fake_install_missing_falls_back_to_which(deploy):
    lstat_fn, stat_fn = _fake_stats(FAKE_INSTALL, FileNotFoundError(2, "absent"), None)
    which = FakeWhich()
    pre = run(
        deploy,
        which=which,
        home_dir=lambda uid: FAKE_PW_HOME,
        lstat_fn=lstat_fn,
        stat_fn=stat_fn,
    )
    assert pre.claude == CLAUDE
    assert len(which.calls) == 1


def test_preflight_home_dir_default_resolved_at_call_time():
    # conftest replaces launcher._home_dir; the default must pick that up.
    assert inspect.signature(preflight).parameters["home_dir"].default is None


# --------------------------------------------------------------------------
# env: auto-update disabled
# --------------------------------------------------------------------------


@pytest.mark.parametrize("inherited", [None, "0", "", "false"])
def test_launch_env_disables_autoupdater(inherited):
    environ = {"PATH": "/usr/bin", "OS_PASSWORD": "SECRETVALUE"}
    if inherited is not None:
        environ["DISABLE_AUTOUPDATER"] = inherited
    before = dict(environ)
    env = launch_env(environ, "/v/bin")
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert "OS_PASSWORD" not in env
    assert env["OSTACK_AGENT_SESSION"] == "1"
    assert environ == before


# --------------------------------------------------------------------------
# imports
# --------------------------------------------------------------------------

STDLIB_ALLOWED = {
    "hashlib",
    "json",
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
            # persona: the fixed claude-code prompt (pure constants, M5.2 item 8).
            assert name in (
                "ostack_agent",
                "ostack_agent.config",
                "ostack_agent.persona",
                "ostack_agent.persona.CLAUDE_CODE_PROMPT",
            ) or name.startswith("ostack_agent.config."), name
        else:
            assert top in STDLIB_ALLOWED, name


# The claude-code provider and its process runner (never imported by read
# tool modules) may use the Preflight data type (and the runner the secret
# variable names), nothing else of the launcher.
_LAUNCHER_TYPE_IMPORTS = {
    "providers/claude_code.py": {"ostack_agent.launcher", "ostack_agent.launcher.Preflight"},
    # The claude-code process runner also refuses the secret variable names.
    "claude_runner.py": {
        "ostack_agent.launcher",
        "ostack_agent.launcher.Preflight",
        "ostack_agent.launcher.child_env_copy",
        "ostack_agent.launcher.secret_env_names",
    },
    # The `claude setup-token` pty runner: the same checked env copy and
    # secret variable check as the claude-code process runner.
    "setup_token_runner.py": {
        "ostack_agent.launcher",
        "ostack_agent.launcher.child_env_copy",
        "ostack_agent.launcher.secret_env_names",
    },
    # `ostack-agent ask` with openai-compat: the lighter agent preflight only.
    "agent_app.py": {"ostack_agent.launcher"},
    # `ostack-agent doctor`: the shared profile helpers of preflight (R3-24a).
    "doctor.py": {"ostack_agent.launcher"},
    # `ostack-agent login`: the shared claude lookup and launch env (R4-a3).
    "agent_cli.py": {"ostack_agent.launcher"},
}


def test_only_cli_imports_launcher():
    offenders = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel in ("cli.py", "launcher.py"):
            continue
        allowed = _LAUNCHER_TYPE_IMPORTS.get(rel, set())
        for name in _imports(path):
            if name in allowed:
                continue
            if name.endswith("launcher") or ".launcher." in name or name == ".launcher":
                offenders.append((rel, name))
    assert offenders == []


def test_claude_code_imports_only_preflight_from_launcher():
    names = {name for name in _imports(PKG / "providers" / "claude_code.py") if "launcher" in name}
    assert names == {"ostack_agent.launcher", "ostack_agent.launcher.Preflight"}
