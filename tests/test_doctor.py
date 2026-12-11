"""Tests for ``ostack-agent doctor`` (R3-24a/b/c/d/e): installation checks.

Every check is tested with fake I/O (``DoctorIO``, including a fake process
runner and a fake ssh runner) and with temporary directories; the CLI
tests use a temporary ``config.yaml`` (RHOSP with two fake nodes), deploy
root, agent home with a fake installed ``claude``, a fake ``clouds.yaml``
(fictitious secrets and host) and a planted fake ``overcloudrc`` (never the
real ``/home/stack``). The default runner is replaced by a fake in the CLI
tests and only inspected with a fake ``subprocess.run``; every other way to
start a process or open a socket fails hard. The planted values are fake
and must never appear in any output.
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

from ostack_agent import agent_cli, cli, doctor, launcher, provider_token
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
    "clouds",
    "cloud-auth",
    "credential-expiry",
    "credential-role",
    "profile",
    "nodes",
    "provider-cli",
    "isolation-overcloudrc",
    "isolation-sudo",
    "extras",
    "locale",
]
AGENT_HOME = "agent-home"
VENV_BIN = "venv-bin"
QUOTA_ARGS = ["info", "quota"]
CREDENTIAL_ARGS = ["info", "credential", "--json"]
#: ``ostack info credential --json`` of a credential with 30 days left (fake).
CREDENTIAL_OUT = json.dumps(
    {
        "id": "0f1e2d3c4b5a",
        "name": "planted-user",
        "expires_at": "2099-01-31T00:00:00Z",
        "expires_in": "30d 0h",
        "expires_in_seconds": 30 * 86400,
        "role": "reader",
        "access_rules": 0,
    }
).encode()
CLAUDE_VERSION_OUT = b"2.1.7 (Claude Code)\n"
CLOUD = "overcloud-reader"
PLANTED_APP_SECRET = "planted-fake-app-cred-secret-9876543210"  # noqa: S105 - fake value
PLANTED_AUTH_HOST = "keystone.planted.example.test"
PLANTED_FIELDS = (
    PLANTED_SECRET,
    PLANTED_APP_SECRET,
    PLANTED_AUTH_HOST,
    "planted-project",
    "planted-user",
    "0f1e2d3c4b5a",
)
CLOUDS_YAML = (
    "clouds:\n"
    f"  {CLOUD}:\n"
    "    auth:\n"
    f"      auth_url: https://{PLANTED_AUTH_HOST}:13000\n"
    "      application_credential_id: 0f1e2d3c4b5a\n"
    f"      application_credential_secret: {PLANTED_APP_SECRET}\n"
    "    auth_type: v3applicationcredential\n"
    "    region_name: regionOne\n"
    "  other:\n"
    "    auth:\n"
    f"      auth_url: https://{PLANTED_AUTH_HOST}:5000\n"
    "      username: planted-user\n"
    f"      password: {PLANTED_SECRET}\n"
    "      project_name: planted-project\n"
)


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
    _write_clouds(home)
    return home


def _write_clouds(home: Path, text: str = CLOUDS_YAML, mode: int = 0o600) -> Path:
    """The agent's ``clouds.yaml`` (fake values) below ``home``."""
    path = home / doctor.CLOUDS_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _make_venv_bin(path: Path) -> Path:
    """A venv ``bin`` with an executable fake ``ostack`` (never run)."""
    path.mkdir(parents=True, exist_ok=True)
    tool = path / doctor.OSTACK_TOOL
    tool.write_text("#!/bin/false\n", encoding="utf-8")
    tool.chmod(0o700)
    return path


def _make_deploy(root: Path) -> Path:
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / launcher.PROFILE_REL)
    _make_agent_home(root.parent / AGENT_HOME)
    _make_venv_bin(root.parent / VENV_BIN)
    return root


def _fake_run(
    calls=None,
    sudo=1,
    claude=(0, CLAUDE_VERSION_OUT),
    auth=(0, b""),
    timeouts=None,
    cred=(0, CREDENTIAL_OUT),
    locale=(0, b"UTF-8\n"),
):
    """A fake runner: ``sudo -n true`` exits ``sudo``; ``claude --version`` gives
    ``claude``; ``ostack info quota`` gives ``auth``, ``ostack info credential
    --json`` gives ``cred`` and ``locale charmap`` gives ``locale`` (or raises
    them)."""

    def run(argv, env, timeout=None):
        if calls is not None:
            calls.append((argv, env))
        if timeouts is not None:
            timeouts.append(timeout)
        if argv[0] == "/usr/bin/sudo":
            return sudo, b""
        if argv[0] == "/usr/bin/locale":
            if isinstance(locale, BaseException):
                raise locale
            return locale
        if argv[1:] == QUOTA_ARGS:
            if isinstance(auth, BaseException):
                raise auth
            return auth
        if argv[1:] == CREDENTIAL_ARGS:
            if isinstance(cred, BaseException):
                raise cred
            return cred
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
    return Config(
        platform="rhosp", ssh_user="ostack-ro", nodes=NODES, deploy_root=str(root), cloud=CLOUD
    )


def _io(root=None, **kw) -> DoctorIO:
    """Fake I/O: a valid config with ``root``, a missing overcloudrc, both extras,
    an installed and logged-in ``claude`` and no password-less sudo."""
    kw.setdefault("load_config", lambda: _cfg(root) if root is not None else Config())
    home = Path(root).parent / AGENT_HOME if root is not None else Path("/nonexistent-home")
    kw.setdefault("passwd_home", lambda: str(home))
    kw.setdefault("run_fn", _fake_run())
    kw.setdefault("open_fn", _enoent_overcloudrc)
    kw.setdefault("find_spec", lambda name: object())
    kw.setdefault("ssh_runner", _fake_ssh())
    venv = Path(root).parent / VENV_BIN if root is not None else Path("/nonexistent-venv")
    kw.setdefault("venv_bin", lambda: str(venv))
    kw.setdefault("getenv", lambda name: None)
    kw.setdefault("token_state", lambda: doctor.TOKEN_ABSENT)
    return DoctorIO(**kw)


def _enoent(path, flags):
    raise FileNotFoundError(errno.ENOENT, "No such file or directory")


def _enoent_overcloudrc(path, flags):
    """A missing overcloudrc; every other path (clouds.yaml) is really opened."""
    if path == doctor.OVERCLOUDRC_PATH:
        _enoent(path, flags)
    return os.open(path, flags)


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
        elif index == 0 and result.name == "clouds":
            assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_NO_CONFIG)
        elif index in (0, 1) and result.name == "cloud-auth":
            # No config or no clouds state: no process is started.
            assert result == CheckResult("cloud-auth", WARN, doctor.CLOUD_AUTH_SKIPPED)
        elif index in (0, 1, 2) and result.name in ("credential-expiry", "credential-role"):
            # cloud-auth did not pass: no process is started.
            assert result == CheckResult(result.name, WARN, doctor.CREDENTIAL_SKIPPED)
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
        fstat_fn=boom,
        read_fn=boom,
        geteuid=boom,
        find_spec=boom,
        access_fn=boom,
        passwd_home=boom,
        run_fn=boom,
        ssh_runner=boom,
        venv_bin=boom,
        getenv=boom,
    )
    results = doctor.run_checks(io)
    assert [r.name for r in results] == NAMES
    for result in results:
        # Without a config the nodes, clouds and cloud-auth checks run nothing.
        if result.name == "cloud-auth":
            assert result == CheckResult("cloud-auth", WARN, doctor.CLOUD_AUTH_SKIPPED)
            continue
        if result.name in ("credential-expiry", "credential-role"):
            assert result == CheckResult(result.name, WARN, doctor.CREDENTIAL_SKIPPED)
            continue
        hint = {
            "nodes": doctor.NODES_NO_CONFIG,
            "clouds": doctor.CLOUDS_NO_CONFIG,
        }.get(result.name, doctor.UNEXPECTED_HINT)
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
# clouds
# --------------------------------------------------------------------------


def _clouds_state(cloud=CLOUD):
    return doctor._State(config=Config(platform="rhosp", cloud=cloud))


def _clouds(home, cloud=CLOUD, **kw):
    """``check_clouds`` alone with ``home`` as passwd home; no process, no ssh."""
    kw.setdefault("passwd_home", lambda: str(home))
    kw.setdefault("run_fn", _fail_hard)
    kw.setdefault("ssh_runner", _fail_hard)
    kw.setdefault("load_config", _fail_hard)
    return doctor.check_clouds(DoctorIO(**kw), _clouds_state(cloud))


def _assert_nothing_shown(results):
    texts = [doctor.render_json(results), *doctor.render_text(results)]
    texts += [r.hint for r in results]
    for text in texts:
        for planted in PLANTED_FIELDS:
            assert planted not in text
        assert "/home" not in text and "~" not in text and "auth_url" not in text


@pytest.fixture
def agent_home_clouds(tmp_path):
    home = tmp_path / "agent"
    _write_clouds(home)
    return home


class _Recorder:
    """Real os.open/fstat/read/close that record what they were given."""

    def __init__(self):
        self.opened = []
        self.closed = []
        self.reads = []

    def open_fn(self, path, flags):
        fd = os.open(path, flags)
        self.opened.append((path, flags, fd))
        return fd

    def close_fn(self, fd):
        self.closed.append(fd)
        os.close(fd)

    def read_fn(self, fd, size):
        self.reads.append(size)
        return os.read(fd, size)

    def io_kw(self):
        return {"open_fn": self.open_fn, "close_fn": self.close_fn, "read_fn": self.read_fn}

    def assert_closed(self):
        assert [fd for _p, _f, fd in self.opened] == self.closed


def test_clouds_is_after_config_and_before_profile():
    names = [name for name, _check in doctor.CHECKS]
    assert names.index("clouds") == names.index("config") + 1
    assert names.index("clouds") + 4 == names.index("profile")


def test_clouds_pass_shows_only_the_cloud_name(agent_home_clouds):
    rec = _Recorder()
    result = _clouds(agent_home_clouds, **rec.io_kw())
    assert result == CheckResult(
        "clouds", PASS, f"clouds.yaml is private to this user and has the entry '{CLOUD}'"
    )
    ((path, flags, _fd),) = rec.opened
    assert path == str(agent_home_clouds / ".config" / "openstack" / "clouds.yaml")
    assert flags == doctor.CLOUDS_FLAGS
    rec.assert_closed()
    _assert_nothing_shown([result])


def test_clouds_flags_are_read_only_nofollow_nonblock():
    flags = doctor.CLOUDS_FLAGS
    for bit in (os.O_NOFOLLOW, os.O_NONBLOCK, os.O_NOCTTY, os.O_CLOEXEC):
        assert flags & bit
    for bit in (os.O_WRONLY, os.O_RDWR, os.O_CREAT, os.O_TRUNC, os.O_APPEND):
        assert not flags & bit
    assert doctor.CLOUDS_REL == ".config/openstack/clouds.yaml"


def test_clouds_path_matches_the_credential_script():
    text = (ROOT / "runtime" / "create-reader-credential.sh").read_text(encoding="utf-8")
    assert "~ostack-agent/.config/openstack/clouds.yaml" in text
    assert "readonly CLOUD_NAME=overcloud-reader" in text
    assert f'"auth_type": "{doctor.CLOUDS_AUTH_TYPE}"' in text


def test_clouds_ignores_other_clouds_yaml_locations(tmp_path, monkeypatch):
    other = _write_clouds(tmp_path / "elsewhere")
    monkeypatch.setenv("OS_CLIENT_CONFIG_FILE", str(other))
    monkeypatch.chdir(other.parent)
    (other.parent / "clouds.yaml").write_text(CLOUDS_YAML, encoding="utf-8")
    result = _clouds(tmp_path / "agent-without-clouds")
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_MISSING)


@pytest.mark.parametrize("entry", ["password-entry", "no-type"])
def test_clouds_not_an_application_credential_is_a_warn(tmp_path, entry):
    home = tmp_path / "agent"
    _write_clouds(
        home,
        CLOUDS_YAML
        + "  password-entry:\n    auth_type: password\n"
        + f"    auth:\n      password: {PLANTED_SECRET}\n"
        + f"  no-type:\n    auth:\n      auth_url: https://{PLANTED_AUTH_HOST}\n",
    )
    result = _clouds(home, cloud=entry)
    assert result == CheckResult("clouds", WARN, doctor.CLOUDS_NOT_APPCRED.format(cloud=entry))
    _assert_nothing_shown([result])


def test_clouds_invalid_config_fails_without_opening(tmp_path):
    io = DoctorIO(
        passwd_home=_fail_hard, open_fn=_fail_hard, run_fn=_fail_hard, ssh_runner=_fail_hard
    )
    result = doctor.check_clouds(io, doctor._State())
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_NO_CONFIG)


def test_clouds_without_cloud_in_config_fails_without_opening(agent_home_clouds):
    result = _clouds(agent_home_clouds, cloud=None, open_fn=_fail_hard)
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_NO_CLOUD)


@pytest.mark.parametrize("home", ["", "relative/home", "."])
def test_clouds_home_not_absolute_is_a_fixed_fail(home):
    result = _clouds(home, open_fn=_fail_hard)
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_NO_HOME)


def test_clouds_missing_file_or_directory(tmp_path):
    home = tmp_path / "agent"
    assert _clouds(home).hint == doctor.CLOUDS_MISSING
    (home / ".config" / "openstack").mkdir(parents=True)
    assert _clouds(home) == CheckResult("clouds", FAIL, doctor.CLOUDS_MISSING)


def test_clouds_parent_is_a_file_is_missing(tmp_path):
    home = tmp_path / "agent"
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "openstack").write_text("x", encoding="utf-8")
    assert _clouds(home) == CheckResult("clouds", FAIL, doctor.CLOUDS_MISSING)


def test_clouds_symlink_is_refused_and_not_followed(tmp_path):
    home = tmp_path / "agent"
    target = _write_clouds(tmp_path / "target")
    link = home / doctor.CLOUDS_REL
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    rec = _Recorder()
    result = _clouds(home, **rec.io_kw())
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_SYMLINK)
    assert rec.reads == [] and rec.closed == []


def test_clouds_directory_is_not_regular(tmp_path):
    home = tmp_path / "agent"
    (home / doctor.CLOUDS_REL).mkdir(parents=True)
    rec = _Recorder()
    assert _clouds(home, **rec.io_kw()) == CheckResult("clouds", FAIL, doctor.CLOUDS_NOT_REGULAR)
    assert rec.reads == []
    rec.assert_closed()


def test_clouds_fifo_is_not_regular_and_does_not_block(tmp_path):
    home = tmp_path / "agent"
    path = home / doctor.CLOUDS_REL
    path.parent.mkdir(parents=True)
    os.mkfifo(path, 0o600)
    rec = _Recorder()
    assert _clouds(home, **rec.io_kw()) == CheckResult("clouds", FAIL, doctor.CLOUDS_NOT_REGULAR)
    assert rec.reads == []
    rec.assert_closed()


def test_clouds_other_owner_is_a_fail(agent_home_clouds):
    rec = _Recorder()
    result = _clouds(agent_home_clouds, geteuid=lambda: os.geteuid() + 1, **rec.io_kw())
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_NOT_OWNED)
    assert rec.reads == []
    rec.assert_closed()


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644, 0o610, 0o601, 0o666, 0o620])
def test_clouds_group_or_other_bits_are_a_fail(tmp_path, mode):
    home = tmp_path / "agent"
    _write_clouds(home, mode=mode)
    rec = _Recorder()
    result = _clouds(home, **rec.io_kw())
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_MODE)
    assert "chmod 600" in result.hint
    assert rec.reads == []
    rec.assert_closed()


@pytest.mark.parametrize("mode", [0o600, 0o400, 0o700])
def test_clouds_private_modes_pass(tmp_path, mode):
    home = tmp_path / "agent"
    _write_clouds(home, mode=mode)
    assert _clouds(home).state == PASS


def test_clouds_too_large_by_fstat_is_not_read(tmp_path):
    home = tmp_path / "agent"
    _write_clouds(home, CLOUDS_YAML + "#" * doctor.CLOUDS_MAX_BYTES)
    rec = _Recorder()
    assert _clouds(home, **rec.io_kw()) == CheckResult("clouds", FAIL, doctor.CLOUDS_TOO_LARGE)
    assert rec.reads == []
    rec.assert_closed()


def test_clouds_too_large_by_read_is_bounded(tmp_path):
    """A file that grows after fstat: the bounded read still catches it."""
    home = tmp_path / "agent"
    _write_clouds(home, CLOUDS_YAML + "#" * (3 * doctor.CLOUDS_MAX_BYTES))
    small = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, os.geteuid(), 0, 10, 0, 0, 0))
    rec = _Recorder()
    result = _clouds(home, fstat_fn=lambda fd: small, **rec.io_kw())
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_TOO_LARGE)
    assert sum(rec.reads) == doctor.CLOUDS_MAX_BYTES + 1
    rec.assert_closed()


def test_clouds_read_is_bounded_even_when_read_returns_more():
    big = b"#" * (2 * doctor.CLOUDS_MAX_BYTES)
    regular = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 1000, 0, 10, 0, 0, 0))
    closed = []
    result = _clouds(
        "/fake-home",
        open_fn=lambda path, flags: 42,
        fstat_fn=lambda fd: regular,
        geteuid=lambda: 1000,
        read_fn=lambda fd, size: big,
        close_fn=closed.append,
    )
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_TOO_LARGE)
    assert closed == [42]


def test_clouds_exactly_the_limit_is_parsed(tmp_path):
    home = tmp_path / "agent"
    pad = doctor.CLOUDS_MAX_BYTES - len(CLOUDS_YAML.encode()) - 2
    _write_clouds(home, CLOUDS_YAML + "#" + "x" * pad + "\n")
    assert (home / doctor.CLOUDS_REL).stat().st_size == doctor.CLOUDS_MAX_BYTES
    assert _clouds(home).state == PASS


@pytest.mark.parametrize("code", [errno.EACCES, errno.EPERM, errno.EIO, errno.EMFILE])
def test_clouds_other_open_errors_are_a_fixed_fail(code):
    def denied(path, flags):
        raise OSError(code, f"denied {PLANTED_SECRET}")

    result = _clouds("/fake-home", open_fn=denied, close_fn=_fail_hard)
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_UNKNOWN)


@pytest.mark.parametrize("code", [errno.ENOENT, errno.ENOTDIR])
def test_clouds_missing_errnos(code):
    def missing(path, flags):
        raise OSError(code, "x")

    assert _clouds("/fake-home", open_fn=missing).hint == doctor.CLOUDS_MISSING


def test_clouds_eloop_is_a_symlink():
    def loop(path, flags):
        raise OSError(errno.ELOOP, "x")

    assert _clouds("/fake-home", open_fn=loop).hint == doctor.CLOUDS_SYMLINK


@pytest.mark.parametrize("where", ["fstat", "read"])
def test_clouds_fstat_or_read_error_is_a_fixed_fail_and_closes(where):
    regular = os.stat_result((stat.S_IFREG | 0o600, 0, 0, 1, 1000, 0, 10, 0, 0, 0))

    def boom(*args):
        raise OSError(errno.EIO, f"I/O error {PLANTED_SECRET}")

    closed = []
    result = _clouds(
        "/fake-home",
        open_fn=lambda path, flags: 7,
        fstat_fn=boom if where == "fstat" else (lambda fd: regular),
        read_fn=boom if where == "read" else _fail_hard,
        geteuid=lambda: 1000,
        close_fn=closed.append,
    )
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_UNKNOWN)
    assert closed == [7]


def test_clouds_unexpected_error_is_the_fixed_fail_and_closes(tmp_path):
    closed = []

    def boom(fd):
        raise RuntimeError(f"traceback {PLANTED_SECRET}")

    io = _io(tmp_path / "deploy", fstat_fn=boom, open_fn=lambda p, f: 9, close_fn=closed.append)
    results = doctor.run_checks(io)
    assert _by_name(results)["clouds"] == CheckResult("clouds", FAIL, doctor.UNEXPECTED_HINT)
    assert closed[:1] == [9]
    _assert_nothing_shown(results)


@pytest.mark.parametrize(
    "text",
    [
        f"clouds: [unclosed {PLANTED_SECRET}\n",
        f"clouds:\n  a: 1\n b: {PLANTED_SECRET}\n",
        f"- {PLANTED_SECRET}\n",
        f"{PLANTED_SECRET}\n",
        "",
        f"other:\n  {CLOUD}:\n    password: {PLANTED_SECRET}\n",
        f"clouds:\n  - {CLOUD}\n",
        f"clouds: {PLANTED_SECRET}\n",
        "clouds: !!python/object/apply:os.system ['true']\n",
        "[" * 5000 + "]" * 5000 + "\n",
    ],
)
def test_clouds_bad_yaml_is_a_fixed_fail(tmp_path, text):
    home = tmp_path / "agent"
    _write_clouds(home, text)
    result = _clouds(home)
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_BAD_YAML)
    _assert_nothing_shown([result])


def test_clouds_binary_content_is_a_fixed_fail(tmp_path):
    home = tmp_path / "agent"
    path = _write_clouds(home)
    path.write_bytes(b"clouds:\n  \xff\xfe" + PLANTED_SECRET.encode() + b"\n")
    assert _clouds(home) == CheckResult("clouds", FAIL, doctor.CLOUDS_BAD_YAML)


@pytest.mark.parametrize(
    "text",
    [
        f"clouds:\n  other:\n    auth_type: v3applicationcredential\n    x: {PLANTED_SECRET}\n",
        f"clouds:\n  {CLOUD}: {PLANTED_SECRET}\n",
        f"clouds:\n  {CLOUD}:\n    - {PLANTED_SECRET}\n",
        f"clouds:\n  {CLOUD}:\n",
        "clouds: {}\n",
    ],
)
def test_clouds_entry_missing_or_not_a_mapping_names_only_the_cloud(tmp_path, text):
    home = tmp_path / "agent"
    _write_clouds(home, text)
    result = _clouds(home)
    assert result == CheckResult("clouds", FAIL, doctor.CLOUDS_NO_ENTRY.format(cloud=CLOUD))
    assert f"'{CLOUD}'" in result.hint
    _assert_nothing_shown([result])


def test_clouds_is_read_only_and_runs_nothing(agent_home_clouds, monkeypatch):
    before = _snapshot(agent_home_clouds)
    for name in ("socket", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, _fail_hard)
    for name in ("Popen", "run"):
        monkeypatch.setattr(subprocess, name, _fail_hard)
    for name in ("chmod", "fchmod", "write", "unlink", "rename", "replace"):
        monkeypatch.setattr(os, name, _fail_hard)
    assert _clouds(agent_home_clouds).state == PASS
    assert _snapshot(agent_home_clouds) == before


def test_clouds_secrets_never_reach_any_output(deploy):
    results = doctor.run_checks(_io(deploy))
    assert _by_name(results)["clouds"].state == PASS
    _assert_nothing_shown(results)
    shown = doctor.cleaned(results, agent_cli.shown_line)
    _assert_nothing_shown(shown)


def test_clouds_hints_have_no_paths():
    for name in [k for k in vars(doctor) if k.startswith("CLOUDS_") and k != "CLOUDS_REL"]:
        value = getattr(doctor, name)
        if isinstance(value, str):
            assert "/home" not in value and "~" not in value and ".config" not in value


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
    timeouts = []
    monkeypatch.setattr(doctor, "run_process", _fake_run(calls, timeouts=timeouts))
    assert DoctorIO().run_fn(["/usr/bin/sudo", "-n", "true"], {}) == (1, b"")
    assert DoctorIO().run_fn(["/x/ostack", *QUOTA_ARGS], {}, timeout=30) == (0, b"")
    assert len(calls) == 2
    assert timeouts == [None, 30]


def test_children_never_get_the_callers_environment(deploy, monkeypatch):
    for name in ("OS_PASSWORD", "ANTHROPIC_API_KEY", "OS_CLOUD", "LD_PRELOAD"):
        monkeypatch.setenv(name, PLANTED_SECRET)
    monkeypatch.setenv("PATH", "/planted/bin:/usr/bin")
    for name in (
        "OS_AUTH_URL",
        "OS_TOKEN",
        "OS_CLIENT_CONFIG_FILE",
        "OSTACK_AGENT_SESSION",
        "CLAUDECODE",
    ):
        monkeypatch.setenv(name, PLANTED_SECRET)
    calls = []
    # The default getenv: the real environment (OSTACK_CONFIG is not set).
    monkeypatch.delenv("OSTACK_CONFIG", raising=False)
    io = dataclasses.replace(_io(deploy, run_fn=_fake_run(calls)), getenv=DoctorIO().getenv)
    results = doctor.run_checks(io)
    assert all(r.state == PASS for r in results), results
    assert [argv[1:] for argv, _env in calls] == [
        QUOTA_ARGS,
        CREDENTIAL_ARGS,
        ["--version"],
        ["-n", "true"],
        ["charmap"],
    ]
    home = str(deploy.parent / AGENT_HOME)
    tool = str(deploy.parent / VENV_BIN / "ostack")
    assert calls.pop(0) == (
        [tool, *QUOTA_ARGS],
        {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": home},
    )
    assert calls.pop(0) == (
        [tool, *CREDENTIAL_ARGS],
        {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": home},
    )
    claude_env = {
        "HOME": home,
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        **dict(launcher.AUTOUPDATE_ENV_VARS),
    }
    assert calls[0] == ([str(Path(home) / launcher.CLAUDE_INSTALL_REL), "--version"], claude_env)
    sudo_env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", **dict(launcher.AUTOUPDATE_ENV_VARS)}
    assert calls[1] == (["/usr/bin/sudo", "-n", "true"], sudo_env)
    assert calls[2] == (["/usr/bin/locale", "charmap"], {**sudo_env, "LC_ALL": "C.UTF-8"})
    for argv, env in calls:
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        assert PLANTED_SECRET not in repr(env)


# --------------------------------------------------------------------------
# cloud-auth (fake runner, never a real ostack process)
# --------------------------------------------------------------------------

PLANTED_QUOTA_OUT = (
    f"service resource limit\ncompute instances 10 password={PLANTED_SECRET}\n"
    f"https://{PLANTED_AUTH_HOST}:13000 192.0.2.10 {PLANTED_APP_SECRET}\n"
).encode()


@pytest.fixture
def venv_bin(tmp_path):
    return _make_venv_bin(tmp_path / VENV_BIN)


def _auth_state(cloud=CLOUD, clouds=PASS, config=True):
    cfg = Config(platform="rhosp", cloud=cloud) if config else None
    return doctor._State(config=cfg, clouds=clouds)


def _auth(bin_path, state=None, **kw):
    """``check_cloud_auth`` alone; no ssh, no config loading."""
    kw.setdefault("passwd_home", lambda: "/agent-home")
    kw.setdefault("venv_bin", lambda: str(bin_path))
    kw.setdefault("getenv", lambda name: None)
    kw.setdefault("run_fn", _fake_run())
    kw.setdefault("ssh_runner", _fail_hard)
    kw.setdefault("load_config", _fail_hard)
    return doctor.check_cloud_auth(DoctorIO(**kw), state or _auth_state())


def test_cloud_auth_is_right_after_clouds():
    names = [name for name, _check in doctor.CHECKS]
    assert names.index("cloud-auth") == names.index("clouds") + 1
    assert names[names.index("cloud-auth") + 1] == "credential-expiry"
    assert names[names.index("cloud-auth") + 2] == "credential-role"
    assert names[names.index("cloud-auth") + 3] == "profile"


def test_cloud_auth_pass_runs_the_fixed_argv_env_and_timeout(venv_bin):
    calls, timeouts = [], []
    result = _auth(venv_bin, run_fn=_fake_run(calls, timeouts=timeouts))
    assert result == CheckResult(
        "cloud-auth", PASS, f"authenticated and read quotas with cloud '{CLOUD}'"
    )
    assert calls == [
        (
            [str(venv_bin / "ostack"), "info", "quota"],
            {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/agent-home"},
        )
    ]
    assert timeouts == [doctor.CLOUD_AUTH_TIMEOUT] and doctor.CLOUD_AUTH_TIMEOUT == 30
    assert doctor.CLOUD_AUTH_ARGS == ("info", "quota")


def test_cloud_auth_warn_from_clouds_still_runs(venv_bin):
    calls = []
    result = _auth(venv_bin, _auth_state(clouds=WARN), run_fn=_fake_run(calls))
    assert result.state == PASS and len(calls) == 1


@pytest.mark.parametrize(
    "state",
    [
        _auth_state(config=False),
        _auth_state(cloud=None),
        _auth_state(cloud=""),
        _auth_state(clouds=FAIL),
        _auth_state(clouds=None),
        _auth_state(clouds="BOGUS"),
    ],
)
def test_cloud_auth_prerequisites_missing_is_a_warn_without_process(state):
    io = DoctorIO(
        passwd_home=_fail_hard,
        venv_bin=_fail_hard,
        getenv=_fail_hard,
        run_fn=_fail_hard,
        stat_fn=_fail_hard,
        access_fn=_fail_hard,
        ssh_runner=_fail_hard,
        load_config=_fail_hard,
    )
    result = doctor.check_cloud_auth(io, state)
    assert result == CheckResult("cloud-auth", WARN, doctor.CLOUD_AUTH_SKIPPED)


@pytest.mark.parametrize("home", ["", "relative/home", None])
def test_cloud_auth_unusable_home_is_a_warn_without_process(venv_bin, home):
    result = _auth(venv_bin, passwd_home=lambda: home, run_fn=_fail_hard)
    assert result == CheckResult("cloud-auth", WARN, doctor.CLOUD_AUTH_SKIPPED)


def _not_executable(venv_bin):
    (venv_bin / "ostack").chmod(0o600)


def _directory(venv_bin):
    (venv_bin / "ostack").unlink()
    (venv_bin / "ostack").mkdir()


def _missing(venv_bin):
    (venv_bin / "ostack").unlink()


def _dangling(venv_bin):
    (venv_bin / "ostack").unlink()
    (venv_bin / "ostack").symlink_to(venv_bin / "absent")


@pytest.mark.parametrize("mutate", [_not_executable, _directory, _missing, _dangling])
def test_cloud_auth_tool_unusable_is_a_fixed_fail_without_process(venv_bin, mutate):
    mutate(venv_bin)
    result = _auth(venv_bin, run_fn=_fail_hard)
    assert result == CheckResult("cloud-auth", FAIL, doctor.CLOUD_AUTH_NO_TOOL)
    assert str(venv_bin) not in result.hint


@pytest.mark.parametrize("bin_dir", ["", "relative/bin", None])
def test_cloud_auth_venv_bin_not_absolute_is_a_fail_without_process(bin_dir):
    result = _auth(None, run_fn=_fail_hard, stat_fn=_fail_hard, venv_bin=lambda: bin_dir)
    assert result == CheckResult("cloud-auth", FAIL, doctor.CLOUD_AUTH_NO_TOOL)


def test_cloud_auth_stat_error_is_a_fail_without_process(venv_bin):
    def stat_fn(path):
        raise PermissionError(errno.EACCES, "denied")

    result = _auth(venv_bin, stat_fn=stat_fn, run_fn=_fail_hard)
    assert result == CheckResult("cloud-auth", FAIL, doctor.CLOUD_AUTH_NO_TOOL)


def test_cloud_auth_symlink_to_an_executable_is_accepted(venv_bin, tmp_path):
    # A venv may hold a symlinked script; the target must be an executable file.
    target = _make_venv_bin(tmp_path / "real") / "ostack"
    (venv_bin / "ostack").unlink()
    (venv_bin / "ostack").symlink_to(target)
    calls = []
    assert _auth(venv_bin, run_fn=_fake_run(calls)).state == PASS
    assert calls[0][0][0] == str(venv_bin / "ostack")


def test_cloud_auth_default_venv_bin_is_the_launchers_at_call_time(monkeypatch, venv_bin):
    monkeypatch.setattr(launcher, "default_venv_bin", lambda: str(venv_bin))
    assert DoctorIO().venv_bin() == str(venv_bin)
    calls = []
    io = DoctorIO(passwd_home=lambda: "/agent-home", run_fn=_fake_run(calls), getenv=lambda n: None)
    assert doctor.check_cloud_auth(io, _auth_state()).state == PASS
    assert calls[0][0] == [str(venv_bin / "ostack"), "info", "quota"]


def test_cloud_auth_passes_only_an_absolute_ostack_config(venv_bin):
    asked = []

    def getenv(name):
        asked.append(name)
        return "/etc/ostack-agent/config.yaml"

    calls = []
    assert _auth(venv_bin, getenv=getenv, run_fn=_fake_run(calls)).state == PASS
    assert asked == ["OSTACK_CONFIG"]
    assert calls[0][1] == {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": "/agent-home",
        "OSTACK_CONFIG": "/etc/ostack-agent/config.yaml",
    }


@pytest.mark.parametrize("value", [None, "", "config.yaml", "./x/config.yaml", "~/config.yaml"])
def test_cloud_auth_drops_a_relative_or_unset_ostack_config(venv_bin, value):
    calls = []
    _auth(venv_bin, getenv=lambda name: value, run_fn=_fake_run(calls))
    assert "OSTACK_CONFIG" not in calls[0][1]


def test_cloud_auth_never_passes_the_callers_environment(venv_bin, monkeypatch):
    for name in (
        "OS_CLOUD",
        "OS_PASSWORD",
        "OS_AUTH_URL",
        "OS_TOKEN",
        "OS_CLIENT_CONFIG_FILE",
        "OSTACK_AGENT_SESSION",
        "CLAUDECODE",
        "LD_PRELOAD",
        "PYTHONPATH",
    ):
        monkeypatch.setenv(name, PLANTED_SECRET)
    monkeypatch.setenv("OSTACK_CONFIG", "/etc/ostack-agent/config.yaml")
    calls = []
    io = DoctorIO(
        passwd_home=lambda: "/agent-home",
        venv_bin=lambda: str(venv_bin),
        run_fn=_fake_run(calls),
    )  # the default getenv: the real environment
    assert doctor.check_cloud_auth(io, _auth_state()).state == PASS
    ((_argv, env),) = calls
    assert set(env) == {"PATH", "LANG", "HOME", "OSTACK_CONFIG"}
    assert PLANTED_SECRET not in repr(env)


@pytest.mark.parametrize("code", [1, 2, 127, -9, 255])
def test_cloud_auth_nonzero_exit_is_a_fixed_fail(venv_bin, code):
    result = _auth(venv_bin, run_fn=_fake_run(auth=(code, PLANTED_QUOTA_OUT)))
    assert result == CheckResult("cloud-auth", FAIL, doctor.CLOUD_AUTH_FAILED.format(cloud=CLOUD))
    assert "ostack info quota" in result.hint


@pytest.mark.parametrize(
    "exc, hint",
    [
        (TimeoutError("timed out"), doctor.CLOUD_AUTH_TIMED_OUT.format(cloud=CLOUD, seconds=30)),
        (FileNotFoundError(errno.ENOENT, "gone"), doctor.CLOUD_AUTH_NOT_STARTED),
        (PermissionError(errno.EACCES, "denied"), doctor.CLOUD_AUTH_NOT_STARTED),
        (OSError(errno.EIO, "io"), doctor.CLOUD_AUTH_NOT_STARTED),
    ],
)
def test_cloud_auth_runner_errors_are_a_fixed_fail(venv_bin, exc, hint):
    result = _auth(venv_bin, run_fn=_fake_run(auth=exc))
    assert result == CheckResult("cloud-auth", FAIL, hint)
    assert "30 seconds" in doctor.CLOUD_AUTH_TIMED_OUT.format(cloud=CLOUD, seconds=30)


@pytest.mark.parametrize("code", [0, 1])
def test_cloud_auth_output_is_never_shown(venv_bin, code):
    result = _auth(venv_bin, run_fn=_fake_run(auth=(code, PLANTED_QUOTA_OUT)))
    _assert_nothing_shown([result])
    assert "192.0.2.10" not in doctor.render_json([result])
    assert "compute instances" not in result.hint


def test_cloud_auth_argv_is_built_in_one_place_only():
    tree = ast.parse((PKG / "doctor.py").read_text(encoding="utf-8"))
    strings = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]
    assert strings.count("quota") == 1  # only CLOUD_AUTH_ARGS
    assert strings.count("credential") == 1  # only CREDENTIAL_EXPIRY_ARGS
    assert strings.count("info") == 2  # CLOUD_AUTH_ARGS and CREDENTIAL_EXPIRY_ARGS
    for constant in ("CLOUD_AUTH_ARGS", "CREDENTIAL_EXPIRY_ARGS"):
        users = [
            node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == constant
        ]
        assert len(users) == 2, constant  # the definition and its one check


def test_run_process_accepts_a_timeout(monkeypatch):
    seen = []

    def fake_run(*args, **kwargs):
        seen.append(kwargs["timeout"])
        return _Proc(0, b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    doctor.run_process(["/x/ostack", "info", "quota"], {}, timeout=doctor.CLOUD_AUTH_TIMEOUT)
    doctor.run_process(["/usr/bin/sudo", "-n", "true"], {})
    assert seen == [30, doctor.RUN_TIMEOUT]


# --------------------------------------------------------------------------
# credential-expiry (fake runner, never a real ostack process)
# --------------------------------------------------------------------------

LEAKMARK = "LEAKMARK-planted-credential-name"
LEAK_SECRET = "planted-fake-cred-secret-abcdef0123"  # noqa: S105 - fake value


def _cred_out(seconds, expires_at="2099-01-31T00:00:00Z", **extra):
    """Fake ``ostack info credential --json`` (planted id/name/expires_at)."""
    data = {
        "id": f"{LEAKMARK}-id",
        "name": f"{LEAKMARK} password={LEAK_SECRET}",
        "expires_at": expires_at,
        "expires_in": "planted",
        "expires_in_seconds": seconds,
        "role": "reader",
        "access_rules": 0,
    }
    data.update(extra)
    return json.dumps(data).encode()


def _cred(bin_path, cloud_auth=PASS, **kw):
    """``check_credential_expiry`` alone; no ssh, no config loading."""
    kw.setdefault("passwd_home", lambda: "/agent-home")
    kw.setdefault("venv_bin", lambda: str(bin_path))
    kw.setdefault("getenv", lambda name: None)
    kw.setdefault("run_fn", _fake_run())
    kw.setdefault("ssh_runner", _fail_hard)
    kw.setdefault("load_config", _fail_hard)
    state = doctor._State(config=Config(platform="rhosp", cloud=CLOUD), cloud_auth=cloud_auth)
    return doctor.check_credential_expiry(DoctorIO(**kw), state)


def _assert_no_cred_leak(results):
    for text in (*doctor.render_text(results), doctor.render_json(results)):
        assert LEAKMARK not in text
        assert LEAK_SECRET not in text
        assert "2099" not in text and "planted" not in text


def test_credential_expiry_is_right_after_cloud_auth():
    names = [name for name, _check in doctor.CHECKS]
    assert names.index("credential-expiry") == names.index("cloud-auth") + 1
    assert [n for n in names if n != "credential-expiry"] == [
        n for n in NAMES if n != "credential-expiry"
    ]


def test_credential_expiry_runs_the_fixed_argv_env_and_timeout(venv_bin):
    calls, timeouts = [], []
    result = _cred(venv_bin, run_fn=_fake_run(calls, timeouts=timeouts))
    assert result == CheckResult("credential-expiry", PASS, "reader credential expires in 30d 0h")
    assert calls == [
        (
            [str(venv_bin / "ostack"), "info", "credential", "--json"],
            {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/agent-home"},
        )
    ]
    assert timeouts == [doctor.CLOUD_AUTH_TIMEOUT]
    assert doctor.CREDENTIAL_EXPIRY_ARGS == ("info", "credential", "--json")
    assert doctor.CREDENTIAL_WARN_SECONDS == 86400


@pytest.mark.parametrize("value", ["/etc/ostack-agent/config.yaml", None, "", "config.yaml"])
def test_credential_expiry_env_is_the_cloud_auth_env(venv_bin, value):
    auth_calls, cred_calls = [], []
    _auth(venv_bin, getenv=lambda name: value, run_fn=_fake_run(auth_calls))
    _cred(venv_bin, getenv=lambda name: value, run_fn=_fake_run(cred_calls))
    assert cred_calls[0][1] == auth_calls[0][1]
    assert ("OSTACK_CONFIG" in cred_calls[0][1]) == (value == "/etc/ostack-agent/config.yaml")


@pytest.mark.parametrize("cloud_auth", [WARN, FAIL, None, "BOGUS"])
def test_credential_expiry_without_cloud_auth_pass_runs_nothing(cloud_auth):
    io = DoctorIO(
        passwd_home=_fail_hard,
        venv_bin=_fail_hard,
        getenv=_fail_hard,
        run_fn=_fail_hard,
        stat_fn=_fail_hard,
        access_fn=_fail_hard,
        ssh_runner=_fail_hard,
        load_config=_fail_hard,
    )
    state = doctor._State(cloud_auth=cloud_auth)
    result = doctor.check_credential_expiry(io, state)
    assert result == CheckResult("credential-expiry", WARN, doctor.CREDENTIAL_SKIPPED)
    assert result.hint == "not checked: cloud authentication did not pass"


@pytest.mark.parametrize("auth", [(1, b""), TimeoutError("slow"), OSError(errno.EIO, "io")])
def test_credential_expiry_after_failed_cloud_auth_in_run_checks(deploy, auth):
    calls = []
    results = _by_name(doctor.run_checks(_io(deploy, run_fn=_fake_run(calls, auth=auth))))
    assert results["cloud-auth"].state == FAIL
    assert results["credential-expiry"] == CheckResult(
        "credential-expiry", WARN, doctor.CREDENTIAL_SKIPPED
    )
    assert all(argv[1:] != CREDENTIAL_ARGS for argv, _env in calls)


def test_check_cloud_auth_records_its_state(venv_bin):
    state = _auth_state()
    doctor.check_cloud_auth(
        DoctorIO(
            passwd_home=lambda: "/agent-home",
            venv_bin=lambda: str(venv_bin),
            getenv=lambda name: None,
            run_fn=_fake_run(auth=(1, b"")),
        ),
        state,
    )
    assert state.cloud_auth == FAIL


@pytest.mark.parametrize("home", ["", "relative/home", None])
def test_credential_expiry_unusable_home_runs_nothing(venv_bin, home):
    result = _cred(venv_bin, passwd_home=lambda: home, run_fn=_fail_hard)
    assert result == CheckResult("credential-expiry", WARN, doctor.CREDENTIAL_SKIPPED)


def test_credential_expiry_missing_tool_runs_nothing(venv_bin):
    (venv_bin / "ostack").unlink()
    result = _cred(venv_bin, run_fn=_fail_hard)
    assert result == CheckResult("credential-expiry", WARN, doctor.CREDENTIAL_SKIPPED)


@pytest.mark.parametrize(
    "seconds, state, hint",
    [
        (86400, PASS, "reader credential expires in 1d 0h"),
        (90 * 86400 + 5 * 3600 + 59, PASS, "reader credential expires in 90d 5h"),
        (
            86399,
            WARN,
            "reader credential expires in 23h 59m; an operator rotates it soon (README step 2)",
        ),
        (
            3 * 60 + 5,
            WARN,
            "reader credential expires in 3m; an operator rotates it soon (README step 2)",
        ),
        (1, WARN, "reader credential expires in 1s; an operator rotates it soon (README step 2)"),
        (0, FAIL, doctor.CREDENTIAL_EXPIRED),
        (-5, FAIL, doctor.CREDENTIAL_EXPIRED),
        (-(10**12), FAIL, doctor.CREDENTIAL_EXPIRED),
    ],
)
def test_credential_expiry_thresholds(venv_bin, seconds, state, hint):
    result = _cred(venv_bin, run_fn=_fake_run(cred=(0, _cred_out(seconds))))
    assert result == CheckResult("credential-expiry", state, hint)
    _assert_no_cred_leak([result])


def test_credential_expiry_expired_hint_text():
    assert doctor.CREDENTIAL_EXPIRED == (
        "reader credential has expired; an operator rotates it (README step 2)"
    )


@pytest.mark.parametrize(
    "marker, hint", [("never", doctor.CREDENTIAL_NEVER), ("unknown", doctor.CREDENTIAL_UNKNOWN)]
)
def test_credential_expiry_never_and_unknown_are_a_warn(venv_bin, marker, hint):
    result = _cred(venv_bin, run_fn=_fake_run(cred=(0, _cred_out(None, expires_at=marker))))
    assert result == CheckResult("credential-expiry", WARN, hint)
    assert "never expires" in doctor.CREDENTIAL_NEVER


@pytest.mark.parametrize("code", [1, 2, 127, -9, 255])
def test_credential_expiry_nonzero_exit_is_a_warn(venv_bin, code):
    result = _cred(venv_bin, run_fn=_fake_run(cred=(code, _cred_out(30 * 86400))))
    assert result == CheckResult("credential-expiry", WARN, doctor.CREDENTIAL_UNREADABLE)
    assert "ostack info credential" in result.hint
    _assert_no_cred_leak([result])


@pytest.mark.parametrize(
    "exc, hint",
    [
        (TimeoutError("slow"), doctor.CREDENTIAL_TIMED_OUT.format(seconds=30)),
        (FileNotFoundError(errno.ENOENT, "gone"), doctor.CLOUD_AUTH_NOT_STARTED),
        (PermissionError(errno.EACCES, "denied"), doctor.CLOUD_AUTH_NOT_STARTED),
        (OSError(errno.EIO, "io"), doctor.CLOUD_AUTH_NOT_STARTED),
    ],
)
def test_credential_expiry_runner_errors_are_a_warn(venv_bin, exc, hint):
    result = _cred(venv_bin, run_fn=_fake_run(cred=exc))
    assert result == CheckResult("credential-expiry", WARN, hint)


BAD_CRED_OUTPUTS = [
    b"",
    b"not json",
    b"id   name\n" + LEAKMARK.encode(),
    b"[]",
    json.dumps([{"expires_in_seconds": 86400 * 30}]).encode(),
    b"null",
    b"42",
    b'"text"',
    json.dumps({"id": LEAKMARK}).encode(),
    _cred_out(True),
    _cred_out(False),
    _cred_out("86400"),
    _cred_out(86400.0),
    _cred_out(1e30),
    _cred_out([86400]),
    _cred_out({"s": 1}),
    _cred_out(None, expires_at="2099-01-31T00:00:00Z"),
    _cred_out(None, expires_at="Never"),
    _cred_out(None, expires_at=None),
    _cred_out(None, expires_at=["never"]),
    json.dumps({"expires_at": "never"}).encode(),
    b"\xff\xfe" + _cred_out(86400 * 30),
    _cred_out(86400 * 30).replace(b"planted", b"\xc3\x28"),
    b"NaN",
    b"[" * 5000,
    (b'{"name": "' + b"x" * 5000 + b'", "expires_in_seconds": 2592000}')[: doctor.MAX_STDOUT_BYTES],
    _cred_out(86400 * 30)[:-1],
]


@pytest.mark.parametrize("out", BAD_CRED_OUTPUTS)
def test_credential_expiry_bad_output_is_a_fixed_warn(venv_bin, out):
    result = _cred(venv_bin, run_fn=_fake_run(cred=(0, out)))
    assert result == CheckResult("credential-expiry", WARN, doctor.CREDENTIAL_UNREADABLE)
    _assert_no_cred_leak([result])


def test_credential_expiry_ignores_other_fields(venv_bin):
    out = _cred_out(2 * 86400 + 3600, secret=LEAK_SECRET, roles=[LEAKMARK])
    result = _cred(venv_bin, run_fn=_fake_run(cred=(0, out)))
    assert result == CheckResult("credential-expiry", PASS, "reader credential expires in 2d 1h")
    _assert_no_cred_leak([result])


@pytest.mark.parametrize(
    "seconds, text",
    [
        (1, "1s"),
        (59, "59s"),
        (60, "1m"),
        (3599, "59m"),
        (3600, "1h 0m"),
        (3 * 3600 + 10 * 60 + 7, "3h 10m"),
        (86400, "1d 0h"),
        (3 * 86400 + 4 * 3600 + 59 * 60, "3d 4h"),
    ],
)
def test_format_remaining_matches_the_read_tool(seconds, text):
    from ostack_agent.api import credentials

    assert doctor._format_remaining(seconds) == text
    assert credentials.format_remaining(seconds) == text


def test_cli_credential_expiry_fail_exits_one(env, monkeypatch):
    monkeypatch.setattr(doctor, "run_process", _fake_run(cred=(0, _cred_out(-5))))
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[3] == f"FAIL  credential-expiry  {doctor.CREDENTIAL_EXPIRED}"
    data = json.loads(_doctor(env, ["--json"]).stdout)
    (entry,) = [c for c in data["checks"] if c["name"] == "credential-expiry"]
    assert entry == {
        "name": "credential-expiry",
        "state": "FAIL",
        "hint": doctor.CREDENTIAL_EXPIRED,
    }
    for text in (result.stdout, _doctor(env, ["--json"]).stdout):
        assert LEAKMARK not in text and LEAK_SECRET not in text


@pytest.mark.parametrize(
    "cred",
    [(0, _cred_out(3600)), (0, _cred_out(None, expires_at="never")), (1, b""), TimeoutError("x")],
)
def test_cli_credential_expiry_warn_exits_zero(env, monkeypatch, cred):
    monkeypatch.setattr(doctor, "run_process", _fake_run(cred=cred))
    result = _doctor(env, ["--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    (entry,) = [c for c in data["checks"] if c["name"] == "credential-expiry"]
    assert entry["state"] == "WARN"
    # A child that did not answer leaves the role unknown too (one child only).
    role_warn = isinstance(cred, BaseException) or cred[0] != 0
    expected = (
        {"pass": 10, "warn": 2, "fail": 0} if role_warn else {"pass": 11, "warn": 1, "fail": 0}
    )
    assert data["summary"] == expected
    assert LEAKMARK not in result.stdout and LEAK_SECRET not in result.stdout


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
# locale (fake runner; one optional real run of /usr/bin/locale)
# --------------------------------------------------------------------------

LOCALE_LEAKMARK = "LEAKMARK-planted-locale-output"


def _locale(run_fn):
    """``check_locale`` alone: no config, no state, only ``run_fn``."""
    io = DoctorIO(
        run_fn=run_fn,
        load_config=_fail_hard,
        ssh_runner=_fail_hard,
        passwd_home=_fail_hard,
        venv_bin=_fail_hard,
        getenv=_fail_hard,
    )
    return doctor.check_locale(io, doctor._State())


def test_locale_is_the_last_check_and_order_unchanged():
    names = [name for name, _check in doctor.CHECKS]
    assert names[-1] == "locale"
    assert names[:-1] == NAMES[:-1]
    assert doctor.run_checks(_io(None))[-1].name == "locale"


def test_locale_runs_the_fixed_argv_env_and_timeout():
    calls, timeouts = [], []
    result = _locale(_fake_run(calls, timeouts=timeouts))
    assert result == CheckResult("locale", PASS, doctor.LOCALE_OK)
    assert doctor.LOCALE_ARGV == ("/usr/bin/locale", "charmap")
    assert doctor.CHECK_LOCALE == "C.UTF-8"
    ((argv, env),) = calls
    assert isinstance(argv, list) and tuple(argv) == doctor.LOCALE_ARGV
    assert env == {**doctor._child_env(), "LC_ALL": "C.UTF-8"}
    assert set(env) == set(doctor._child_env()) | {"LC_ALL"}
    assert timeouts == [None]  # RUN_TIMEOUT


def test_locale_child_env_ignores_the_callers_environment(monkeypatch):
    monkeypatch.setenv("LC_ALL", "POSIX")
    monkeypatch.setenv("LANG", "planted")
    monkeypatch.setenv("OS_PASSWORD", PLANTED_SECRET)
    calls = []
    _locale(_fake_run(calls))
    ((_argv, env),) = calls
    assert env["LC_ALL"] == "C.UTF-8"
    assert env["LANG"] == doctor.CHILD_LANG
    assert PLANTED_SECRET not in repr(env)


def test_locale_does_not_change_this_process_locale(monkeypatch):
    import locale as locale_mod

    def no_setlocale(*args, **kwargs):
        pytest.fail("locale.setlocale called", pytrace=False)

    monkeypatch.setattr(locale_mod, "setlocale", no_setlocale)
    assert _locale(_fake_run()).state == PASS


@pytest.mark.parametrize("out", [b"UTF-8", b"UTF-8\n"])
def test_locale_pass(out):
    assert _locale(_fake_run(locale=(0, out))) == CheckResult("locale", PASS, doctor.LOCALE_OK)


@pytest.mark.parametrize(
    "answer",
    [
        (0, b"ANSI_X3.4-1968\n"),
        (0, b""),
        (0, b"\n"),
        (0, b"UTF-8\n\n"),
        (0, b"UTF-8\nUTF-8\n"),
        (0, b"utf-8\n"),
        (0, b" UTF-8\n"),
        (0, "UTF-8\u00e9\n".encode()),
        (0, b"\xff\xfe"),
        (0, (LOCALE_LEAKMARK + "\n").encode()),
        (1, b"UTF-8\n"),
        (1, b""),
        (-9, b"UTF-8"),
    ],
)
def test_locale_missing_is_a_warn(answer):
    result = _locale(_fake_run(locale=answer))
    assert result == CheckResult("locale", WARN, doctor.LOCALE_MISSING)


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError(errno.ENOENT, "No such file", "/usr/bin/locale"),
        TimeoutError("t"),
        PermissionError(errno.EACCES, "denied"),
        OSError(errno.EIO, "io"),
    ],
)
def test_locale_cannot_run_is_a_warn(exc):
    result = _locale(_fake_run(locale=exc))
    assert result == CheckResult("locale", WARN, doctor.LOCALE_UNKNOWN)


def test_locale_hints_are_fixed():
    assert doctor.LOCALE_OK == (
        "C.UTF-8 locale is available (needed by Ansible in the install scripts)"
    )
    assert doctor.LOCALE_MISSING == (
        "the C.UTF-8 locale is not available; the install scripts need it for Ansible: "
        "install glibc-minimal-langpack or glibc-langpack-en"
    )
    assert doctor.LOCALE_UNKNOWN == "cannot tell whether the C.UTF-8 locale is available"
    install = (ROOT / "runtime" / "install.sh").read_text(encoding="utf-8")
    assert "install glibc-minimal-langpack or glibc-langpack-en" in install


@pytest.mark.parametrize("code", [0, 1])
def test_locale_output_is_never_shown(code):
    out = f"{LOCALE_LEAKMARK} password={PLANTED_SECRET}\n".encode()
    results = doctor.run_checks(_io(None, run_fn=_fake_run(locale=(code, out))))
    assert results[-1] == CheckResult("locale", WARN, doctor.LOCALE_MISSING)
    for text in (*doctor.render_text(results), doctor.render_json(results)):
        assert LOCALE_LEAKMARK not in text
        assert PLANTED_SECRET not in text


def test_cli_locale_missing_is_a_warn_and_hidden(env, monkeypatch):
    out = f"{LOCALE_LEAKMARK}\n".encode()
    monkeypatch.setattr(doctor, "run_process", _fake_run(locale=(0, out)))
    for args in ((), ("--json",)):
        result = _doctor(env, args)
        assert result.exit_code == 0, result.output
        assert LOCALE_LEAKMARK not in result.stdout
    data = json.loads(result.stdout)
    assert data["checks"][-1] == {"name": "locale", "state": "WARN", "hint": doctor.LOCALE_MISSING}


@pytest.mark.skipif(not os.path.exists("/usr/bin/locale"), reason="no /usr/bin/locale")
def test_locale_real_process_pass_or_warn():
    result = doctor.check_locale(DoctorIO(), doctor._State())
    assert result.name == "locale"
    assert result.state in (PASS, WARN)
    assert result.hint in (
        doctor.LOCALE_OK,
        doctor.LOCALE_MISSING,
        doctor.LOCALE_UNKNOWN,
    )


# --------------------------------------------------------------------------
# provider-cli
# --------------------------------------------------------------------------


def _provider(io, config=None):
    state = doctor._State(config=config)
    return doctor.check_provider_cli(io, state)


def _home_io(home, **kw):
    kw.setdefault("passwd_home", lambda: str(home))
    kw.setdefault("run_fn", _fake_run())
    kw.setdefault("token_state", lambda: doctor.TOKEN_ABSENT)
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


# --- R4-4: the token of ``ostack-agent login`` counts as a login ---------

TOKEN_LEAKMARK = "LEAKMARK-provider-token-0123456789abcdef"  # noqa: S105 - fake value


def _recording_token_state(answer, calls):
    def token_state():
        calls.append(1)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return token_state


def test_provider_cli_stored_token_is_a_pass_without_the_login_file(tmp_path):
    home = _make_agent_home(tmp_path / "agent", login=False)
    calls, seen = [], []

    def lstat_fn(path):
        seen.append(path)
        return os.lstat(path)

    io = _home_io(
        home, token_state=_recording_token_state(doctor.TOKEN_PRESENT, calls), lstat_fn=lstat_fn
    )
    result = _provider(io)
    assert result == CheckResult(
        "provider-cli", PASS, doctor.PROVIDER_CLI_STORED_LOGIN.format(version="2.1.7")
    )
    assert "ostack-agent login" in result.hint and "2.1.7" in result.hint
    assert calls == [1]
    assert str(home / doctor.CLAUDE_CREDENTIALS_REL) not in seen


@pytest.mark.parametrize("login", [True, False])
def test_provider_cli_unusable_token_is_a_fail_whatever_the_login_file(tmp_path, login):
    home = _make_agent_home(tmp_path / "agent", login=login)
    calls = []
    io = _home_io(home, token_state=_recording_token_state(doctor.TOKEN_UNUSABLE, calls))
    result = _provider(io)
    assert result == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_STORED_UNUSABLE)
    assert "ostack-agent logout" in result.hint and "ostack-agent login" in result.hint
    assert calls == [1]


@pytest.mark.parametrize(
    "answer",
    [
        "PRESENT",
        "present ",
        "",
        None,
        1,
        b"present",
        TOKEN_LEAKMARK,
        RuntimeError(TOKEN_LEAKMARK),
        provider_token.TokenError(TOKEN_LEAKMARK),
        OSError(errno.EIO, TOKEN_LEAKMARK),
    ],
)
def test_provider_cli_odd_token_state_fails_closed(agent_home, answer):
    calls = []
    io = _home_io(agent_home, token_state=_recording_token_state(answer, calls))
    result = _provider(io)
    assert result == CheckResult("provider-cli", FAIL, doctor.PROVIDER_CLI_STORED_UNUSABLE)
    assert TOKEN_LEAKMARK not in result.hint
    assert calls == [1]


def test_provider_cli_absent_token_with_login_file_is_a_pass(agent_home):
    calls = []
    io = _home_io(agent_home, token_state=_recording_token_state(doctor.TOKEN_ABSENT, calls))
    result = _provider(io)
    assert result == CheckResult(
        "provider-cli", PASS, doctor.PROVIDER_CLI_OK.format(version="2.1.7")
    )
    assert calls == [1]


def test_provider_cli_absent_token_without_login_file_suggests_login(tmp_path):
    home = _make_agent_home(tmp_path / "agent", login=False)
    result = _provider(_home_io(home))
    assert result == CheckResult(
        "provider-cli", WARN, doctor.PROVIDER_CLI_NO_LOGIN.format(version="2.1.7")
    )
    assert "ostack-agent login" in result.hint


def test_provider_cli_openai_compat_never_asks_the_token():
    cfg = Config(agent=AgentConfig(provider="openai-compat", model="m"))
    calls = []
    io = DoctorIO(
        run_fn=_fail_hard,
        passwd_home=_fail_hard,
        lstat_fn=_fail_hard,
        token_state=_recording_token_state(doctor.TOKEN_PRESENT, calls),
    )
    assert _provider(io, cfg) == CheckResult("provider-cli", PASS, doctor.PROVIDER_OPENAI)
    assert calls == []


def test_provider_cli_missing_or_broken_cli_never_asks_the_token(tmp_path, agent_home):
    calls = []
    token_state = _recording_token_state(doctor.TOKEN_PRESENT, calls)
    missing = _home_io(tmp_path / "empty", run_fn=_fail_hard, token_state=token_state)
    assert _provider(missing).hint == doctor.PROVIDER_CLI_MISSING
    broken = _home_io(agent_home, run_fn=lambda argv, env: (1, b""), token_state=token_state)
    assert _provider(broken).hint == doctor.PROVIDER_CLI_BROKEN
    (agent_home / launcher.CLAUDE_INSTALL_REL).chmod(0o600)
    bad = _home_io(agent_home, run_fn=_fail_hard, token_state=token_state)
    assert _provider(bad).hint == doctor.PROVIDER_CLI_BAD
    assert calls == []


def test_token_state_asked_at_most_once_per_run(env):
    calls = []
    io = _io(env / "home" / "ostack-agent")
    io = dataclasses.replace(io, token_state=_recording_token_state(doctor.TOKEN_PRESENT, calls))
    results = doctor.run_checks(io)
    assert calls == [1]
    assert [r for r in results if r.name == "provider-cli"][0].state == PASS


def test_stored_token_state_maps_load_token(monkeypatch):
    monkeypatch.setattr(provider_token, "load_token", lambda: TOKEN_LEAKMARK)
    assert doctor.stored_token_state() == doctor.TOKEN_PRESENT
    monkeypatch.setattr(provider_token, "load_token", lambda: None)
    assert doctor.stored_token_state() == doctor.TOKEN_ABSENT

    def raising():
        raise provider_token.TokenError(provider_token.ERR_READ)

    monkeypatch.setattr(provider_token, "load_token", raising)
    assert doctor.stored_token_state() == doctor.TOKEN_UNUSABLE


def test_stored_token_state_reads_the_real_file_of_a_tmp_home(tmp_path, monkeypatch):
    home = tmp_path / "agent"
    home.mkdir()
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(home))
    assert doctor.stored_token_state() == doctor.TOKEN_ABSENT
    provider_token.save_token(TOKEN_LEAKMARK, home=str(home))
    assert DoctorIO().token_state() == doctor.TOKEN_PRESENT
    os.chmod(provider_token.token_path(str(home)), 0o644)
    assert doctor.stored_token_state() == doctor.TOKEN_UNUSABLE


def test_default_token_state_never_uses_the_real_home():
    # tests/conftest.py makes provider_token.passwd_home fail the test.
    with pytest.raises(pytest.fail.Exception):
        DoctorIO().token_state()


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
    assert result.stdout.splitlines()[7] == (
        "WARN  provider-cli  " + doctor.PROVIDER_CLI_NO_LOGIN.format(version="2.1.7")
    )


def _status():
    return runner.invoke(agent_cli.app, ["status"])


def _provider_line(result):
    return result.stdout.splitlines()[7]


def test_cli_stored_token_is_a_pass_and_never_shown(env):
    (env / "home" / doctor.CLAUDE_CREDENTIALS_REL).unlink()
    provider_token.save_token(TOKEN_LEAKMARK, home=str(env / "home"))
    for args in ((), ("--json",)):
        result = _doctor(env, args)
        assert result.exit_code == 0, result.output
        assert TOKEN_LEAKMARK not in result.stdout + result.stderr
        assert "LEAKMARK" not in result.stdout + result.stderr
    data = json.loads(result.stdout)
    assert data["checks"][7] == {
        "name": "provider-cli",
        "state": "PASS",
        "hint": doctor.PROVIDER_CLI_STORED_LOGIN.format(version="2.1.7"),
    }


def test_cli_status_and_doctor_agree_on_the_token(env):
    home = env / "home"
    (home / doctor.CLAUDE_CREDENTIALS_REL).unlink()
    # No token: status "not logged in", doctor WARN.
    status = _status()
    assert agent_cli.STATUS_NOT_LOGGED_IN in status.stdout.splitlines()
    assert _provider_line(_doctor(env)) == (
        "WARN  provider-cli  " + doctor.PROVIDER_CLI_NO_LOGIN.format(version="2.1.7")
    )
    # A stored token: status "logged in" <=> doctor PASS.
    provider_token.save_token(TOKEN_LEAKMARK, home=str(home))
    status = _status()
    assert status.exit_code == 0
    assert agent_cli.STATUS_LOGGED_IN in status.stdout.splitlines()
    assert TOKEN_LEAKMARK not in status.stdout
    assert _provider_line(_doctor(env)) == (
        "PASS  provider-cli  " + doctor.PROVIDER_CLI_STORED_LOGIN.format(version="2.1.7")
    )
    # A broken token file: status "unusable" <=> doctor FAIL.
    os.chmod(provider_token.token_path(str(home)), 0o644)
    status = _status()
    assert status.exit_code == 1
    assert agent_cli.STATUS_TOKEN_UNUSABLE in status.stdout.splitlines()
    result = _doctor(env)
    assert result.exit_code == 1
    assert _provider_line(result) == f"FAIL  provider-cli  {doctor.PROVIDER_CLI_STORED_UNUSABLE}"
    assert TOKEN_LEAKMARK not in result.stdout + status.stdout


def test_cli_passwordless_sudo_fails(env, monkeypatch):
    monkeypatch.setattr(doctor, "run_process", _fake_run(sudo=0))
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[9] == f"FAIL  isolation-sudo  {doctor.SUDO_PASSWORDLESS}"


def test_cli_openai_compat_runs_no_claude(env, monkeypatch):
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
    tool = str(env / VENV_BIN / "ostack")
    assert [argv for argv, _env in calls] == [
        [tool, *QUOTA_ARGS],
        [tool, *CREDENTIAL_ARGS],
        ["/usr/bin/sudo", "-n", "true"],
        ["/usr/bin/locale", "charmap"],
    ]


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
        f"platform: rhosp\ncloud: {CLOUD}\ndeploy_root: {deploy}\n{CONFIG_NODES}",
        encoding="utf-8",
    )
    _make_agent_home(home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "config.yaml"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(doctor, "OVERCLOUDRC_PATH", str(tmp_path / "absent" / "overcloudrc"))
    _fake_extras(monkeypatch, found=True)
    monkeypatch.setattr(launcher, "passwd_home", lambda uid: str(home))
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(home))
    venv_bin = _make_venv_bin(tmp_path / VENV_BIN)
    monkeypatch.setattr(launcher, "default_venv_bin", lambda: str(venv_bin))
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
        for planted in PLANTED_FIELDS:
            assert planted not in text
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
        f"PASS  clouds  clouds.yaml is private to this user and has the entry '{CLOUD}'",
        f"PASS  cloud-auth  authenticated and read quotas with cloud '{CLOUD}'",
        "PASS  credential-expiry  reader credential expires in 30d 0h",
        "PASS  credential-role  credential role: reader",
        f"PASS  profile  {doctor.PROFILE_OK}",
        "PASS  nodes  all 2 node(s) answer the node wrapper (protocol 2)",
        "PASS  provider-cli  provider CLI: installed (version 2.1.7)",
        f"PASS  isolation-overcloudrc  {doctor.OVERCLOUDRC_OK}",
        f"PASS  isolation-sudo  {doctor.SUDO_OK}",
        f"PASS  extras  {doctor.EXTRAS_OK}",
        f"PASS  locale  {doctor.LOCALE_OK}",
        "doctor: 12 pass, 0 warn, 0 fail",
    ]


def test_cli_warn_only_exits_zero(env, monkeypatch):
    _fake_extras(monkeypatch, found=False)
    result = _doctor(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[10].startswith("WARN  extras  ")
    assert result.stdout.splitlines()[-1] == "doctor: 11 pass, 1 warn, 0 fail"


def test_cli_json(env):
    result = _doctor(env, ["--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert [c["name"] for c in data["checks"]] == NAMES
    assert all(set(c) == {"name", "state", "hint"} for c in data["checks"])
    assert data["summary"] == {"pass": 12, "warn": 0, "fail": 0}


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
    assert result.stdout.splitlines()[-1] == "doctor: 11 pass, 0 warn, 1 fail"
    assert "OS_PASSWORD" not in result.stdout and "192.0.2.10" not in result.stdout


def test_cli_invalid_config_fails_without_its_text(env):
    (env / "config.yaml").write_text(
        f"platform: rhosp\nbogus_key: {PLANTED_SECRET}\n", encoding="utf-8"
    )
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[0] == f"FAIL  config  {doctor.CONFIG_BAD}"
    assert result.stdout.splitlines()[1] == f"FAIL  clouds  {doctor.CLOUDS_NO_CONFIG}"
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
    assert result.stdout.splitlines()[6] == (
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
    assert result.stdout.splitlines()[6] == f"WARN  nodes  {doctor.NODES_NONE}"


def test_cli_clouds_missing_fails(env):
    (env / "home" / doctor.CLOUDS_REL).unlink()
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[1] == f"FAIL  clouds  {doctor.CLOUDS_MISSING}"


def test_cli_clouds_readable_by_others_fails_without_content(env):
    (env / "home" / doctor.CLOUDS_REL).chmod(0o644)
    result = _doctor(env, ["--json"])
    assert result.exit_code == 1
    (entry,) = [c for c in json.loads(result.stdout)["checks"] if c["name"] == "clouds"]
    assert entry == {"name": "clouds", "state": "FAIL", "hint": doctor.CLOUDS_MODE}


def test_cli_clouds_password_entry_is_a_warn(env):
    _write_clouds(
        env / "home",
        f"clouds:\n  {CLOUD}:\n    auth_type: password\n"
        f"    auth:\n      password: {PLANTED_SECRET}\n"
        f"      auth_url: https://{PLANTED_AUTH_HOST}:5000\n",
    )
    result = _doctor(env)
    assert result.exit_code == 0
    assert result.stdout.splitlines()[1] == (
        "WARN  clouds  " + doctor.CLOUDS_NOT_APPCRED.format(cloud=CLOUD)
    )


def test_cli_config_without_cloud_fails(env):
    cfg = (env / "config.yaml").read_text(encoding="utf-8")
    (env / "config.yaml").write_text(cfg.replace(f"cloud: {CLOUD}\n", ""), encoding="utf-8")
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[1] == f"FAIL  clouds  {doctor.CLOUDS_NO_CLOUD}"


def test_cli_cloud_auth_child_gets_the_same_config_and_no_caller_env(env, monkeypatch):
    for name in ("OS_CLOUD", "OS_PASSWORD", "OS_AUTH_URL", "OS_TOKEN", "OS_CLIENT_CONFIG_FILE"):
        monkeypatch.setenv(name, PLANTED_SECRET)
    calls, timeouts = [], []
    monkeypatch.setattr(doctor, "run_process", _fake_run(calls, timeouts=timeouts))
    result = _doctor(env)
    assert result.exit_code == 0, result.output
    assert calls[0] == (
        [str(env / VENV_BIN / "ostack"), "info", "quota"],
        {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(env / "home"),
            "OSTACK_CONFIG": str(env / "config.yaml"),
        },
    )
    assert timeouts[0] == 30


def test_cli_cloud_auth_failure_exits_one_without_output(env, monkeypatch):
    monkeypatch.setattr(doctor, "run_process", _fake_run(auth=(1, PLANTED_QUOTA_OUT)))
    for args in ((), ("--json",)):
        result = _doctor(env, args)
        assert result.exit_code == 1
        assert "192.0.2.10" not in result.stdout and "compute instances" not in result.stdout
    assert _doctor(env).stdout.splitlines()[2] == (
        "FAIL  cloud-auth  " + doctor.CLOUD_AUTH_FAILED.format(cloud=CLOUD)
    )
    data = json.loads(_doctor(env, ["--json"]).stdout)
    (entry,) = [c for c in data["checks"] if c["name"] == "cloud-auth"]
    assert entry == {
        "name": "cloud-auth",
        "state": "FAIL",
        "hint": doctor.CLOUD_AUTH_FAILED.format(cloud=CLOUD),
    }


def test_cli_cloud_auth_success_output_is_never_shown(env, monkeypatch):
    monkeypatch.setattr(doctor, "run_process", _fake_run(auth=(0, PLANTED_QUOTA_OUT)))
    result = _doctor(env, ["--json"])
    assert result.exit_code == 0
    assert "192.0.2.10" not in result.stdout and "compute instances" not in result.stdout


def test_cli_cloud_auth_skipped_when_clouds_fails(env, monkeypatch):
    (env / "home" / doctor.CLOUDS_REL).chmod(0o644)
    calls = []
    monkeypatch.setattr(doctor, "run_process", _fake_run(calls))
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[2] == f"WARN  cloud-auth  {doctor.CLOUD_AUTH_SKIPPED}"
    assert all(argv[1:] != QUOTA_ARGS for argv, _env in calls)


def test_cli_cloud_auth_timeout_is_a_fail(env, monkeypatch):
    monkeypatch.setattr(doctor, "run_process", _fake_run(auth=TimeoutError("slow")))
    result = _doctor(env)
    assert result.exit_code == 1
    assert result.stdout.splitlines()[2] == (
        "FAIL  cloud-auth  " + doctor.CLOUD_AUTH_TIMED_OUT.format(cloud=CLOUD, seconds=30)
    )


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
            "yaml",
            "ostack_agent",
        ), name
        if top == "yaml":
            assert name == "yaml", name
        if top == "ostack_agent":
            assert name in (
                "ostack_agent",
                "ostack_agent.launcher",
                "ostack_agent.provider_token",
                "ostack_agent.config",
                "ostack_agent.config.Config",
                "ostack_agent.config.ConfigError",
                "ostack_agent.config.load_config",
                "ostack_agent.platform",
                "ostack_agent.platform.rhosp",
            ), name


def test_doctor_imports_no_openstack_library_nor_read_tool():
    for name in _imports(PKG / "doctor.py"):
        top = name.split(".")[0]
        assert top not in ("openstack", "openstacksdk", "keystoneauth1", "openstackclient"), name
        assert not name.startswith(("ostack_agent.api", "ostack_agent.cli")), name
        assert name not in ("ostack_agent.api", "ostack_agent.cli"), name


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


def _read_fn_default_nodes(tree):
    """The nodes of the ``read_fn`` default of ``DoctorIO`` (the one ``os.read``)."""
    (cls,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DoctorIO"]
    (stmt,) = [
        n
        for n in cls.body
        if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "read_fn"
    ]
    return {id(node) for node in ast.walk(stmt)}


def test_doctor_has_no_process_or_write_calls():
    tree = ast.parse((PKG / "doctor.py").read_text(encoding="utf-8"))
    inside = _run_process_nodes(tree)
    read_default = _read_fn_default_nodes(tree)
    for node in ast.walk(tree):
        if id(node) in inside:
            continue  # the default runner: see test_subprocess_only_in_the_default_runner
        if isinstance(node, ast.Attribute) and node.attr == "read" and id(node) in read_default:
            # The bounded clouds.yaml reader: see test_clouds_read_is_bounded.
            assert isinstance(node.value, ast.Name) and node.value.id == "os"
            continue
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "yaml":
                assert node.attr in ("safe_load", "YAMLError"), node.attr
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
    # agent_app: only probe_credential_role, for the line chat banner (R4-e5b).
    assert sorted(importers) == ["agent_app.py", "agent_cli.py"]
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
    assert "- `cloud-auth`:" in readme
    assert "- `credential-expiry`:" in readme
    assert "- `locale`:" in readme
    assert f"PASS  locale  {doctor.LOCALE_OK}" in readme
    assert doctor.LOCALE_MISSING in " ".join(readme.split())
    assert "LC_ALL=C.UTF-8 /usr/bin/locale charmap" in agents
    assert "ostack info credential --json" in agents
    assert "ostack info quota" in agents


# --------------------------------------------------------------------------
# credential-role (R4-e5a; the same fake child as credential-expiry)
# --------------------------------------------------------------------------


def _role(bin_path, cloud_auth=PASS, state=None, **kw):
    """``check_credential_role`` alone; no ssh, no config loading."""
    kw.setdefault("passwd_home", lambda: "/agent-home")
    kw.setdefault("venv_bin", lambda: str(bin_path))
    kw.setdefault("getenv", lambda name: None)
    kw.setdefault("run_fn", _fake_run())
    kw.setdefault("ssh_runner", _fail_hard)
    kw.setdefault("load_config", _fail_hard)
    if state is None:
        state = doctor._State(config=Config(platform="rhosp", cloud=CLOUD), cloud_auth=cloud_auth)
    return doctor.check_credential_role(DoctorIO(**kw), state)


def _cred_calls(calls):
    return [argv for argv, _env in calls if argv[1:] == CREDENTIAL_ARGS]


def test_credential_role_is_right_after_credential_expiry():
    names = [name for name, _check in doctor.CHECKS]
    assert names.index("credential-role") == names.index("credential-expiry") + 1


def test_run_checks_starts_one_credential_child_for_both_checks(deploy):
    calls = []
    results = _by_name(doctor.run_checks(_io(deploy, run_fn=_fake_run(calls))))
    assert results["credential-expiry"].state == PASS
    assert results["credential-role"] == CheckResult(
        "credential-role", PASS, "credential role: reader"
    )
    assert len(_cred_calls(calls)) == 1


def test_role_and_expiry_share_the_child_in_either_order(venv_bin):
    calls = []
    state = doctor._State(config=Config(platform="rhosp", cloud=CLOUD), cloud_auth=PASS)
    io = DoctorIO(
        passwd_home=lambda: "/agent-home",
        venv_bin=lambda: str(venv_bin),
        getenv=lambda name: None,
        run_fn=_fake_run(calls),
    )
    assert doctor.check_credential_role(io, state).state == PASS
    assert doctor.check_credential_expiry(io, state).state == PASS
    assert doctor.check_credential_role(io, state).state == PASS
    assert len(_cred_calls(calls)) == 1


@pytest.mark.parametrize("cred", [TimeoutError("slow"), OSError(errno.EIO, "io"), (1, b"")])
def test_failed_child_is_not_retried_by_credential_role(deploy, cred):
    calls = []
    results = _by_name(doctor.run_checks(_io(deploy, run_fn=_fake_run(calls, cred=cred))))
    assert results["credential-expiry"].state == WARN
    assert results["credential-role"] == CheckResult(
        "credential-role", WARN, doctor.ROLE_UNREADABLE
    )
    assert len(_cred_calls(calls)) == 1


@pytest.mark.parametrize("cloud_auth", [WARN, FAIL, None, "BOGUS"])
def test_credential_role_without_cloud_auth_pass_runs_nothing(cloud_auth):
    io = DoctorIO(
        passwd_home=_fail_hard,
        venv_bin=_fail_hard,
        getenv=_fail_hard,
        run_fn=_fail_hard,
        stat_fn=_fail_hard,
        access_fn=_fail_hard,
        ssh_runner=_fail_hard,
        load_config=_fail_hard,
    )
    result = doctor.check_credential_role(io, doctor._State(cloud_auth=cloud_auth))
    assert result == CheckResult("credential-role", WARN, doctor.CREDENTIAL_SKIPPED)


@pytest.mark.parametrize("auth", [(1, b""), TimeoutError("slow")])
def test_credential_role_after_failed_cloud_auth_in_run_checks(deploy, auth):
    calls = []
    results = _by_name(doctor.run_checks(_io(deploy, run_fn=_fake_run(calls, auth=auth))))
    assert results["credential-role"] == CheckResult(
        "credential-role", WARN, doctor.CREDENTIAL_SKIPPED
    )
    assert _cred_calls(calls) == []


@pytest.mark.parametrize(
    "role, rules, state, hint",
    [
        ("reader", 0, PASS, "credential role: reader"),
        ("reader", None, PASS, "credential role: reader"),
        ("reader", 4, PASS, "credential role: reader"),
        ("admin", 0, WARN, doctor.ROLE_ADMIN_NO_RULES),
        ("admin", None, WARN, doctor.ROLE_ADMIN_NO_RULES),
        ("admin", 1, WARN, doctor.ROLE_ADMIN_RULES),
        ("admin", 25, WARN, doctor.ROLE_ADMIN_RULES),
        ("member", 0, WARN, doctor.ROLE_MEMBER),
        ("member", 3, WARN, doctor.ROLE_MEMBER),
        ("unknown", 0, WARN, doctor.ROLE_UNKNOWN),
    ],
)
def test_credential_role_verdicts(venv_bin, role, rules, state, hint):
    out = _cred_out(30 * 86400, role=role, access_rules=rules)
    result = _role(venv_bin, run_fn=_fake_run(cred=(0, out)))
    assert result == CheckResult("credential-role", state, hint)
    _assert_no_cred_leak([result])


def test_credential_role_admin_hints():
    for hint in (doctor.ROLE_ADMIN_NO_RULES, doctor.ROLE_ADMIN_RULES):
        assert "admin (read-only enforced by ostack-agent)" in hint
    assert "without server-side access rules" in doctor.ROLE_ADMIN_NO_RULES
    assert "cannot be verified" in doctor.ROLE_ADMIN_RULES
    assert "cannot tell" in doctor.ROLE_UNREADABLE
    assert "README step 2" in doctor.ROLE_MEMBER


BAD_ROLE_OUTPUTS = [
    b"",
    b"not json",
    b"[]",
    b"null",
    json.dumps([{"role": "reader", "access_rules": 0}]).encode(),
    json.dumps({"role": "reader"}).encode(),
    json.dumps({"access_rules": 0}).encode(),
    _cred_out(1, role="Reader"),
    _cred_out(1, role="READER"),
    _cred_out(1, role=" reader"),
    _cred_out(1, role=LEAKMARK),
    _cred_out(1, role=None),
    _cred_out(1, role=["reader"]),
    _cred_out(1, role=1),
    _cred_out(1, access_rules=True),
    _cred_out(1, access_rules=False),
    _cred_out(1, access_rules=-1),
    _cred_out(1, access_rules=1.0),
    _cred_out(1, access_rules="0"),
    _cred_out(1, access_rules=[{"path": f"/{LEAKMARK}"}]),
    _cred_out(1, access_rules={"n": 1}),
    b"\xff\xfe" + _cred_out(1),
    b"[" * 5000,
    _cred_out(1)[:-1],
]


@pytest.mark.parametrize("out", BAD_ROLE_OUTPUTS)
def test_credential_role_bad_output_is_a_fixed_warn(venv_bin, out):
    result = _role(venv_bin, run_fn=_fake_run(cred=(0, out)))
    assert result == CheckResult("credential-role", WARN, doctor.ROLE_UNREADABLE)
    _assert_no_cred_leak([result])


@pytest.mark.parametrize("code", [1, 2, -9])
def test_credential_role_nonzero_exit_is_a_warn(venv_bin, code):
    result = _role(venv_bin, run_fn=_fake_run(cred=(code, _cred_out(1, role="reader"))))
    assert result == CheckResult("credential-role", WARN, doctor.ROLE_UNREADABLE)


@pytest.mark.parametrize(
    "exc", [TimeoutError("slow"), FileNotFoundError(errno.ENOENT, "gone"), OSError(errno.EIO, "x")]
)
def test_credential_role_runner_errors_are_a_warn(venv_bin, exc):
    result = _role(venv_bin, run_fn=_fake_run(cred=exc))
    assert result == CheckResult("credential-role", WARN, doctor.ROLE_UNREADABLE)


def test_credential_role_ignores_other_fields(venv_bin):
    out = _cred_out(-5, expires_at="planted", secret=LEAK_SECRET, roles=[LEAKMARK])
    result = _role(venv_bin, run_fn=_fake_run(cred=(0, out)))
    assert result == CheckResult("credential-role", PASS, "credential role: reader")
    _assert_no_cred_leak([result])


def test_cli_admin_credential_is_a_warn_and_exits_zero(env, monkeypatch):
    out = _cred_out(30 * 86400, role="admin", access_rules=0)
    monkeypatch.setattr(doctor, "run_process", _fake_run(cred=(0, out)))
    result = _doctor(env)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[4] == f"WARN  credential-role  {doctor.ROLE_ADMIN_NO_RULES}"
    data = json.loads(_doctor(env, ["--json"]).stdout)
    (entry,) = [c for c in data["checks"] if c["name"] == "credential-role"]
    assert entry == {"name": "credential-role", "state": "WARN", "hint": doctor.ROLE_ADMIN_NO_RULES}
    assert data["summary"] == {"pass": 11, "warn": 1, "fail": 0}
    for text in (result.stdout, json.dumps(data)):
        assert LEAKMARK not in text and LEAK_SECRET not in text


def test_doctor_role_classes_match_the_credentials_module():
    """doctor keeps its own copy (no ``api`` import); it must not drift."""
    from ostack_agent.api import credentials

    assert doctor._ROLE_CLASSES == credentials.ROLE_CLASSES


# --------------------------------------------------------------------------
# probe_credential_role: the chat banner's credential child (M5.5 R4-e5b)
# --------------------------------------------------------------------------


def _probe(bin_path, **kw):
    """``probe_credential_role`` with fake I/O; no ssh, no config loading."""
    kw.setdefault("passwd_home", lambda: "/agent-home")
    kw.setdefault("venv_bin", lambda: str(bin_path))
    kw.setdefault("getenv", lambda name: None)
    kw.setdefault("run_fn", _fake_run())
    kw.setdefault("ssh_runner", _fail_hard)
    kw.setdefault("load_config", _fail_hard)
    return doctor.probe_credential_role(DoctorIO(**kw))


def test_probe_timeout_constant():
    assert 0 < doctor.BANNER_CREDENTIAL_TIMEOUT <= 10


@pytest.mark.parametrize("value", ["/etc/ostack-agent/config.yaml", None, "", "config.yaml"])
def test_probe_runs_only_the_credential_child(venv_bin, value):
    calls, timeouts, cred_calls = [], [], []
    role = _probe(venv_bin, getenv=lambda name: value, run_fn=_fake_run(calls, timeouts=timeouts))
    assert role == "reader"
    assert len(calls) == 1  # no cloud-auth gate: one process
    argv, env = calls[0]
    assert argv == [str(venv_bin / "ostack"), *doctor.CREDENTIAL_EXPIRY_ARGS]
    assert argv == [str(venv_bin / "ostack"), "info", "credential", "--json"]
    assert timeouts == [doctor.BANNER_CREDENTIAL_TIMEOUT]
    # Exactly the env of the doctor's credential child (nothing inherited).
    _cred(venv_bin, getenv=lambda name: value, run_fn=_fake_run(cred_calls))
    assert env == cred_calls[0][1]
    expected = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/agent-home"}
    if value == "/etc/ostack-agent/config.yaml":
        expected["OSTACK_CONFIG"] = value
    assert env == expected


def test_probe_timeout_is_passed(venv_bin):
    timeouts = []
    _probe_io = DoctorIO(
        passwd_home=lambda: "/agent-home",
        venv_bin=lambda: str(venv_bin),
        getenv=lambda name: None,
        run_fn=_fake_run(timeouts=timeouts),
    )
    assert doctor.probe_credential_role(_probe_io, timeout=3) == "reader"
    assert timeouts == [3]


@pytest.mark.parametrize("role", ["admin", "member", "reader", "unknown"])
def test_probe_returns_the_role_class(venv_bin, role):
    out = _cred_out(100, role=role, roles=[LEAKMARK], secret=LEAK_SECRET)
    assert _probe(venv_bin, run_fn=_fake_run(cred=(0, out))) == role


@pytest.mark.parametrize(
    "cred",
    [
        TimeoutError("slow"),
        OSError(errno.EIO, "io"),
        FileNotFoundError(errno.ENOENT, "gone"),
        RuntimeError("anything"),
        (1, _cred_out(100)),
        (-9, _cred_out(100)),
        (True, _cred_out(100)),
        (0, None),
        (0, _cred_out(100).decode()),
        (0, b""),
        (0, b"not json " + LEAKMARK.encode()),
        (0, b"\xff\xfe"),
        (0, b"[]"),
        (0, _cred_out(100, role=LEAKMARK)),
        (0, _cred_out(100, role="Admin")),
        (0, _cred_out(100, role=None)),
        (0, json.dumps({"role": "admin"}).encode()),  # access_rules missing
        (0, json.dumps({"access_rules": 0}).encode()),  # role missing
        (0, _cred_out(100, access_rules=-1)),
        (0, _cred_out(100, access_rules=True)),
    ],
)
def test_probe_none_on_any_failure(venv_bin, cred):
    assert _probe(venv_bin, run_fn=_fake_run(cred=cred)) is None


@pytest.mark.parametrize(
    "kw",
    [
        {"passwd_home": lambda: "relative/home"},
        {"passwd_home": lambda: None},
        {"passwd_home": lambda: (_ for _ in ()).throw(KeyError("no user"))},
        {"venv_bin": lambda: "relative/bin"},
        {"venv_bin": lambda: "/nonexistent-venv/bin"},
        {"venv_bin": lambda: (_ for _ in ()).throw(RuntimeError("no venv"))},
    ],
)
def test_probe_none_without_a_usable_home_or_tool_runs_nothing(venv_bin, kw):
    kw.setdefault("run_fn", _fail_hard)
    assert _probe(venv_bin, **kw) is None


def test_probe_lets_keyboard_interrupt_through(venv_bin):
    with pytest.raises(KeyboardInterrupt):
        _probe(venv_bin, run_fn=_fake_run(cred=KeyboardInterrupt()))


def test_probe_returns_nothing_of_the_output(venv_bin):
    out = _cred_out(100, role="admin", roles=[LEAKMARK], secret=LEAK_SECRET)
    role = _probe(venv_bin, run_fn=_fake_run(cred=(0, out)))
    assert role == "admin"
    assert LEAKMARK not in repr(role) and LEAK_SECRET not in repr(role)


def test_probe_default_io_uses_the_default_runner(monkeypatch, tmp_path):
    """Without ``io`` the probe builds a default DoctorIO (runner faked here)."""
    bin_path = _make_venv_bin(tmp_path / "venv" / "bin")
    calls = []
    monkeypatch.setattr(launcher, "default_venv_bin", lambda: str(bin_path))
    monkeypatch.setattr(launcher, "passwd_home", lambda uid: "/agent-home")
    monkeypatch.setattr(
        doctor, "run_process", lambda argv, env, timeout=None: calls.append(timeout) or (1, b"")
    )
    assert doctor.probe_credential_role() is None
    assert calls == [doctor.BANNER_CREDENTIAL_TIMEOUT]
