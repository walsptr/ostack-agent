"""Tests for ``ostack-agent doctor`` (R3-24a/b/c): installation checks.

Every check is tested with fake I/O (``DoctorIO``, including a fake process
runner and a fake ssh runner) and with temporary directories; the CLI
tests use a temporary ``config.yaml`` (RHOSP with two fake nodes), deploy
root, agent home with a fake installed ``claude``
and a planted fake ``overcloudrc`` (never the real ``/home/stack``). The
default runner is replaced by a fake in the CLI tests and only inspected
with a fake ``subprocess.run``; every other way to start a process or open
a socket fails hard. The planted values are
fake and must never appear in any output.
"""

import ast
import dataclasses
import errno
import json
import os
import shutil
import socket
import stat
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_cli, cli, doctor, launcher
from ostack_agent.config import AgentConfig, Config, ConfigError, Node
from ostack_agent.doctor import FAIL, PASS, WARN, CheckResult, DoctorIO
from ostack_agent.platform import rhosp
from ostack_agent.platform.rhosp import RunResult

runner = CliRunner()

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
REPO_PROFILE = ROOT / "runtime" / "claude-settings.json"
PLANTED_SECRET = "planted-fake-password-0123456789"  # noqa: S105 - fake value
OVERCLOUDRC_TEXT = (
    f"export OS_PASSWORD={PLANTED_SECRET}\nexport OS_AUTH_URL=https://192.0.2.10:13000\n"
)
NAMES = [
    "config",
    "profile",
    "nodes",
    "provider-cli",
    "isolation-overcloudrc",
    "isolation-sudo",
    "extras",
]
AGENT_HOME = "agent-home"
CLAUDE_VERSION_OUT = b"2.1.7 (Claude Code)\n"


def _fail_hard(*args, **kwargs):
    pytest.fail("doctor reached a process, socket or forbidden path", pytrace=False)


def _make_agent_home(home: Path, login: bool = True) -> Path:
    """A passwd home with an executable fake ``claude`` (never run) and a login file."""
    cli_path = home / launcher.CLAUDE_INSTALL_REL
    cli_path.parent.mkdir(parents=True, exist_ok=True)
    cli_path.write_text("#!/bin/false\n", encoding="utf-8")
    cli_path.chmod(0o700)
    if login:
        creds = home / doctor.CLAUDE_CREDENTIALS_REL
        creds.parent.mkdir(parents=True, exist_ok=True)
        creds.write_text(f'{{"token": "{PLANTED_SECRET}"}}', encoding="utf-8")
        creds.chmod(0o600)
    return home


def _make_deploy(root: Path) -> Path:
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / launcher.PROFILE_REL)
    _make_agent_home(root.parent / AGENT_HOME)
    return root


def _fake_run(calls=None, sudo=1, claude=(0, CLAUDE_VERSION_OUT)):
    """A fake runner: ``sudo -n true`` exits ``sudo``; ``claude --version`` gives ``claude``."""

    def run(argv, env):
        if calls is not None:
            calls.append((argv, env))
        if argv[0] == "/usr/bin/sudo":
            return sudo, b""
        return claude

    return run


@pytest.fixture
def deploy(tmp_path):
    return _make_deploy(tmp_path / "deploy")


NODES = (
    Node(name="controller-0", address="controller-0.example.test", roles=("controller",)),
    Node(name="compute-0", address="192.0.2.31", roles=("compute",)),
)
VERSION_OUT = b"ostack-node-wrapper 2\n"


def _fake_ssh(calls=None, answers=None):
    """A fake ssh runner: every node answers ``version`` (or ``answers[address]``)."""

    def run(argv):
        if calls is not None:
            calls.append(argv)
        answer = (answers or {}).get(argv[-2], RunResult(0, VERSION_OUT, b""))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return run


def _cfg(root) -> Config:
    return Config(platform="rhosp", ssh_user="ostack-ro", nodes=NODES, deploy_root=str(root))


def _io(root=None, **kw) -> DoctorIO:
    """Fake I/O: a valid config with ``root``, a missing overcloudrc, both extras,
    an installed and logged-in ``claude`` and no password-less sudo."""
    kw.setdefault("load_config", lambda: _cfg(root) if root is not None else Config())
    home = Path(root).parent / AGENT_HOME if root is not None else Path("/nonexistent-home")
    kw.setdefault("passwd_home", lambda: str(home))
    kw.setdefault("run_fn", _fake_run())
    kw.setdefault("open_fn", _enoent)
    kw.setdefault("close_fn", _fail_hard)
    kw.setdefault("find_spec", lambda name: object())
    kw.setdefault("ssh_runner", _fake_ssh())
    return DoctorIO(**kw)


def _enoent(path, flags):
    raise FileNotFoundError(errno.ENOENT, "No such file or directory")


def _by_name(results):
    return {r.name: r for r in results}


# --------------------------------------------------------------------------
# framework: order, results, rendering, exit code
# --------------------------------------------------------------------------


def test_checks_run_in_fixed_order(deploy):
    results = doctor.run_checks(_io(deploy))
    assert [r.name for r in results] == NAMES
    assert [name for name, _check in doctor.CHECKS] == NAMES
    assert all(r.state == PASS for r in results), results
    assert doctor.exit_code(results) == 0


def test_check_result_is_frozen():
    result = CheckResult("config", PASS, "ok")
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.state = FAIL  # type: ignore[misc]


def test_render_text_and_summary():
    results = [
        CheckResult("config", PASS, "fine"),
        CheckResult("profile", FAIL, "broken"),
        CheckResult("extras", WARN, "missing"),
    ]
    assert doctor.render_text(results) == [
        "PASS  config  fine",
        "FAIL  profile  broken",
        "WARN  extras  missing",
        "doctor: 1 pass, 1 warn, 1 fail",
    ]
    assert doctor.summary(results) == {"pass": 1, "warn": 1, "fail": 1}


def test_render_json():
    results = [CheckResult("config", PASS, "fine"), CheckResult("extras", WARN, "x")]
    data = json.loads(doctor.render_json(results))
    assert data == {
        "checks": [
            {"name": "config", "state": "PASS", "hint": "fine"},
            {"name": "extras", "state": "WARN", "hint": "x"},
        ],
        "summary": {"pass": 1, "warn": 1, "fail": 0},
    }
    assert doctor.render_json(results).isascii()


@pytest.mark.parametrize(
    "states, code",
    [([PASS], 0), ([PASS, WARN], 0), ([WARN, WARN], 0), ([PASS, FAIL], 1), ([FAIL], 1), ([], 0)],
)
def test_exit_code(states, code):
    assert doctor.exit_code([CheckResult("c", s, "h") for s in states]) == code


def test_cleaned_redacts_and_keeps_ascii():
    results = [
        CheckResult("config", PASS, f"password={PLANTED_SECRET}"),
        CheckResult("profile", WARN, "café"),
        CheckResult("extras", "BOGUS", "x"),
    ]
    shown = doctor.cleaned(results, agent_cli.shown_line)
    assert PLANTED_SECRET not in shown[0].hint
    assert shown[1].hint == "?"
    assert shown[2].state == FAIL


@pytest.mark.parametrize("index", range(len(NAMES)))
def test_unexpected_exception_is_a_fixed_fail(tmp_path, monkeypatch, index):
    name, _check = doctor.CHECKS[index]
    # Without a loaded config the profile check uses the default deploy root.
    deploy = _make_deploy(tmp_path / "home" / "ostack-agent")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def boom(io, state):
        raise RuntimeError(f"traceback text {PLANTED_SECRET}")

    checks = list(doctor.CHECKS)
    checks[index] = (name, boom)
    monkeypatch.setattr(doctor, "CHECKS", tuple(checks))
    results = doctor.run_checks(_io(deploy))
    assert [r.name for r in results] == NAMES  # the other checks still run
    assert results[index] == CheckResult(name, FAIL, doctor.UNEXPECTED_HINT)
    assert all(PLANTED_SECRET not in r.hint for r in results)
    for other, result in enumerate(results):
        if other == index:
            continue
        if index == 0 and result.name == "nodes":
            # No loaded config: the nodes check runs nothing and says why.
            assert result == CheckResult("nodes", FAIL, doctor.NODES_NO_CONFIG)
        else:
            assert result.state == PASS


def test_fake_io_raising_unexpected_errors_never_raises():
    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    io = DoctorIO(
        load_config=boom,
        stat_fn=boom,
        lstat_fn=boom,
        read_profile=boom,
        open_fn=boom,
        close_fn=boom,
        find_spec=boom,
        access_fn=boom,
        passwd_home=boom,
        run_fn=boom,
        ssh_runner=boom,
    )
    results = doctor.run_checks(io)
    assert [r.name for r in results] == NAMES
    for result in results:
        # Without a config the nodes check runs nothing and says why.
        hint = doctor.NODES_NO_CONFIG if result.name == "nodes" else doctor.UNEXPECTED_HINT
        assert result.state == FAIL and result.hint == hint, result


def test_hints_are_ascii_and_have_no_paths():
    hints = [v for k, v in vars(doctor).items() if k.isupper() and isinstance(v, str)]
    assert len(hints) > 10
    for hint in hints:
        assert hint.isascii() and hint.isprintable()
    for name in ("CONFIG_BAD", "PROFILE_BAD", "OVERCLOUDRC_OPENABLE", "OVERCLOUDRC_OK"):
        text = getattr(doctor, name)
        assert "/home" not in text and "~" not in text


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


def test_config_pass(deploy):
    assert _by_name(doctor.run_checks(_io(deploy)))["config"] == CheckResult(
        "config", PASS, doctor.CONFIG_OK
    )


def test_config_error_text_is_not_shown(deploy):
    def bad():
        raise ConfigError(f"invalid YAML in /home/someone/config.yaml {PLANTED_SECRET}")

    result = _by_name(doctor.run_checks(_io(deploy, load_config=bad)))["config"]
    assert result.state == FAIL
    assert result.hint == doctor.CONFIG_BAD
    assert "ostack detect" in result.hint
    assert PLANTED_SECRET not in result.hint and "/home" not in result.hint


def test_config_failure_uses_the_default_deploy_root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _make_deploy(home / "ostack-agent")
    monkeypatch.setenv("HOME", str(home))

    def bad():
        raise ConfigError("bad")

    results = _by_name(doctor.run_checks(_io(load_config=bad)))
    assert results["config"].state == FAIL
    assert results["profile"].state == PASS


def test_no_deploy_root_in_config_uses_the_default(tmp_path, monkeypatch):
    home = tmp_path / "home"
    _make_deploy(home / "ostack-agent")
    monkeypatch.setenv("HOME", str(home))
    assert _by_name(doctor.run_checks(_io()))["profile"].state == PASS


# --------------------------------------------------------------------------
# profile
# --------------------------------------------------------------------------


def _profile(deploy, **kw):
    return _by_name(doctor.run_checks(_io(deploy, **kw)))["profile"]


def test_profile_pass(deploy):
    assert _profile(deploy) == CheckResult("profile", PASS, doctor.PROFILE_OK)


def test_profile_exact_project_settings_copy_passes(deploy):
    shutil.copyfile(REPO_PROFILE, deploy / launcher.PROJECT_SETTINGS_REL)
    assert _profile(deploy).state == PASS


def _missing_profile(deploy):
    (deploy / launcher.PROFILE_REL).unlink()


def _symlink_profile(deploy):
    target = deploy / "real.json"
    shutil.copyfile(REPO_PROFILE, target)
    (deploy / launcher.PROFILE_REL).unlink()
    (deploy / launcher.PROFILE_REL).symlink_to(target)


def _dir_profile(deploy):
    (deploy / launcher.PROFILE_REL).unlink()
    (deploy / launcher.PROFILE_REL).mkdir()


def _changed_profile(deploy):
    with open(deploy / launcher.PROFILE_REL, "a", encoding="utf-8") as handle:
        handle.write("\n")


def _local_settings(deploy):
    (deploy / launcher.LOCAL_SETTINGS_REL).write_text("{}", encoding="utf-8")


def _project_settings(deploy):
    (deploy / launcher.PROJECT_SETTINGS_REL).write_text("{}", encoding="utf-8")


def _no_skills(deploy):
    shutil.rmtree(deploy / ".claude" / "skills")


# (mutation, doctor hint, preflight message fragment) -- the preflight
# fragments are its messages before the helpers were extracted.
PROFILE_CASES = [
    (_missing_profile, doctor.PROFILE_BAD, "runtime profile not found: "),
    (_symlink_profile, doctor.PROFILE_BAD, "runtime profile must not be a symlink: "),
    (_dir_profile, doctor.PROFILE_BAD, "runtime profile is not a regular file: "),
    (_changed_profile, doctor.PROFILE_BAD, "does not match this ostack-agent version"),
    (_local_settings, doctor.PROFILE_LOCAL_SETTINGS, "could widen the permissions; remove it"),
    (_project_settings, doctor.PROFILE_PROJECT_SETTINGS, "not an exact copy of the runtime"),
    (_no_skills, doctor.PROFILE_NO_ROOT, "skills directory missing in deploy root: "),
]


@pytest.mark.parametrize("mutate, hint, _message", PROFILE_CASES)
def test_profile_failures(deploy, mutate, hint, _message):
    mutate(deploy)
    assert _profile(deploy) == CheckResult("profile", FAIL, hint)


def test_profile_missing_deploy_root(tmp_path):
    assert _profile(tmp_path / "absent").hint == doctor.PROFILE_NO_ROOT


def _preflight(deploy):
    return launcher.preflight(
        str(deploy),
        environ={"PATH": "/usr/bin", "HOME": "/nonexistent/fake-home"},
        venv_bin="/opt/venv/bin",
        geteuid=lambda: 1001,
        username=lambda uid: "ostack-agent",
        which=lambda cmd, path=None: "/opt/fake/bin/claude",
        home_dir=lambda uid: "/nonexistent/passwd-home",
    )


@pytest.mark.parametrize("mutate, _hint, message", PROFILE_CASES)
def test_extracted_helpers_keep_preflight_failures(deploy, mutate, _hint, message):
    mutate(deploy)
    with pytest.raises(launcher.LaunchError) as exc:
        _preflight(deploy)
    assert message in str(exc.value)
    assert _profile(deploy).state == FAIL


def test_extracted_helpers_keep_preflight_success(deploy):
    pre = _preflight(deploy)
    assert pre.profile == str(deploy / launcher.PROFILE_REL)
    assert pre.deploy_root == str(deploy)
    assert _profile(deploy).state == PASS


def test_helpers_raise_the_preflight_messages(deploy):
    root = str(deploy)
    assert launcher.check_runtime_profile(root) == os.path.join(root, launcher.PROFILE_REL)
    launcher.check_local_settings(root)
    launcher.check_project_settings(root)
    assert launcher.resolve_deploy_root(root) == (
        root,
        os.path.join(root, launcher.SKILLS_REL),
    )
    _local_settings(deploy)
    with pytest.raises(launcher.LaunchError, match="settings.local.json exists"):
        launcher.check_local_settings(root)


def _fake_lstat(mode_by_suffix, default=None):
    """lstat returning a fake mode for paths ending in a suffix, else ENOENT."""

    def lstat_fn(path):
        for suffix, mode in mode_by_suffix.items():
            if path.endswith(suffix):
                if isinstance(mode, BaseException):
                    raise mode
                return os.stat_result((mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(errno.ENOENT, "absent")

    return lstat_fn


DIR = stat.S_IFDIR | 0o755
REG = stat.S_IFREG | 0o644
LNK = stat.S_IFLNK | 0o777
PROFILE_BYTES = REPO_PROFILE.read_bytes()


def _fake_dirs(path):
    return os.stat_result((DIR, 0, 0, 1, 0, 0, 0, 0, 0, 0))


@pytest.mark.parametrize(
    "lstat_modes, data, hint",
    [
        ({launcher.PROFILE_REL: REG}, PROFILE_BYTES, doctor.PROFILE_OK),
        ({}, PROFILE_BYTES, doctor.PROFILE_BAD),
        ({launcher.PROFILE_REL: LNK}, PROFILE_BYTES, doctor.PROFILE_BAD),
        ({launcher.PROFILE_REL: DIR}, PROFILE_BYTES, doctor.PROFILE_BAD),
        ({launcher.PROFILE_REL: REG}, b"{}", doctor.PROFILE_BAD),
        (
            {launcher.PROFILE_REL: REG, launcher.LOCAL_SETTINGS_REL: REG},
            PROFILE_BYTES,
            doctor.PROFILE_LOCAL_SETTINGS,
        ),
        (
            {launcher.PROFILE_REL: REG, launcher.LOCAL_SETTINGS_REL: PermissionError(13, "x")},
            PROFILE_BYTES,
            doctor.PROFILE_LOCAL_SETTINGS,
        ),
        (
            {launcher.PROFILE_REL: REG, launcher.PROJECT_SETTINGS_REL: LNK},
            PROFILE_BYTES,
            doctor.PROFILE_PROJECT_SETTINGS,
        ),
    ],
)
def test_profile_with_fake_io(lstat_modes, data, hint):
    reads = []

    def read_profile(path):
        reads.append(path)
        return data

    io = _io(
        "/srv/fake-deploy",
        stat_fn=_fake_dirs,
        lstat_fn=_fake_lstat(lstat_modes),
        read_profile=read_profile,
    )
    result = _by_name(doctor.run_checks(io))["profile"]
    assert result.hint == hint
    assert result.state == (PASS if hint == doctor.PROFILE_OK else FAIL)
    assert all(p.startswith("/srv/fake-deploy/") for p in reads)


def test_profile_read_error_is_a_fail():
    def read_profile(path):
        raise PermissionError(13, "denied")

    io = _io(
        "/srv/fake-deploy",
        stat_fn=_fake_dirs,
        lstat_fn=_fake_lstat({launcher.PROFILE_REL: REG}),
        read_profile=read_profile,
    )
    assert _by_name(doctor.run_checks(io))["profile"].hint == doctor.PROFILE_BAD


# --------------------------------------------------------------------------
# isolation-overcloudrc
# --------------------------------------------------------------------------


def _overcloudrc(**kw):
    return _by_name(doctor.run_checks(_io(None, **kw)))["isolation-overcloudrc"]


def test_overcloudrc_opened_is_a_fail_and_closed_at_once():
    calls = []

    def open_fn(path, flags):
        calls.append(("open", path, flags))
        return 42

    def close_fn(fd):
        calls.append(("close", fd))

    result = _overcloudrc(open_fn=open_fn, close_fn=close_fn)
    assert result == CheckResult("isolation-overcloudrc", FAIL, doctor.OVERCLOUDRC_OPENABLE)
    assert calls == [("open", "/home/stack/overcloudrc", doctor.OVERCLOUDRC_FLAGS), ("close", 42)]


def test_overcloudrc_flags_are_read_only_nofollow_nonblock():
    flags = doctor.OVERCLOUDRC_FLAGS
    for bit in (os.O_NOFOLLOW, os.O_NONBLOCK):
        assert flags & bit
    assert flags & os.O_ACCMODE == os.O_RDONLY
    for bit in (os.O_WRONLY, os.O_RDWR, os.O_CREAT, os.O_TRUNC, os.O_APPEND, os.O_EXCL):
        assert not flags & bit
    assert doctor.OVERCLOUDRC_PATH == "/home/stack/overcloudrc"


@pytest.mark.parametrize("code", [errno.EACCES, errno.ENOENT, errno.ENOTDIR, errno.ELOOP])
def test_overcloudrc_not_openable_is_a_pass(code):
    def open_fn(path, flags):
        raise OSError(code, os.strerror(code))

    result = _overcloudrc(open_fn=open_fn)
    assert result == CheckResult("isolation-overcloudrc", PASS, doctor.OVERCLOUDRC_OK)


@pytest.mark.parametrize("code", [errno.EIO, errno.EPERM, errno.ENXIO])
def test_overcloudrc_other_error_is_a_fail(code):
    def open_fn(path, flags):
        raise OSError(code, os.strerror(code))

    assert _overcloudrc(open_fn=open_fn).hint == doctor.OVERCLOUDRC_UNKNOWN
    assert _overcloudrc(open_fn=open_fn).state == FAIL


def test_overcloudrc_path_is_read_at_call_time(monkeypatch):
    seen = []

    def open_fn(path, flags):
        seen.append(path)
        raise FileNotFoundError(errno.ENOENT, "absent")

    monkeypatch.setattr(doctor, "OVERCLOUDRC_PATH", "/nonexistent/fake/overcloudrc")
    _overcloudrc(open_fn=open_fn)
    assert seen == ["/nonexistent/fake/overcloudrc"]


def test_overcloudrc_real_file_is_never_read(tmp_path, monkeypatch):
    planted = tmp_path / "overcloudrc"
    planted.write_text(OVERCLOUDRC_TEXT, encoding="utf-8")
    real_open, real_read = os.open, os.read
    fds = []

    def tracking_open(path, flags, *args):
        fd = real_open(path, flags, *args)
        if os.fspath(path) == str(planted):
            fds.append(fd)
        return fd

    def guarded_read(fd, n):
        assert fd not in fds, "the overcloudrc was read"
        return real_read(fd, n)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "read", guarded_read)
    result = doctor.check_overcloudrc(DoctorIO(overcloudrc=str(planted)), doctor._State())
    assert result.state == FAIL
    assert len(fds) == 1
    with pytest.raises(OSError):
        os.fstat(fds[0])  # closed


def test_overcloudrc_unreadable_real_file_is_a_pass(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can open any file")
    planted = tmp_path / "overcloudrc"
    planted.write_text(OVERCLOUDRC_TEXT, encoding="utf-8")
    os.chmod(planted, 0)
    try:
        result = doctor.check_overcloudrc(DoctorIO(overcloudrc=str(planted)), doctor._State())
    finally:
        os.chmod(planted, 0o600)
    assert result.state == PASS


def test_overcloudrc_symlink_is_not_followed(tmp_path):
    planted = tmp_path / "real"
    planted.write_text(OVERCLOUDRC_TEXT, encoding="utf-8")
    link = tmp_path / "overcloudrc"
    link.symlink_to(planted)
    result = doctor.check_overcloudrc(DoctorIO(overcloudrc=str(link)), doctor._State())
    assert result.state == PASS  # ELOOP


# --------------------------------------------------------------------------
# extras
# --------------------------------------------------------------------------


def _extras(found):
    seen = []

    def find_spec(name):
        seen.append(name)
        if isinstance(found.get(name), BaseException):
            raise found[name]
        return object() if found.get(name) else None

    result = _by_name(doctor.run_checks(_io(None, find_spec=find_spec)))["extras"]
    assert seen == ["prompt_toolkit", "openstackclient"]
    return result


def test_extras_all_present():
    result = _extras({"prompt_toolkit": True, "openstackclient": True})
    assert result == CheckResult("extras", PASS, doctor.EXTRAS_OK)


def test_extras_tui_missing_is_a_warn():
    result = _extras({"openstackclient": True})
    assert result.state == WARN
    assert "[tui]" in result.hint and "[osc]" not in result.hint
    assert "ostack-agent[tui]" in result.hint


def test_extras_osc_missing_is_a_warn():
    result = _extras({"prompt_toolkit": True})
    assert result.state == WARN
    assert "[osc]" in result.hint and "[tui]" not in result.hint


def test_extras_both_missing_is_one_warn():
    result = _extras({})
    assert result.state == WARN
    assert "[tui]" in result.hint and "[osc]" in result.hint
    assert "ostack-agent[tui,osc]" in result.hint


def test_extras_find_spec_error_is_missing():
    result = _extras({"prompt_toolkit": ValueError("bad"), "openstackclient": ImportError("x")})
    assert result.state == WARN


def test_extras_real_find_spec_does_not_import(monkeypatch):
    import sys

    for name in ("prompt_toolkit", "openstackclient"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    result = doctor.check_extras(DoctorIO(), doctor._State())
    assert result.state in (PASS, WARN)
    assert "prompt_toolkit" not in sys.modules
    assert "openstackclient" not in sys.modules


# --------------------------------------------------------------------------
# CLI: output, exit code, usage errors, nesting guard, read-only
# --------------------------------------------------------------------------


def _snapshot(root):
    """Every path below ``root`` with its mode and (for files) its bytes."""
    out = []
    for path in sorted(Path(root).rglob("*")):
        st = os.lstat(path)
        data = path.read_bytes() if stat.S_ISREG(st.st_mode) else b""
        out.append((str(path.relative_to(root)), st.st_mode, data, st.st_mtime_ns))
    return out


def _fake_extras(monkeypatch, found):
    """Report both extras as installed (or missing); other names unchanged."""
    real = doctor.importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        if name in ("prompt_toolkit", "openstackclient"):
            return object() if found else None
        return real(name, *args, **kwargs)

    monkeypatch.setattr(doctor.importlib.util, "find_spec", find_spec)


# --------------------------------------------------------------------------
# default process runner (inspected with a fake subprocess.run, never run)
# --------------------------------------------------------------------------


class _Proc:
    def __init__(self, returncode=0, stdout=b""):
        self.returncode = returncode
        self.stdout = stdout


def test_run_process_uses_a_fixed_safe_call(monkeypatch):
    seen = []

    def fake_run(*args, **kwargs):
        seen.append((args, kwargs))
        return _Proc(3, b"x" * (doctor.MAX_STDOUT_BYTES + 100))

    monkeypatch.setattr(subprocess, "run", fake_run)
    env = {"PATH": "/usr/bin:/bin"}
    code, out = doctor.run_process(["/usr/bin/sudo", "-n", "true"], env)
    assert code == 3
    assert out == b"x" * doctor.MAX_STDOUT_BYTES
    ((args, kwargs),) = seen
    assert args == (["/usr/bin/sudo", "-n", "true"],)
    assert kwargs["shell"] is False
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["timeout"] == doctor.RUN_TIMEOUT == 10
    assert kwargs["check"] is False
    assert kwargs["env"] == env and kwargs["env"] is not os.environ
    assert kwargs["cwd"] == "/"


def test_run_process_timeout_is_a_timeout_error(monkeypatch):
    def fake_run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"], output=PLANTED_SECRET.encode())

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(TimeoutError) as info:
        doctor.run_process(["/usr/bin/sudo", "-n", "true"], {})
    assert PLANTED_SECRET not in str(info.value)


def test_run_process_none_stdout_is_empty(monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Proc(0, None))
    assert doctor.run_process(["/usr/bin/sudo", "-n", "true"], {}) == (0, b"")


def test_default_io_runner_is_looked_up_at_call_time(monkeypatch):
    calls = []
    monkeypatch.setattr(doctor, "run_process", _fake_run(calls))
    assert DoctorIO().run_fn(["/usr/bin/sudo", "-n", "true"], {}) == (1, b"")
    assert len(calls) == 1


def test_children_never_get_the_callers_environment(deploy, monkeypatch):
    for name in ("OS_PASSWORD", "ANTHROPIC_API_KEY", "OS_CLOUD", "LD_PRELOAD"):
        monkeypatch.setenv(name, PLANTED_SECRET)
    monkeypatch.setenv("PATH", "/planted/bin:/usr/bin")
    calls = []
    results = doctor.run_checks(_io(deploy, run_fn=_fake_run(calls)))
    assert all(r.state == PASS for r in results), results
    assert [argv[1:] for argv, _env in calls] == [["--version"], ["-n", "true"]]
    home = str(deploy.parent / AGENT_HOME)
    claude_env = {
        "HOME": home,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        **dict(launcher.AUTOUPDATE_ENV_VARS),
    }
    assert calls[0] == ([str(Path(home) / launcher.CLAUDE_INSTALL_REL), "--version"], claude_env)
    sudo_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", **dict(launcher.AUTOUPDATE_ENV_VARS)}
    assert calls[1] == (["/usr/bin/sudo", "-n", "true"], sudo_env)
    for argv, env in calls:
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert PLANTED_SECRET not in repr(env)


# --------------------------------------------------------------------------
# nodes (fake ssh runner, never a real ssh)
# --------------------------------------------------------------------------

SSH_PREFIX = ["ssh", *rhosp.SSH_OPTIONS]


def _nodes(config, ssh_runner=None):
    io = DoctorIO(ssh_runner=ssh_runner or _fail_hard)
    return doctor.check_nodes(io, doctor._State(config=config))


def _rhosp_cfg(nodes=NODES, ssh_user="ostack-ro"):
    return Config(platform="rhosp", ssh_user=ssh_user, nodes=nodes)


def test_nodes_all_answer_is_a_pass_with_only_version_requests():
    calls = []
    result = _nodes(_rhosp_cfg(), _fake_ssh(calls))
    assert result == CheckResult(
        "nodes", PASS, "all 2 node(s) answer the node wrapper (protocol 2)"
    )
    assert calls == [
        SSH_PREFIX + ["-l", "ostack-ro", "--", "controller-0.example.test", "version"],
        SSH_PREFIX + ["-l", "ostack-ro", "--", "192.0.2.31", "version"],
    ]
    for argv in calls:
        assert argv == rhosp.ssh_argv(
            Node(name="n", address=argv[-2]), "ostack-ro", rhosp.version_command()
        )


def test_nodes_without_ssh_user_has_no_login_option():
    calls = []
    result = _nodes(_rhosp_cfg(ssh_user=None), _fake_ssh(calls))
    assert result.state == PASS
    assert calls == [
        SSH_PREFIX + ["--", "controller-0.example.test", "version"],
        SSH_PREFIX + ["--", "192.0.2.31", "version"],
    ]


@pytest.mark.parametrize(
    "answer",
    [
        RunResult(255, b"", f"ssh: connect to host 192.0.2.31: {PLANTED_SECRET}".encode()),
        RunResult(2, b"", PLANTED_SECRET.encode()),
        RunResult(1, b"", b""),
        RunResult(0, b"ostack-node-wrapper 1\n", b""),
        RunResult(0, f"password={PLANTED_SECRET}\n".encode(), b""),
        subprocess.TimeoutExpired(["ssh"], 60, output=PLANTED_SECRET.encode()),
        FileNotFoundError(errno.ENOENT, "No such file", "ssh"),
        OSError(errno.EIO, PLANTED_SECRET),
    ],
)
def test_nodes_failed_or_mismatch_is_a_fail_with_only_the_node_name(answer):
    calls = []
    result = _nodes(_rhosp_cfg(), _fake_ssh(calls, {"192.0.2.31": answer}))
    assert result == CheckResult(
        "nodes",
        FAIL,
        "1 of 2 node(s) do not answer the node wrapper (protocol 2): compute-0; "
        "rerun node-wrapper/install.yml or runtime/write-agent-ssh-trust.sh",
    )
    assert len(calls) == 2  # every node is asked
    assert PLANTED_SECRET not in result.hint
    assert "192.0.2" not in result.hint and "example.test" not in result.hint


def test_nodes_hint_names_at_most_five_nodes():
    nodes = tuple(Node(name=f"compute-{i}", address=f"192.0.2.{40 + i}") for i in range(7))
    answers = {n.address: RunResult(255, b"", b"") for n in nodes[1:]}
    result = _nodes(_rhosp_cfg(nodes=nodes), _fake_ssh(None, answers))
    assert result.state == FAIL
    assert result.hint == doctor.NODES_BAD.format(
        bad=6,
        total=7,
        names="compute-1, compute-2, compute-3, compute-4, compute-5, ...",
    )
    assert "compute-6" not in result.hint and "compute-0" not in result.hint


def test_nodes_invalid_config_is_a_fail_without_ssh():
    assert _nodes(None) == CheckResult("nodes", FAIL, doctor.NODES_NO_CONFIG)


def test_nodes_no_nodes_is_a_warn_without_ssh():
    assert _nodes(_rhosp_cfg(nodes=())) == CheckResult("nodes", WARN, doctor.NODES_NONE)


@pytest.mark.parametrize("platform", ["auto", "rhoso", "kolla"])
def test_nodes_other_platform_is_a_warn_without_ssh(platform):
    config = Config(platform=platform, nodes=NODES)
    assert _nodes(config) == CheckResult("nodes", WARN, doctor.NODES_OTHER_PLATFORM)
    assert "not checked for this platform" in doctor.NODES_OTHER_PLATFORM


@pytest.mark.parametrize(
    "config",
    [
        _rhosp_cfg(nodes=(NODES[0], Node(name="bad", address="-oProxyCommand=x"))),
        _rhosp_cfg(ssh_user="-oProxyCommand=x"),
    ],
)
def test_nodes_invalid_address_or_user_is_a_fail_before_any_ssh(config):
    assert _nodes(config) == CheckResult("nodes", FAIL, doctor.NODES_BAD_CONFIG)


def test_nodes_unexpected_runner_error_is_the_fixed_fail(deploy):
    def boom(argv):
        raise RuntimeError(PLANTED_SECRET)

    results = _by_name(doctor.run_checks(_io(deploy, ssh_runner=boom)))
    assert results["nodes"] == CheckResult("nodes", FAIL, doctor.UNEXPECTED_HINT)


def test_default_ssh_runner_is_the_rhosp_runner_looked_up_at_call_time(monkeypatch):
    calls = []
    monkeypatch.setattr(rhosp, "run_ssh", _fake_ssh(calls))
    argv = rhosp.ssh_argv(NODES[0], None, "version")
    assert DoctorIO().ssh_runner(argv) == RunResult(0, VERSION_OUT, b"")
    assert calls == [argv]


# --------------------------------------------------------------------------
# isolation-sudo
# --------------------------------------------------------------------------


def _sudo(run_fn):
    return doctor.check_sudo(DoctorIO(run_fn=run_fn), doctor._State())


def test_sudo_argv_is_fixed():
    assert doctor.SUDO_ARGV == ("/usr/bin/sudo", "-n", "true")
    calls = []
    _sudo(_fake_run(calls))
    assert calls[0][0] == ["/usr/bin/sudo", "-n", "true"]


def test_sudo_passwordless_is_a_fail_and_output_hidden():
    result = _sudo(lambda argv, env: (0, PLANTED_SECRET.encode()))
    assert result == CheckResult("isolation-sudo", FAIL, doctor.SUDO_PASSWORDLESS)


@pytest.mark.parametrize("code", [1, 2, 127, -9])
def test_sudo_refused_is_a_pass(code):
    result = _sudo(lambda argv, env: (code, PLANTED_SECRET.encode()))
    assert result == CheckResult("isolation-sudo", PASS, doctor.SUDO_OK)


def test_sudo_missing_is_a_pass():
    def missing(argv, env):
        raise FileNotFoundError(errno.ENOENT, "No such file", argv[0])

    assert _sudo(missing) == CheckResult("isolation-sudo", PASS, doctor.SUDO_OK)


@pytest.mark.parametrize(
    "exc", [TimeoutError("t"), PermissionError(errno.EACCES, "denied"), OSError(errno.EIO, "io")]
)
def test_sudo_unknown_is_a_fail(exc):
    def raising(argv, env):
        raise exc

    assert _sudo(raising) == CheckResult("isolation-sudo", FAIL, doctor.SUDO_UNKNOWN)


# --------------------------------------------------------------------------
# provider-cli
# --------------------------------------------------------------------------


def _provider(io, config=None):
    state = doctor._State(config=config)
    return doctor.check_provider_cli(io, state)


def _home_io(home, **kw):
    kw.setdefault("passwd_home", lambda: str(home))
    kw.setdefault("run_fn", _fake_run())
    return DoctorIO(**kw)


@pytest.fixture
def agent_home(tmp_path):
    return _make_agent_home(tmp_path / "agent")


def test_provider_cli_pass_shows_only_the_version(agent_home):
    result = _provider(_home_io(agent_home), Config())
    assert result == CheckResult("provider-cli", PASS, "provider CLI: installed (version 2.1.7)")


@pytest.mark.parametrize(
    "agent",
    [None, AgentConfig(provider="claude-code")],
)
def test_provider_cli_claude_code_and_default_run_the_cli(agent_home, agent):
    calls = []
    result = _provider(_home_io(agent_home, run_fn=_fake_run(calls)), Config(agent=agent))
    assert result.state == PASS
    assert len(calls) == 1


def test_provider_cli_invalid_config_still_checks_the_cli(agent_home):
    calls = []
    result = _provider(_home_io(agent_home, run_fn=_fake_run(calls)), None)
    assert result.state == PASS and len(calls) == 1


def test_provider_cli_openai_compat_runs_nothing():
    cfg = Config(agent=AgentConfig(provider="openai-compat", model="m"))
    io = DoctorIO(run_fn=_fail_hard, passwd_home=_fail_hard, lstat_fn=_fail_hard)
    assert _provider(io, cfg) == CheckResult("provider-cli", PASS, doctor.PROVIDER_OPENAI)


def test_provider_cli_missing_is_a_fail(tmp_path):
    io = _home_io(tmp_path / "empty", run_fn=_fail_hard)
    assert _provider(io) == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_MISSING)


@pytest.mark.parametrize("home", ["", "relative/home"])
def test_provider_cli_unusable_home_is_missing(home):
    io = DoctorIO(passwd_home=lambda: home, run_fn=_fail_hard)
    assert _provider(io) == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_MISSING)


def test_provider_cli_not_executable_is_a_fixed_fail(agent_home):
    (agent_home / launcher.CLAUDE_INSTALL_REL).chmod(0o600)
    io = _home_io(agent_home, run_fn=_fail_hard)
    result = _provider(io)
    assert result == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_BAD)
    assert str(agent_home) not in result.hint


def test_provider_cli_dangling_symlink_is_a_fixed_fail(agent_home):
    cli_path = agent_home / launcher.CLAUDE_INSTALL_REL
    cli_path.unlink()
    cli_path.symlink_to(agent_home / "gone")
    io = _home_io(agent_home, run_fn=_fail_hard)
    assert _provider(io) == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_BAD)


def test_provider_cli_symlink_to_executable_is_accepted(agent_home):
    cli_path = agent_home / launcher.CLAUDE_INSTALL_REL
    target = agent_home / ".local" / "share" / "claude" / "versions" / "2.1.7"
    target.parent.mkdir(parents=True)
    cli_path.rename(target)
    cli_path.symlink_to(target)
    calls = []
    assert _provider(_home_io(agent_home, run_fn=_fake_run(calls))).state == PASS
    assert calls[0][0] == [str(cli_path), "--version"]  # the installed path, not the target


@pytest.mark.parametrize(
    "outcome",
    [
        (1, CLAUDE_VERSION_OUT),
        (0, b""),
        (0, b"Claude Code\n2.1.7\n"),
        (0, b"v2.1.7\n"),
        (0, b"2.1\n"),
        (0, b"2.1.7.4\n"),
        (0, b"12345.1.1\n"),
        (0, b"2.1.7-" + PLANTED_SECRET.encode() + b"\n"),
        (0, "2.1.7\u00e9".encode()),
        (0, b"\xff\xfe2.1.7"),
        (0, b"2.1.7\x1b[0m\n"),
        (0, b" 2.1.7\n"),
    ],
)
def test_provider_cli_bad_version_is_a_fixed_fail(agent_home, outcome):
    result = _provider(_home_io(agent_home, run_fn=lambda argv, env: outcome))
    assert result == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_BROKEN)


@pytest.mark.parametrize("out", [b"2.1.7\n", b"2.1.7", b"2.1.7 (Claude Code)\nmore", b"10.20.30\t"])
def test_provider_cli_good_versions(agent_home, out):
    result = _provider(_home_io(agent_home, run_fn=lambda argv, env: (0, out)))
    assert result.state == PASS
    assert result.hint == f"provider CLI: installed (version {out.split()[0].decode()})"


def test_provider_cli_long_output_is_capped_before_parsing(agent_home):
    out = b"2.1.7" + b"x" * (doctor.MAX_STDOUT_BYTES * 4)
    result = _provider(_home_io(agent_home, run_fn=lambda argv, env: (0, out)))
    assert result.state == FAIL


@pytest.mark.parametrize(
    "exc", [TimeoutError("t"), FileNotFoundError(errno.ENOENT, "x"), OSError(errno.EIO, "io")]
)
def test_provider_cli_runner_errors_are_a_fixed_fail(agent_home, exc):
    def raising(argv, env):
        raise exc

    result = _provider(_home_io(agent_home, run_fn=raising))
    assert result == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_BROKEN)


def test_provider_cli_not_logged_in_is_a_warn(tmp_path):
    home = _make_agent_home(tmp_path / "agent", login=False)
    result = _provider(_home_io(home))
    assert result == CheckResult(
        "provider-cli", WARN, doctor.PROVIDER_CLI_NO_LOGIN.format(version="2.1.7")
    )


def test_provider_cli_login_symlink_is_a_warn(agent_home):
    creds = agent_home / doctor.CLAUDE_CREDENTIALS_REL
    target = agent_home / "elsewhere.json"
    creds.rename(target)
    creds.symlink_to(target)
    result = _provider(_home_io(agent_home))
    assert result == CheckResult(
        "provider-cli", WARN, doctor.PROVIDER_CLI_LOGIN_ODD.format(version="2.1.7")
    )


def test_provider_cli_login_directory_is_a_warn(tmp_path):
    home = _make_agent_home(tmp_path / "agent", login=False)
    (home / doctor.CLAUDE_CREDENTIALS_REL).mkdir(parents=True)
    result = _provider(_home_io(home))
    assert result.state == WARN
    assert result.hint == doctor.PROVIDER_CLI_LOGIN_ODD.format(version="2.1.7")


def test_provider_cli_login_lstat_error_is_a_warn(agent_home):
    creds = str(agent_home / doctor.CLAUDE_CREDENTIALS_REL)

    def lstat_fn(path):
        if path == creds:
            raise PermissionError(errno.EACCES, "denied")
        return os.lstat(path)

    result = _provider(_home_io(agent_home, lstat_fn=lstat_fn))
    assert result.state == WARN
    assert result.hint == doctor.PROVIDER_CLI_LOGIN_ODD.format(version="2.1.7")


def test_provider_cli_login_file_is_never_opened(agent_home, monkeypatch):
    creds = str(agent_home / doctor.CLAUDE_CREDENTIALS_REL)
    real_open = os.open
    seen = []

    def guarded_open(path, flags, *args, **kwargs):
        if os.fspath(path) == creds:
            pytest.fail("the credentials file was opened", pytrace=False)
        return real_open(path, flags, *args, **kwargs)

    def lstat_fn(path):
        seen.append(path)
        return os.lstat(path)

    monkeypatch.setattr(os, "open", guarded_open)
    monkeypatch.setattr("builtins.open", _fail_hard)
    io = _home_io(agent_home, lstat_fn=lstat_fn, open_fn=_fail_hard, read_profile=_fail_hard)
    result = _provider(io)
    assert result.state == PASS
    assert creds in seen
    assert PLANTED_SECRET not in result.hint


def test_installed_claude_public_matches_private(agent_home, tmp_path):
    assert launcher.installed_claude(str(agent_home)) == str(
        agent_home / launcher.CLAUDE_INSTALL_REL
    )
    assert launcher.installed_claude(str(tmp_path / "none")) is None
    (agent_home / launcher.CLAUDE_INSTALL_REL).chmod(0o600)
    with pytest.raises(launcher.LaunchError):
        launcher.installed_claude(str(agent_home))


def test_passwd_home_uses_the_passwd_lookup(monkeypatch):
    monkeypatch.setattr(launcher, "_home_dir", lambda uid: f"/passwd/{uid}")
    assert launcher.passwd_home(42) == "/passwd/42"


def test_cli_not_logged_in_is_a_warn(env):
    (env / "home" / doctor.CLAUDE_CREDENTIALS_REL).unlink()
    result = _doctor(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[3] == (
        "WARN  provider-cli  " + doctor.PROVIDER_CLI_NO_LOGIN.format(version="2.1.7")
    )


def test_cli_passwordless_sudo_fails(env, monkeypatch):
    monkeypatch.setattr(doctor, "run_process", _fake_run(sudo=0))
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[5] == f"FAIL  isolation-sudo  {doctor.SUDO_PASSWORDLESS}"


def test_cli_openai_compat_runs_only_sudo(env, monkeypatch):
    cfg = (env / "config.yaml").read_text(encoding="utf-8")
    (env / "config.yaml").write_text(
        cfg + "agent:\n  provider: openai-compat\n  base_url: https://llm.example.com/v1\n"
        "  model: m\n  api_key_env: OSTACK_AGENT_API_KEY\n",
        encoding="utf-8",
    )
    calls = []
    monkeypatch.setattr(doctor, "run_process", _fake_run(calls))
    result = _doctor(env)
    assert result.exit_code == 0, result.output
    assert f"PASS  provider-cli  {doctor.PROVIDER_OPENAI}" in result.stdout
    assert [argv for argv, _env in calls] == [["/usr/bin/sudo", "-n", "true"]]


CONFIG_NODES = (
    "ssh_user: ostack-ro\n"
    "nodes:\n"
    "  - name: controller-0\n    address: controller-0.example.test\n    roles: [controller]\n"
    "  - name: compute-0\n    address: 192.0.2.31\n    roles: [compute]\n"
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temporary home, config and deploy root; no process, no socket."""
    home = tmp_path / "home"
    deploy = _make_deploy(home / "ostack-agent")
    (tmp_path / "config.yaml").write_text(
        f"platform: rhosp\ndeploy_root: {deploy}\n{CONFIG_NODES}", encoding="utf-8"
    )
    _make_agent_home(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "OVERCLOUDRC_PATH", str(tmp_path / "absent" / "overcloudrc"))
    _fake_extras(monkeypatch, found=True)
    monkeypatch.setattr(launcher, "passwd_home", lambda uid: str(home))
    monkeypatch.setattr(doctor, "run_process", _fake_run())
    monkeypatch.setattr(rhosp, "run_ssh", _fake_ssh())
    for name in ("launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, name, _fail_hard)
    for name in ("Popen", "run", "call", "check_call", "check_output", "getoutput"):
        monkeypatch.setattr(subprocess, name, _fail_hard)
    for name in (
        "system",
        "popen",
        "fork",
        "forkpty",
        "posix_spawn",
        "posix_spawnp",
        "execv",
        "execve",
        "execvp",
        "execvpe",
        "execl",
        "execle",
        "execlp",
        "execlpe",
        "spawnv",
        "spawnve",
        "spawnvp",
        "spawnvpe",
    ):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _fail_hard)
    for name in ("socket", "create_connection", "socketpair", "getaddrinfo"):
        monkeypatch.setattr(socket, name, _fail_hard)
    return tmp_path


def _doctor(root, args=(), env_vars=None):
    before = _snapshot(root)
    result = runner.invoke(agent_cli.app, ["doctor", *args], env=env_vars)
    assert _snapshot(root) == before  # nothing written or touched
    for text in (result.stdout, result.stderr):
        assert PLANTED_SECRET not in text
        assert str(root) not in text
        assert "/home/" not in text
    for line in result.stdout.splitlines():
        assert line.isascii() and line.isprintable()
    return result


def test_cli_all_pass(env):
    result = _doctor(env)
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        f"PASS  config  {doctor.CONFIG_OK}",
        f"PASS  profile  {doctor.PROFILE_OK}",
        "PASS  nodes  all 2 node(s) answer the node wrapper (protocol 2)",
        "PASS  provider-cli  provider CLI: installed (version 2.1.7)",
        f"PASS  isolation-overcloudrc  {doctor.OVERCLOUDRC_OK}",
        f"PASS  isolation-sudo  {doctor.SUDO_OK}",
        f"PASS  extras  {doctor.EXTRAS_OK}",
        "doctor: 7 pass, 0 warn, 0 fail",
    ]


def test_cli_warn_only_exits_zero(env, monkeypatch):
    _fake_extras(monkeypatch, found=False)
    result = _doctor(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[6].startswith("WARN  extras  ")
    assert result.stdout.splitlines()[-1] == "doctor: 6 pass, 1 warn, 0 fail"


def test_cli_json(env):
    result = _doctor(env, ["--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert [c["name"] for c in data["checks"]] == NAMES
    assert all(set(c) == {"name", "state", "hint"} for c in data["checks"])
    assert data["summary"] == {"pass": 7, "warn": 0, "fail": 0}


def test_cli_readable_overcloudrc_fails_and_is_never_read(env, monkeypatch):
    planted = env / "stack" / "overcloudrc"
    planted.parent.mkdir()
    planted.write_text(OVERCLOUDRC_TEXT, encoding="utf-8")
    monkeypatch.setattr(doctor, "OVERCLOUDRC_PATH", str(planted))
    real_open, real_read = os.open, os.read
    fds = []

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if os.fspath(path) == str(planted):
            fds.append(fd)
        return fd

    def guarded_read(fd, n):
        if fd in fds:
            pytest.fail("the overcloudrc was read", pytrace=False)
        return real_read(fd, n)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "read", guarded_read)
    result = _doctor(env)
    assert len(fds) == 1
    assert result.exit_code == 1
    assert f"FAIL  isolation-overcloudrc  {doctor.OVERCLOUDRC_OPENABLE}" in result.stdout
    assert result.stdout.splitlines()[-1] == "doctor: 6 pass, 0 warn, 1 fail"
    assert "OS_PASSWORD" not in result.stdout and "192.0.2.10" not in result.stdout


def test_cli_invalid_config_fails_without_its_text(env):
    (env / "config.yaml").write_text(
        f"platform: rhosp\nbogus_key: {PLANTED_SECRET}\n", encoding="utf-8"
    )
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[0] == f"FAIL  config  {doctor.CONFIG_BAD}"
    assert "config.yaml" in result.stdout  # the hint names the file, not its path


def test_cli_profile_failure(env):
    (env / "home" / "ostack-agent" / launcher.LOCAL_SETTINGS_REL).write_text("{}")
    result = _doctor(env)
    assert result.exit_code == 1
    assert f"FAIL  profile  {doctor.PROFILE_LOCAL_SETTINGS}" in result.stdout


def test_cli_node_failure_exits_one_without_address_or_stderr(env, monkeypatch):
    calls = []
    answers = {"192.0.2.31": RunResult(255, b"", f"no route {PLANTED_SECRET}".encode())}
    monkeypatch.setattr(rhosp, "run_ssh", _fake_ssh(calls, answers))
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[2] == (
        "FAIL  nodes  1 of 2 node(s) do not answer the node wrapper (protocol 2): compute-0; "
        "rerun node-wrapper/install.yml or runtime/write-agent-ssh-trust.sh"
    )
    assert "192.0.2.31" not in result.stdout and "example.test" not in result.stdout
    assert [argv[-1] for argv in calls] == ["version", "version"]


def test_cli_json_nodes_entry(env):
    data = json.loads(_doctor(env, ["--json"]).stdout)
    (entry,) = [c for c in data["checks"] if c["name"] == "nodes"]
    assert entry == {
        "name": "nodes",
        "state": "PASS",
        "hint": "all 2 node(s) answer the node wrapper (protocol 2)",
    }


def test_cli_without_nodes_is_a_warn_and_runs_no_ssh(env, monkeypatch):
    cfg = (env / "config.yaml").read_text(encoding="utf-8")
    (env / "config.yaml").write_text(cfg.split("ssh_user:", 1)[0], encoding="utf-8")
    monkeypatch.setattr(rhosp, "run_ssh", _fail_hard)
    result = _doctor(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[2] == f"WARN  nodes  {doctor.NODES_NONE}"


USAGE_LINE = "ostack-agent doctor: invalid arguments (see 'ostack-agent doctor --help')\n"


@pytest.mark.parametrize(
    "args",
    [
        ["extra"],
        ["--foo"],
        [PLANTED_SECRET],
        [f"--{PLANTED_SECRET}"],
        ["--json", PLANTED_SECRET],
        [f"--json={PLANTED_SECRET}"],
    ],
)
def test_cli_usage_errors_are_fixed_and_not_echoed(env, monkeypatch, args):
    monkeypatch.setattr(doctor, "run_checks", _fail_hard)
    monkeypatch.setattr(doctor, "load_config", _fail_hard)
    monkeypatch.setenv("OSTACK_AGENT_SESSION", "1")  # usage errors come first
    result = _doctor(env, args)
    assert result.exit_code == 2
    assert result.stdout == ""
    assert result.stderr == USAGE_LINE
    assert PLANTED_SECRET not in result.output


@pytest.mark.parametrize("name", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
def test_cli_nesting_guard_before_config(env, monkeypatch, name):
    monkeypatch.setattr(doctor, "run_checks", _fail_hard)
    monkeypatch.setattr(doctor, "load_config", _fail_hard)
    monkeypatch.setenv(name, "")
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "refusing" in result.stderr


def test_doctor_is_an_agent_command():
    import typer.main

    group = typer.main.get_command(agent_cli.app)
    assert isinstance(group.commands["doctor"], agent_cli.AgentCommand)
    assert "doctor" in agent_cli.ARGUMENT_CHECKED_COMMANDS


# --------------------------------------------------------------------------
# imports and docs
# --------------------------------------------------------------------------


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * node.level) + (node.module or "")
            names.add(mod)
            names.update(f"{mod}.{alias.name}" for alias in node.names)
    return names


def test_doctor_imports_no_process_socket_or_agent_module():
    for name in _imports(PKG / "doctor.py"):
        top = name.split(".")[0]
        assert top in (
            "errno",
            "importlib",
            "json",
            "os",
            "re",
            "stat",
            "subprocess",
            "dataclasses",
            "typing",
            "ostack_agent",
        ), name
        if top == "ostack_agent":
            assert name in (
                "ostack_agent",
                "ostack_agent.launcher",
                "ostack_agent.config",
                "ostack_agent.config.Config",
                "ostack_agent.config.ConfigError",
                "ostack_agent.config.load_config",
                "ostack_agent.platform",
                "ostack_agent.platform.rhosp",
            ), name


def _run_process_nodes(tree):
    (func,) = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "run_process"
    ]
    return {id(node) for node in ast.walk(func)}


def test_subprocess_only_in_the_default_runner():
    tree = ast.parse((PKG / "doctor.py").read_text(encoding="utf-8"))
    inside = _run_process_nodes(tree)
    found = 0
    for node in ast.walk(tree):
        names = []
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [alias.name for alias in node.names] + [getattr(node, "module", "") or ""]
        elif isinstance(node, ast.Name):
            names = [node.id]
        elif isinstance(node, ast.Attribute):
            names = [node.attr]
        if any("subprocess" in name for name in names):
            assert id(node) in inside, ast.dump(node)
            found += 1
        if isinstance(node, ast.keyword) and node.arg == "shell":
            assert isinstance(node.value, ast.Constant) and node.value.value is False
    assert found > 0
    assert "shell=True" not in (PKG / "doctor.py").read_text(encoding="utf-8")


def test_doctor_has_no_process_or_write_calls():
    tree = ast.parse((PKG / "doctor.py").read_text(encoding="utf-8"))
    inside = _run_process_nodes(tree)
    for node in ast.walk(tree):
        if id(node) in inside:
            continue  # the default runner: see test_subprocess_only_in_the_default_runner
        if isinstance(node, ast.Attribute):
            assert node.attr not in (
                "read",
                "write",
                "system",
                "popen",
                "fork",
                "posix_spawn",
                "unlink",
                "rename",
                "replace",
                "mkdir",
            ), node.attr
            assert not node.attr.startswith(("exec", "spawn")), node.attr
        if isinstance(node, ast.Name):
            assert node.id not in ("open", "print", "subprocess", "socket"), node.id


READ_TOOL_PATHS = ["cli.py", "readonly.py", "normalize.py", "detect.py", "api", "platform"]


def test_only_agent_cli_imports_doctor():
    importers = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel == "doctor.py":
            continue
        if any("doctor" in name for name in _imports(path)):
            importers.append(rel)
    assert importers == ["agent_cli.py"]
    for rel in READ_TOOL_PATHS:
        path = PKG / rel
        for file in sorted(path.rglob("*.py")) if path.is_dir() else [path]:
            assert "doctor" not in file.read_text(encoding="utf-8"), file


def test_agents_md_and_readme_mention_doctor():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "doctor.py" in agents
    assert "`doctor`" in agents
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "### `ostack-agent doctor`" in readme
    assert "| `ostack-agent doctor [--json]` |" in readme
    assert "- `nodes`: with `platform: rhosp`" in readme
