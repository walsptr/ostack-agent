"""Tests for ``ostack-agent doctor`` (R3-24a): local checks that start no process.

Every check is tested with fake I/O (``DoctorIO``) and with temporary
directories; the CLI tests use a temporary ``config.yaml``, deploy root and
a planted fake ``overcloudrc`` (never the real ``/home/stack``). Every way
to start a process or open a socket fails hard. The planted values are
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
from ostack_agent.config import Config, ConfigError
from ostack_agent.doctor import FAIL, PASS, WARN, CheckResult, DoctorIO

runner = CliRunner()

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
REPO_PROFILE = ROOT / "runtime" / "claude-settings.json"
PLANTED_SECRET = "planted-fake-password-0123456789"  # noqa: S105 - fake value
OVERCLOUDRC_TEXT = (
    f"export OS_PASSWORD={PLANTED_SECRET}\nexport OS_AUTH_URL=https://192.0.2.10:13000\n"
)
NAMES = ["config", "profile", "isolation-overcloudrc", "extras"]


def _fail_hard(*args, **kwargs):
    pytest.fail("doctor reached a process, socket or forbidden path", pytrace=False)


def _make_deploy(root: Path) -> Path:
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / launcher.PROFILE_REL)
    return root


@pytest.fixture
def deploy(tmp_path):
    return _make_deploy(tmp_path / "deploy")


def _cfg(root) -> Config:
    return Config(deploy_root=str(root))


def _io(root=None, **kw) -> DoctorIO:
    """Fake I/O: a valid config with ``root``, a missing overcloudrc, both extras."""
    kw.setdefault("load_config", lambda: _cfg(root) if root is not None else Config())
    kw.setdefault("open_fn", _enoent)
    kw.setdefault("close_fn", _fail_hard)
    kw.setdefault("find_spec", lambda name: object())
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
        if other != index:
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
    )
    results = doctor.run_checks(io)
    assert [r.name for r in results] == NAMES
    assert all(r.state == FAIL and r.hint == doctor.UNEXPECTED_HINT for r in results)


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


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Temporary home, config and deploy root; no process, no socket."""
    home = tmp_path / "home"
    deploy = _make_deploy(home / "ostack-agent")
    (tmp_path / "config.yaml").write_text(
        f"platform: rhosp\ndeploy_root: {deploy}\n", encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "OVERCLOUDRC_PATH", str(tmp_path / "absent" / "overcloudrc"))
    _fake_extras(monkeypatch, found=True)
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
        f"PASS  isolation-overcloudrc  {doctor.OVERCLOUDRC_OK}",
        f"PASS  extras  {doctor.EXTRAS_OK}",
        "doctor: 4 pass, 0 warn, 0 fail",
    ]


def test_cli_warn_only_exits_zero(env, monkeypatch):
    _fake_extras(monkeypatch, found=False)
    result = _doctor(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[3].startswith("WARN  extras  ")
    assert result.stdout.splitlines()[-1] == "doctor: 3 pass, 1 warn, 0 fail"


def test_cli_json(env):
    result = _doctor(env, ["--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert [c["name"] for c in data["checks"]] == NAMES
    assert all(set(c) == {"name", "state", "hint"} for c in data["checks"])
    assert data["summary"] == {"pass": 4, "warn": 0, "fail": 0}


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
    assert result.stdout.splitlines()[-1] == "doctor: 3 pass, 0 warn, 1 fail"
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
            ), name


def test_doctor_has_no_process_or_write_calls():
    tree = ast.parse((PKG / "doctor.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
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
