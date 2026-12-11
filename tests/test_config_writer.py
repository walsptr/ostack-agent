"""Tests for the config.yaml writer (M5.3 R3-21b).

Every test uses a temporary home (``tmp_path``); ``tests/conftest.py`` makes
the passwd home lookup fail hard, so the real ``~/.config`` is never used.
The inventories are the scrubbed fixtures of ``tests/fixtures/rhosp/inventory``.
"""

import ast
import io
import json
import os
import stat
import subprocess  # nosec B404 - runs this module with python -I -m in one test
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from ostack_agent import config_writer as cw
from ostack_agent import provider_token
from ostack_agent.config import load_config
from ostack_agent.tripleo_inventory import build_config, render_config

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
MODULE = PKG / "config_writer.py"
FIXTURES = Path(__file__).parent / "fixtures" / "rhosp" / "inventory"

NOW = datetime(2026, 12, 9, 1, 2, 3, tzinfo=timezone.utc)
BACKUP = "config.yaml.bak.20261209T010203Z"
OLD = b"# old config\nplatform: rhosp\n"


def _fixture(name):
    return (FIXTURES / name).read_bytes()


def _expected(name="overcloud.json", cloud="overcloud", tz="UTC"):
    inventory = json.loads(_fixture(name))
    return render_config(build_config(inventory, cloud=cloud, log_timezone=tz)).encode("utf-8")


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return str(h)


def _app(home):
    return Path(home) / ".config" / "ostack-agent"


def _target(home):
    return _app(home) / "config.yaml"


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


class _NoRead(io.RawIOBase):
    """A stdin that must not be read."""

    def read(self, *args):
        raise AssertionError("stdin must not be read")


def _run(argv, data=b"", home=None, now=lambda: NOW, stdin=None):
    out = io.BytesIO()
    err = io.StringIO()
    code = cw.main(
        argv,
        stdin=stdin if stdin is not None else io.BytesIO(data),
        stdout=out,
        stderr=err,
        home=home,
        now=now,
    )
    return code, out.getvalue(), err.getvalue()


def _existing(home, data=OLD, mode=0o600):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    _target(home).write_bytes(data)
    os.chmod(_target(home), mode)
    old = 1_000_000_000
    os.utime(_target(home), (old, old))
    os.utime(_app(home), (old, old))


def _snapshot(home):
    t = os.lstat(_target(home))
    d = os.lstat(_app(home))
    return (
        _target(home).read_bytes(),
        t.st_mode,
        t.st_mtime_ns,
        d.st_mode,
        d.st_mtime_ns,
        _tree(_app(home)),
    )


# --------------------------------------------------------------------------
# 1. preview
# --------------------------------------------------------------------------


def test_preview_prints_the_rendered_config(home):
    code, out, err = _run(["preview", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 0
    assert out == _expected()
    assert err == ""
    assert _tree(home) == []


def test_preview_with_log_timezone_and_equals_form(home):
    argv = ["preview", "--cloud=overcloud-reader", "--log-timezone=+07:00"]
    code, out, err = _run(argv, _fixture("overcloud.json"), home)
    assert code == 0
    assert out == _expected(cloud="overcloud-reader", tz="+07:00")
    assert yaml.safe_load(out)["log_timezone"] == "+07:00"


def test_preview_warnings_go_to_stderr(home):
    code, out, err = _run(
        ["preview", "--cloud", "overcloud"], _fixture("custom_controller.json"), home
    )
    assert code == 0
    assert out == _expected("custom_controller.json")
    assert err
    assert all(line.startswith("warning: inventory group ") for line in err.splitlines())
    assert b"warning" not in out


def test_preview_opens_no_file_for_writing(monkeypatch, home):
    real_open = os.open

    def guarded_open(path, flags, *args, **kwargs):
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT), "write open in preview"
        return real_open(path, flags, *args, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError("no write in preview")

    monkeypatch.setattr(os, "open", guarded_open)
    monkeypatch.setattr(os, "mkdir", forbidden)
    monkeypatch.setattr(provider_token, "open_app_dir", forbidden)
    monkeypatch.setattr(cw, "write_config", forbidden)
    code, out, _ = _run(["preview", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 0
    assert out == _expected()
    assert _tree(home) == []


class _Endless(io.RawIOBase):
    def __init__(self):
        self.total = 0

    def readable(self):
        return True

    def read(self, size=-1):
        assert size is not None and size > 0
        self.total += size
        return b" " * size


def test_input_too_big_is_refused_before_parsing(monkeypatch, home):
    def forbidden(*args, **kwargs):
        raise AssertionError("json.loads must not run")

    monkeypatch.setattr(cw.json, "loads", forbidden)
    stream = _Endless()
    code, out, err = _run(["preview", "--cloud", "overcloud"], home=home, stdin=stream)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_TOO_BIG + "\n"
    assert stream.total == cw.MAX_INPUT_BYTES + 1


def test_input_of_exactly_the_limit_is_accepted(home):
    data = _fixture("overcloud.json")
    padded = data + b" " * (cw.MAX_INPUT_BYTES - len(data))
    assert len(padded) == cw.MAX_INPUT_BYTES
    code, out, _ = _run(["preview", "--cloud", "overcloud"], padded, home)
    assert code == 0
    assert out == _expected()


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"{",
        b"FAKE-not-json",
        b'{"_meta": FAKE}',
        b"\xff\xfe{}",
        b"[" * 200000 + b"]" * 200000,
        b'{"x": ' + b"9" * 5000 + b"}",
        b"\xef\xbb\xbf{}",
    ],
)
def test_broken_json_is_one_fixed_line(home, data):
    code, out, err = _run(["preview", "--cloud", "overcloud"], data, home)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_JSON + "\n"


@pytest.mark.parametrize("data", [b"[]", b'"x"', b"3", b"null"])
def test_json_that_is_not_an_object_is_refused(home, data):
    code, out, err = _run(["preview", "--cloud", "overcloud"], data, home)
    assert code == 1
    assert out == b""
    assert err.startswith("inventory: must be the JSON object")
    assert err.count("\n") == 1


def test_inventory_error_is_one_fixed_line(home):
    for command in ("preview", "write"):
        code, out, err = _run(
            [command, "--cloud", "overcloud"], _fixture("missing_ctlplane_ip.json"), home
        )
        assert code == 1
        assert out == b""
        assert err.startswith("inventory: host ") and "ctlplane_ip" in err
        assert err.count("\n") == 1
    assert _tree(home) == []


def test_unusable_ctlplane_ip_stops_the_writer(home):
    inventory = json.loads(_fixture("overcloud.json"))
    inventory["_meta"]["hostvars"]["overcloud-controller-0"]["ctlplane_ip"] = "127.0.0.1"
    code, out, err = _run(["write", "--cloud", "overcloud"], json.dumps(inventory).encode(), home)
    assert code == 1
    assert out == b""
    assert "unusable ctlplane_ip" in err
    assert "127.0.0.1" not in err
    assert _tree(home) == []


def test_stdin_read_error_is_fixed(home):
    class Broken(io.RawIOBase):
        def read(self, size=-1):
            raise OSError("FAKE-io-detail")

    code, out, err = _run(["preview", "--cloud", "overcloud"], home=home, stdin=Broken())
    assert code == 1
    assert out == b""
    assert err == cw.ERR_INPUT + "\n"


# --------------------------------------------------------------------------
# 2. write
# --------------------------------------------------------------------------


def test_write_is_byte_identical_to_preview(home):
    data = _fixture("overcloud.json")
    _, preview, _ = _run(["preview", "--cloud", "overcloud"], data, home)
    code, out, err = _run(["write", "--cloud", "overcloud"], data, home)
    assert code == 0
    assert err == ""
    assert out == b"config writer: wrote ~/.config/ostack-agent/config.yaml (6 nodes)\n"
    assert _target(home).read_bytes() == preview
    assert _mode(_target(home)) == 0o600
    assert _mode(_app(home)) == 0o700
    assert _mode(Path(home) / ".config") == 0o700
    assert _tree(_app(home)) == ["config.yaml"]


def test_write_mode_ignores_umask(home):
    old = os.umask(0o000)
    try:
        code, _, _ = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    finally:
        os.umask(old)
    assert code == 0
    assert _mode(_target(home)) == 0o600
    assert _mode(_app(home)) == 0o700


def test_written_file_passes_load_config(home):
    code, _, _ = _run(
        ["write", "--cloud", "overcloud", "--log-timezone", "Asia/Jakarta"],
        _fixture("overcloud.json"),
        home,
    )
    assert code == 0
    config = load_config(str(_target(home)))
    assert config.platform == "rhosp"
    assert config.cloud == "overcloud"
    assert config.log_timezone == "Asia/Jakarta"
    names = {node.name: node.roles for node in config.nodes}
    assert names["overcloud-computeinstanceha-0"] == ("compute",)
    assert sum(1 for roles in names.values() if "controller" in roles) == 3


def test_write_uses_passwd_home_not_env(monkeypatch, tmp_path, home):
    env_home = tmp_path / "env-home"
    env_home.mkdir()
    monkeypatch.setenv("HOME", str(env_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(env_home / "xdg"))
    monkeypatch.setenv("OSTACK_CONFIG", str(env_home / "elsewhere.yaml"))
    monkeypatch.setattr(provider_token, "passwd_home", lambda: home)
    code, _, _ = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home=None)
    assert code == 0
    assert _target(home).is_file()
    assert _tree(env_home) == []


def test_missing_passwd_home_is_fixed_error(monkeypatch):
    def no_home():
        raise KeyError("FAKE-uid")

    monkeypatch.setattr(provider_token, "passwd_home", no_home)
    code, out, err = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"))
    assert code == 1
    assert out == b""
    assert err == cw.ERR_HOME + "\n"


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777])
def test_unsafe_app_dir_is_refused(home, mode):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), mode)
    code, out, err = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_DIR + "\n"
    assert list(_app(home).iterdir()) == []


def test_symlinked_app_dir_is_refused(home, tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (Path(home) / ".config").mkdir(mode=0o700)
    os.symlink(real, _app(home))
    code, _, err = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 1
    assert err == cw.ERR_DIR + "\n"
    assert list(real.iterdir()) == []


def test_atomic_write_failure_leaves_no_temp_file(monkeypatch, home):
    def broken(*args, **kwargs):
        raise OSError("FAKE")

    monkeypatch.setattr(provider_token.os, "replace", broken)
    code, out, err = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_WRITE + "\n"
    assert _tree(_app(home)) == []


# --------------------------------------------------------------------------
# 3. existing target, --force and backups
# --------------------------------------------------------------------------


def test_existing_target_without_force_is_unchanged(home):
    _existing(home)
    before = _snapshot(home)
    code, out, err = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_EXISTS + "\n"
    assert _snapshot(home) == before


def test_force_backs_up_then_replaces(home):
    _existing(home, mode=0o640)
    code, out, err = _run(
        ["write", "--cloud", "overcloud", "--force"], _fixture("overcloud.json"), home
    )
    assert code == 0
    assert err == ""
    assert out.decode().splitlines() == [
        "config writer: wrote ~/.config/ostack-agent/config.yaml (6 nodes)",
        f"config writer: the previous file is kept as ~/.config/ostack-agent/{BACKUP}",
    ]
    assert _target(home).read_bytes() == _expected()
    assert _mode(_target(home)) == 0o600
    backup = _app(home) / BACKUP
    assert backup.read_bytes() == OLD
    assert _mode(backup) == 0o600
    assert _tree(_app(home)) == sorted(["config.yaml", BACKUP])


def test_force_before_options_and_local_time_is_utc(home):
    _existing(home)
    local = NOW.astimezone(timezone(timedelta(hours=7)))
    code, _, _ = _run(
        ["write", "--force", "--cloud", "overcloud"],
        _fixture("overcloud.json"),
        home,
        now=lambda: local,
    )
    assert code == 0
    assert (_app(home) / BACKUP).read_bytes() == OLD


def test_backup_name_format():
    assert cw.backup_name(NOW) == BACKUP


def test_existing_backup_name_stops_without_touching_target(home):
    _existing(home)
    (_app(home) / BACKUP).write_bytes(b"older backup\n")
    before = _snapshot(home)
    code, out, err = _run(
        ["write", "--cloud", "overcloud", "--force"], _fixture("overcloud.json"), home
    )
    assert code == 1
    assert out == b""
    assert err == cw.ERR_BACKUP + "\n"
    assert _snapshot(home) == before
    assert (_app(home) / BACKUP).read_bytes() == b"older backup\n"


def test_backup_symlink_is_not_followed(home, tmp_path):
    _existing(home)
    outside = tmp_path / "outside"
    os.symlink(outside, _app(home) / BACKUP)
    before = _snapshot(home)
    code, _, err = _run(
        ["write", "--cloud", "overcloud", "--force"], _fixture("overcloud.json"), home
    )
    assert code == 1
    assert err == cw.ERR_BACKUP + "\n"
    assert not outside.exists()
    assert _snapshot(home) == before


def test_backup_write_failure_leaves_target_and_no_partial_backup(monkeypatch, home):
    _existing(home)
    before = _snapshot(home)

    def broken(fd, data):
        raise OSError("FAKE")

    monkeypatch.setattr(cw, "_write_all", broken)
    code, out, err = _run(
        ["write", "--cloud", "overcloud", "--force"], _fixture("overcloud.json"), home
    )
    assert code == 1
    assert out == b""
    assert err == cw.ERR_BACKUP + "\n"
    # The partial backup is removed again (the directory mtime may move).
    after = _snapshot(home)
    assert after[:4] == before[:4]
    assert after[5] == before[5] == ["config.yaml"]


def test_old_file_too_big_is_not_replaced(monkeypatch, home):
    _existing(home)
    monkeypatch.setattr(cw, "MAX_OLD_BYTES", len(OLD) - 1)
    before = _snapshot(home)
    code, _, err = _run(
        ["write", "--cloud", "overcloud", "--force"], _fixture("overcloud.json"), home
    )
    assert code == 1
    assert err == cw.ERR_BACKUP + "\n"
    assert _snapshot(home) == before


@pytest.mark.parametrize("force", [False, True])
def test_symlink_target_is_refused(home, tmp_path, force):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    outside = tmp_path / "outside.yaml"
    outside.write_bytes(OLD)
    os.symlink(outside, _target(home))
    argv = ["write", "--cloud", "overcloud"] + (["--force"] if force else [])
    code, out, err = _run(argv, _fixture("overcloud.json"), home)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_TARGET + "\n"
    assert os.path.islink(_target(home))
    assert outside.read_bytes() == OLD
    assert _tree(_app(home)) == ["config.yaml"]


@pytest.mark.parametrize("force", [False, True])
def test_directory_target_is_refused(home, force):
    _target(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    argv = ["write", "--cloud", "overcloud"] + (["--force"] if force else [])
    code, _, err = _run(argv, _fixture("overcloud.json"), home)
    assert code == 1
    assert err == cw.ERR_TARGET + "\n"
    assert _target(home).is_dir()


@pytest.mark.parametrize("force", [False, True])
def test_target_of_other_owner_is_refused(monkeypatch, home, force):
    _existing(home)
    before = _snapshot(home)
    real = cw._target_stat

    def other_owner(dir_fd, error=cw.ERR_WRITE):
        st = real(dir_fd, error)
        fields = list(st[:10])
        fields[stat.ST_UID] = os.geteuid() + 1
        return os.stat_result(fields)

    monkeypatch.setattr(cw, "_target_stat", other_owner)
    argv = ["write", "--cloud", "overcloud"] + (["--force"] if force else [])
    code, _, err = _run(argv, _fixture("overcloud.json"), home)
    assert code == 1
    assert err == cw.ERR_TARGET + "\n"
    assert _snapshot(home) == before


# --------------------------------------------------------------------------
# 3b. identical content and the read-only check (R4-5a)
# --------------------------------------------------------------------------

CHECK = ["check", "--cloud", "overcloud"]


def _check(home, data=None):
    return _run(CHECK, _fixture("overcloud.json") if data is None else data, home)


@pytest.mark.parametrize("force", [False, True])
def test_write_identical_content_is_unchanged_without_backup(home, force):
    _existing(home, data=_expected())
    before = _snapshot(home)
    inode = os.lstat(_target(home)).st_ino
    argv = ["write", "--cloud", "overcloud"] + (["--force"] if force else [])
    code, out, err = _run(argv, _fixture("overcloud.json"), home)
    assert code == 0
    assert out == b"config writer: unchanged ~/.config/ostack-agent/config.yaml\n"
    assert err == ""
    assert _snapshot(home) == before
    assert os.lstat(_target(home)).st_ino == inode
    assert _tree(_app(home)) == ["config.yaml"]


@pytest.mark.parametrize(
    "old", [OLD, b"", None], ids=["other", "empty", "same-size-other-bytes"]
)  # fmt: skip
def test_write_other_content_without_force_is_still_refused(home, old):
    if old is None:
        expected = _expected()
        old = bytes([expected[0] ^ 1]) + expected[1:]
        assert len(old) == len(expected) and old != expected
    _existing(home, data=old)
    before = _snapshot(home)
    code, out, err = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_EXISTS + "\n"
    assert _snapshot(home) == before


def test_write_unreadable_target_without_force_is_refused(monkeypatch, home):
    _existing(home)
    before = _snapshot(home)
    real_open = cw.os.open

    def no_read(path, flags, *args, **kwargs):
        if path == cw.CONFIG_FILE and not flags & os.O_WRONLY:
            raise PermissionError("FAKE")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(cw.os, "open", no_read)
    code, _, err = _run(["write", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 1
    assert err == cw.ERR_EXISTS + "\n"
    assert _snapshot(home) == before


def test_check_absent_without_directory_creates_nothing(home):
    code, out, err = _check(home)
    assert (code, out, err) == (0, b"absent\n", "")
    assert _tree(home) == []


def test_check_absent_with_empty_directory_creates_nothing(home):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    before = _tree(home)
    code, out, err = _check(home)
    assert (code, out, err) == (0, b"absent\n", "")
    assert _tree(home) == before


def test_check_unchanged(home):
    _existing(home, data=_expected())
    before = _snapshot(home)
    code, out, err = _check(home)
    assert (code, out, err) == (0, b"unchanged\n", "")
    assert _snapshot(home) == before


@pytest.mark.parametrize("old", [OLD, b"", None], ids=["other", "empty", "same-size"])
def test_check_differs(home, old):
    if old is None:
        expected = _expected()
        old = bytes([expected[0] ^ 1]) + expected[1:]
    _existing(home, data=old)
    before = _snapshot(home)
    code, out, err = _check(home)
    assert (code, out, err) == (0, b"differs\n", "")
    assert _snapshot(home) == before


def test_check_uses_the_log_timezone_and_cloud(home):
    _existing(home, data=_expected(cloud="overcloud-reader", tz="+07:00"))
    argv = ["check", "--cloud", "overcloud-reader", "--log-timezone", "+07:00"]
    assert _run(argv, _fixture("overcloud.json"), home)[:2] == (0, b"unchanged\n")
    assert _check(home)[:2] == (0, b"differs\n")


def test_check_prints_no_warnings(home):
    data = _fixture("custom_controller.json")
    assert _run(["preview", "--cloud", "overcloud"], data, home)[2] != ""
    code, out, err = _check(home, data)
    assert (code, out, err) == (0, b"absent\n", "")


def test_check_symlink_target_is_refused(home, tmp_path):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    outside = tmp_path / "outside.yaml"
    outside.write_bytes(_expected())
    os.symlink(outside, _target(home))
    code, out, err = _check(home)
    assert (code, out, err) == (1, b"", cw.ERR_TARGET + "\n")
    assert os.path.islink(_target(home))


def test_check_directory_target_is_refused(home):
    _target(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    code, out, err = _check(home)
    assert (code, out, err) == (1, b"", cw.ERR_TARGET + "\n")


def test_check_target_of_other_owner_is_refused(monkeypatch, home):
    _existing(home, data=_expected())
    real = cw._target_stat

    def other_owner(dir_fd, error=cw.ERR_WRITE):
        st = real(dir_fd, error)
        fields = list(st[:10])
        fields[stat.ST_UID] = os.geteuid() + 1
        return os.stat_result(fields)

    monkeypatch.setattr(cw, "_target_stat", other_owner)
    code, out, err = _check(home)
    assert (code, out, err) == (1, b"", cw.ERR_TARGET + "\n")


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777])
def test_check_unsafe_app_dir_is_refused(home, mode):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), mode)
    before = _tree(home)
    code, out, err = _check(home)
    assert (code, out, err) == (1, b"", cw.ERR_DIR + "\n")
    assert _tree(home) == before


def test_check_symlinked_app_dir_is_refused(home, tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (real / "config.yaml").write_bytes(_expected())
    (Path(home) / ".config").mkdir(mode=0o700)
    os.symlink(real, _app(home))
    code, out, err = _check(home)
    assert (code, out, err) == (1, b"", cw.ERR_DIR + "\n")


def test_check_read_failure_after_render_is_err_read(monkeypatch, home):
    _existing(home, data=_expected())

    def broken(fd, n):
        raise OSError("FAKE-detail")

    monkeypatch.setattr(cw.os, "read", broken)
    code, out, err = _check(home)
    assert (code, out, err) == (1, b"", cw.ERR_READ + "\n")


def test_check_missing_passwd_home_is_fixed_error(monkeypatch):
    def no_home():
        raise KeyError("FAKE-uid")

    monkeypatch.setattr(provider_token, "passwd_home", no_home)
    code, out, err = _check(None)
    assert (code, out, err) == (1, b"", cw.ERR_HOME + "\n")


def test_check_never_opens_for_writing(monkeypatch, home):
    _existing(home, data=OLD)
    real_open = cw.os.open

    def read_only(path, flags, *args, **kwargs):
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT), path
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(cw.os, "open", read_only)
    monkeypatch.setattr(provider_token.os, "open", read_only)
    monkeypatch.setattr(provider_token.os, "mkdir", None)
    monkeypatch.setattr(cw, "write_config", None)
    assert _check(home)[:2] == (0, b"differs\n")


def test_check_leak_fixture_never_reaches_output(home):
    data = _fixture("leak.json")
    _existing(home, data=b"x\n")
    code, out, err = _run(CHECK, data, home)
    assert (code, out) == (0, b"differs\n")
    assert "FAKE-" not in err


# --------------------------------------------------------------------------
# 4. secrets of the inventory never leave
# --------------------------------------------------------------------------


@pytest.mark.parametrize("force", [False, True])
def test_leak_fixture_never_reaches_output_or_file(home, force):
    data = _fixture("leak.json")
    assert b"FAKE-" in data
    _, preview, perr = _run(["preview", "--cloud", "overcloud"], data, home)
    if force:
        _existing(home)
    argv = ["write", "--cloud", "overcloud"] + (["--force"] if force else [])
    code, out, err = _run(argv, data, home)
    assert code == 0
    for text in (preview.decode(), perr, out.decode(), err, _target(home).read_text()):
        assert "FAKE-" not in text
        assert "rabbit://" not in text
    assert load_config(str(_target(home))).nodes


# --------------------------------------------------------------------------
# 5. usage errors and invalid values
# --------------------------------------------------------------------------

SECRET_ARG = "FAKE-arg-0001"  # noqa: S105 - fake value


@pytest.mark.parametrize(
    "argv",
    [
        [],
        [SECRET_ARG],
        ["Preview", "--cloud", "overcloud"],
        ["preview"],
        ["write"],
        ["preview", "--cloud"],
        ["preview", "--log-timezone", "UTC"],
        ["preview", "--cloud", "a", "--cloud", "b"],
        ["preview", "--cloud", "a", "--cloud=b"],
        ["preview", "--cloud", "a", "--log-timezone", "UTC", "--log-timezone=UTC"],
        ["preview", "--cloud", "a", "--log-timezone"],
        ["preview", "--cloud", "a", "--force"],
        ["preview", "--force", "--cloud", "a"],
        ["write", "--cloud", "a", "--force", "--force"],
        ["write", "--cloud", "a", "--force=yes"],
        ["write", "--cloud", "a", SECRET_ARG],
        ["write", "--cloud", "a", "--" + SECRET_ARG],
        ["write", "--cloud", "a", "--" + SECRET_ARG + "=x"],
        ["--cloud", "a", "write"],
        ["write", "-c", "a"],
        ["preview", "--help"],
        ["check"],
        ["check", "--cloud", "a", "--force"],
        ["check", "--force", "--cloud", "a"],
        ["check", "--cloud", "a", SECRET_ARG],
        ["Check", "--cloud", "a"],
    ],
)
def test_usage_error_is_fixed_and_reads_nothing(home, argv):
    code, out, err = _run(argv, home=home, stdin=_NoRead())
    assert code == 2
    assert out == b""
    assert err == cw.ERR_USAGE + "\n"
    assert SECRET_ARG not in err
    assert _tree(home) == []


@pytest.mark.parametrize("cloud", ["", "-oX", "a b", "x" * 64, SECRET_ARG + "/x"])
def test_invalid_cloud_is_exit_1_without_echo(home, cloud):
    for command in ("preview", "write", "check"):
        code, out, err = _run([command, "--cloud", cloud], home=home, stdin=_NoRead())
        assert code == 1
        assert out == b""
        assert err.startswith("cloud: must be")
        assert err.count("\n") == 1
        assert SECRET_ARG not in err
    assert _tree(home) == []


@pytest.mark.parametrize("tz", ["", "UTC+7", "+7:00", "Not/AZone", SECRET_ARG])
def test_invalid_log_timezone_is_exit_1_without_echo(home, tz):
    argv = ["write", "--cloud", "overcloud", "--log-timezone", tz]
    code, out, err = _run(argv, home=home, stdin=_NoRead())
    assert code == 1
    assert out == b""
    assert err.startswith("log_timezone: must be")
    assert SECRET_ARG not in err
    assert _tree(home) == []


def test_unexpected_error_is_fixed(monkeypatch, home):
    def boom(*args, **kwargs):
        raise RuntimeError("FAKE-detail")

    monkeypatch.setattr(cw, "build_config", boom)
    code, out, err = _run(["preview", "--cloud", "overcloud"], _fixture("overcloud.json"), home)
    assert code == 1
    assert out == b""
    assert err == cw.ERR_UNEXPECTED + "\n"


def test_messages_are_single_lines_without_secret_words():
    messages = [value for name, value in vars(cw).items() if name.startswith("ERR_")]
    assert messages
    for message in messages:
        assert "\n" not in message
        assert message.startswith("config writer: ")
        for word in ("password", "token", "secret", "/home/"):
            assert word not in message.lower()


def test_run_as_module_with_isolated_python(tmp_path):
    # Usage error and preview only: write would use the real passwd home.
    cmd = [sys.executable, "-I", "-m", "ostack_agent.config_writer"]
    usage = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        cmd + ["bogus"], cwd=str(tmp_path), capture_output=True, check=False, timeout=60
    )
    assert usage.returncode == 2
    assert usage.stdout == b""
    assert usage.stderr.decode() == cw.ERR_USAGE + "\n"
    preview = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        cmd + ["preview", "--cloud", "overcloud"],
        cwd=str(tmp_path),
        input=_fixture("overcloud.json"),
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert preview.returncode == 0
    assert preview.stdout == _expected()
    assert preview.stderr == b""
    assert _tree(tmp_path) == []


# --------------------------------------------------------------------------
# 7. static checks
# --------------------------------------------------------------------------


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(("." * node.level) + (node.module or ""))
    return names


def test_module_imports_only_allowed_modules():
    allowed = {
        "json",
        "os",
        "stat",
        "sys",
        "datetime",
        "typing",
        "ostack_agent",
        "ostack_agent.provider_token",
        "ostack_agent.tripleo_inventory",
    }
    assert _imports(MODULE) <= allowed


def test_module_runs_no_process_and_reads_no_env():
    text = MODULE.read_text(encoding="utf-8")
    doc = ast.parse(text).body[0]  # the module docstring may name what is forbidden
    lines = text.splitlines()
    text = "\n".join(lines[: doc.lineno - 1] + lines[doc.end_lineno :])
    for word in (
        "subprocess",
        "socket",
        "urllib",
        "http",
        "environ",
        "getenv",
        "expanduser",
        "OSTACK_CONFIG",
        "shell=",
    ):
        assert word not in text, word
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert not node.attr.startswith(("exec", "spawn", "popen", "system", "fork")), node.attr
        if isinstance(node, ast.Name):
            assert node.id not in ("print", "open", "eval", "exec"), node.id


READ_TOOL_PATHS = ["cli.py", "readonly.py", "normalize.py", "detect.py", "api", "platform"]


def test_read_tool_modules_do_not_import_the_writer():
    files = []
    for rel in READ_TOOL_PATHS:
        path = PKG / rel
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    assert len(files) > len(READ_TOOL_PATHS)
    for path in files:
        assert "config_writer" not in path.read_text(encoding="utf-8"), path
        assert not any("config_writer" in name for name in _imports(path)), path


def test_only_this_module_mentions_the_writer_in_the_package():
    importers = [
        path.relative_to(PKG).as_posix()
        for path in PKG.rglob("*.py")
        if path.name != "config_writer.py" and "config_writer" in path.read_text(encoding="utf-8")
    ]
    assert importers == []
