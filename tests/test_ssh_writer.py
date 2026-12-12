"""Tests for the known_hosts / ~/.ssh/config writer (M5.3 R3-22b).

Every test uses a temporary home (``tmp_path``); ``tests/conftest.py`` makes
the passwd home lookup fail hard, so the real ``~/.ssh`` is never used. The
fixtures of ``tests/fixtures/rhosp/ssh`` are fictitious: TEST-NET addresses
and made-up ssh-ed25519 keys (``bytes([seed]) * 32``).
"""

import ast
import base64
import io
import os
import stat
import subprocess  # nosec B404 - runs this module in a real interpreter in some tests
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ostack_agent import provider_token
from ostack_agent import ssh_writer as sw
from ostack_agent.ssh_trust import (
    BEGIN_MARKER,
    END_MARKER,
    WARN_HOST_ALL,
    WARN_INCLUDE,
    render_ssh_config_block,
)

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
MODULE = PKG / "ssh_writer.py"
FIXTURES = Path(__file__).parent / "fixtures" / "rhosp" / "ssh"

NOW = datetime(2026, 12, 9, 1, 2, 3, tzinfo=timezone.utc)
STAMP = "20261209T010203Z"
LATER = datetime(2026, 12, 9, 1, 2, 4, tzinfo=timezone.utc)

A1 = "192.0.2.10"
A2 = "192.0.2.11"
V6 = "2001:db8::20"
PLANTED = "PLANTED-SECRET-VALUE"


def _key(seed):
    """A fictitious ssh-ed25519 public key (not a real key)."""
    kind = b"ssh-ed25519"
    blob = len(kind).to_bytes(4, "big") + kind + (32).to_bytes(4, "big") + bytes([seed]) * 32
    return base64.b64encode(blob).decode("ascii")


K1, K2, K3, K9 = _key(1), _key(2), _key(3), _key(9)


def _fixture(name):
    return (FIXTURES / name).read_bytes()


KEYS = _fixture("host_keys.txt")
BLOCK = render_ssh_config_block([A1, A2, V6]).encode("ascii")


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return str(h)


def _ssh(home):
    return Path(home) / ".ssh"


def _kh(home):
    return _ssh(home) / "known_hosts"


def _cfg(home):
    return _ssh(home) / "config"


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


class _NoRead(io.RawIOBase):
    """A stdin that must not be read."""

    def read(self, *args):
        raise AssertionError("stdin must not be read")


def _run(argv, data=KEYS, home=None, now=NOW, stdin=None):
    out = io.BytesIO()
    err = io.StringIO()
    code = sw.main(
        argv,
        stdin=stdin if stdin is not None else io.BytesIO(data),
        stdout=out,
        stderr=err,
        home=home,
        now=lambda: now,
    )
    return code, out.getvalue().decode("ascii"), err.getvalue()


def _setup(home, known_hosts=None, config=None, dir_mode=0o700):
    _ssh(home).mkdir()
    os.chmod(_ssh(home), dir_mode)
    for path, data in ((_kh(home), known_hosts), (_cfg(home), config)):
        if data is not None:
            path.write_bytes(data)
            os.chmod(path, 0o600)
    old = 1_000_000_000
    for path in (_kh(home), _cfg(home), _ssh(home)):
        if path.exists():
            os.utime(path, (old, old))


def _snapshot(home):
    result = []
    for path in sorted(Path(home).rglob("*")) + [Path(home)]:
        st = os.lstat(path)
        content = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        result.append((str(path), st.st_mode, st.st_mtime_ns, content))
    return result


# --------------------------------------------------------------------------
# 1. arguments
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["bogus"],
        ["Preview"],
        ["preview", "write"],
        ["write", "--force"],
        ["preview", "--user", "root"],
        ["write", "--identity", "~/.ssh/x"],
        ["--help"],
        ["preview", PLANTED],
        [PLANTED],
    ],
)
def test_usage_error_is_fixed_and_reads_nothing(home, argv):
    out = io.BytesIO()
    err = io.StringIO()
    code = sw.main(argv, stdin=_NoRead(), stdout=out, stderr=err, home="/nonexistent/never")
    assert code == 2
    assert out.getvalue() == b""
    assert err.getvalue() == sw.ERR_USAGE + "\n"
    assert PLANTED not in err.getvalue()
    assert _tree(home) == []


# --------------------------------------------------------------------------
# 2. input
# --------------------------------------------------------------------------


def test_input_too_big_is_refused(home):
    data = b"\n" * (sw.MAX_INPUT_BYTES + 1)
    code, out, err = _run(["preview"], data, home)
    assert (code, out, err) == (1, "", sw.ERR_TOO_BIG + "\n")


def test_input_of_exactly_the_limit_is_read(home):
    line = f"{A1} ssh-ed25519 {K1}\n".encode("ascii")
    data = line + b" " * (sw.MAX_INPUT_BYTES - len(line))
    code, out, _ = _run(["preview"], data, home)
    assert code == 0
    assert f"  add {A1}" in out


@pytest.mark.parametrize("data", [b"", b"\n\n", b"   \n"])
def test_no_key_is_exit_1(home, data):
    code, out, err = _run(["write"], data, home)
    assert (code, out, err) == (1, "", sw.ERR_NO_KEYS + "\n")
    assert _tree(home) == []


def test_non_utf8_input_is_refused(home):
    code, out, err = _run(["preview"], b"\xff" + PLANTED.encode(), home)
    assert (code, out, err) == (1, "", sw.ERR_ENCODING + "\n")


@pytest.mark.parametrize(
    "data",
    [
        f"{PLANTED} ssh-ed25519 {K1}\n",
        f"{A1} ssh-rsa {PLANTED}\n",
        f"{A1} ssh-ed25519 {PLANTED}\n",
        f"# {PLANTED}\n",
        f"@revoked {A1} ssh-ed25519 {K1}\n",
        f"127.0.0.1 ssh-ed25519 {K1}\n",
    ],
)
def test_bad_host_key_input_is_fixed_and_not_echoed(home, data):
    code, out, err = _run(["write"], data.encode("ascii"), home)
    assert code == 1
    assert out == ""
    assert err.startswith("ssh writer: host keys: line 1: ")
    assert err.count("\n") == 1
    assert PLANTED not in err
    assert _tree(home) == []


def test_stdin_read_error_is_fixed(home):
    class Broken(io.RawIOBase):
        def read(self, *args):
            raise OSError(PLANTED)

    code, out, err = _run(["preview"], home=home, stdin=Broken())
    assert (code, out, err) == (1, "", sw.ERR_INPUT + "\n")


# --------------------------------------------------------------------------
# 3. location
# --------------------------------------------------------------------------


def test_passwd_home_not_env(monkeypatch, tmp_path, home):
    monkeypatch.setenv("HOME", str(tmp_path / "env-home"))
    monkeypatch.setattr(provider_token, "passwd_home", lambda: home)
    code, _, _ = _run(["write"], home=None)
    assert code == 0
    assert _kh(home).exists()
    assert not (tmp_path / "env-home").exists()


@pytest.mark.parametrize("value", [KeyError("x"), "relative/home", "/bad\x00home"])
def test_missing_passwd_home_is_fixed_error(monkeypatch, value):
    def lookup():
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(provider_token, "passwd_home", lookup)
    code, out, err = _run(["preview"], home=None)
    assert (code, out, err) == (1, "", sw.ERR_HOME + "\n")


def test_missing_home_directory_is_fixed_error(tmp_path):
    code, out, err = _run(["preview"], home=str(tmp_path / "absent"))
    assert (code, out, err) == (1, "", sw.ERR_HOME + "\n")


def test_preview_without_ssh_dir_creates_nothing(home):
    before = _snapshot(home)
    code, out, err = _run(["preview"], home=home)
    assert code == 0
    assert err == ""
    assert _snapshot(home) == before
    assert not _ssh(home).exists()
    assert "3 key(s) to add, 0 already present, 0 conflict(s)" in out
    assert "managed block new" in out


def test_write_creates_ssh_dir_0700_and_files_0600(home):
    old_umask = os.umask(0)
    try:
        code, out, err = _run(["write"], home=home)
    finally:
        os.umask(old_umask)
    assert code == 0, err
    assert _mode(_ssh(home)) == 0o700
    assert _mode(_kh(home)) == 0o600
    assert _mode(_cfg(home)) == 0o600
    assert _kh(home).read_bytes() == (
        f"{A1} ssh-ed25519 {K1}\n{A2} ssh-ed25519 {K2}\n{V6} ssh-ed25519 {K3}\n".encode()
    )
    assert _cfg(home).read_bytes() == BLOCK
    assert out == (
        "ssh writer: updated ~/.ssh/known_hosts (3 key(s) added)\n"
        "ssh writer: updated ~/.ssh/config (managed block new)\n"
    )
    assert err == ""
    assert _tree(_ssh(home)) == ["config", "known_hosts"]


@pytest.mark.parametrize("command", ["preview", "write"])
@pytest.mark.parametrize("mode", [0o720, 0o702, 0o777])
def test_unsafe_ssh_dir_is_refused(home, command, mode):
    _setup(home, known_hosts=b"", dir_mode=mode)
    before = _snapshot(home)
    code, out, err = _run([command], home=home)
    assert (code, out, err) == (1, "", sw.ERR_SSH_DIR + "\n")
    assert _snapshot(home) == before


@pytest.mark.parametrize("command", ["preview", "write"])
def test_symlinked_ssh_dir_is_refused(home, tmp_path, command):
    real = tmp_path / "real-ssh"
    real.mkdir(mode=0o700)
    os.symlink(str(real), str(_ssh(home)))
    code, out, err = _run([command], home=home)
    assert (code, out, err) == (1, "", sw.ERR_SSH_DIR + "\n")
    assert _tree(real) == []


@pytest.mark.parametrize("command", ["preview", "write"])
def test_ssh_path_that_is_a_file_is_refused(home, command):
    _ssh(home).write_bytes(b"x")
    code, out, err = _run([command], home=home)
    assert (code, out, err) == (1, "", sw.ERR_SSH_DIR + "\n")
    assert _ssh(home).read_bytes() == b"x"


def test_ssh_dir_of_other_owner_is_refused(monkeypatch, home):
    _setup(home)
    monkeypatch.setattr(sw.os, "geteuid", lambda: os.getuid() + 1)
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_SSH_DIR + "\n")
    assert _tree(_ssh(home)) == []


@pytest.mark.parametrize("command", ["preview", "write"])
@pytest.mark.parametrize("name", ["known_hosts", "config"])
def test_symlinked_file_is_refused(home, tmp_path, command, name):
    _setup(home)
    target = tmp_path / "elsewhere"
    target.write_bytes(b"")
    os.symlink(str(target), str(_ssh(home) / name))
    before = _snapshot(home)
    code, out, err = _run([command], home=home)
    assert (code, out, err) == (1, "", sw.ERR_FILE[name] + "\n")
    assert _snapshot(home) == before
    assert target.read_bytes() == b""


@pytest.mark.parametrize("name", ["known_hosts", "config"])
def test_directory_file_is_refused(home, name):
    _setup(home)
    (_ssh(home) / name).mkdir()
    before = _snapshot(home)
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_FILE[name] + "\n")
    assert _snapshot(home) == before


@pytest.mark.parametrize("name", ["known_hosts", "config"])
def test_fifo_file_is_refused_without_blocking(home, name):
    _setup(home)
    os.mkfifo(str(_ssh(home) / name))
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_FILE[name] + "\n")


@pytest.mark.parametrize("name", ["known_hosts", "config"])
def test_file_of_other_owner_is_refused(monkeypatch, home, name):
    _setup(home, known_hosts=b"", config=b"")
    real_fstat = os.fstat

    def fstat(fd):
        st = real_fstat(fd)
        if stat.S_ISREG(st.st_mode) and st.st_ino == os.lstat(_ssh(home) / name).st_ino:
            fields = list(st[:10])
            fields[stat.ST_UID] = os.geteuid() + 1
            return os.stat_result(fields)
        return st

    monkeypatch.setattr(sw.os, "fstat", fstat)
    before = _snapshot(home)
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_FILE[name] + "\n")
    assert _snapshot(home) == before


@pytest.mark.parametrize("command", ["preview", "write"])
@pytest.mark.parametrize("name", ["known_hosts", "config"])
@pytest.mark.parametrize("mode", [0o620, 0o602, 0o666])
def test_group_or_other_writable_file_is_refused(home, command, name, mode):
    _setup(home, known_hosts=_fixture("known_hosts"), config=_fixture("config"))
    os.chmod(_ssh(home) / name, mode)
    os.utime(_ssh(home), (1_000_000_000, 1_000_000_000))
    before = _snapshot(home)
    code, out, err = _run([command], home=home)
    assert (code, out, err) == (1, "", sw.ERR_FILE[name] + "\n")
    assert "writable by group or others" in err
    assert _snapshot(home) == before


@pytest.mark.parametrize("name", ["known_hosts", "config"])
def test_file_larger_than_4_mib_is_refused(home, name):
    big = b"# x\n" * (sw.MAX_EXISTING_BYTES // 4 + 1)
    _setup(home, **{name: big})
    before = _snapshot(home)
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_FILE[name] + "\n")
    assert _snapshot(home) == before


# --------------------------------------------------------------------------
# 4. preview
# --------------------------------------------------------------------------


def test_preview_of_the_fixtures(home):
    _setup(home, known_hosts=_fixture("known_hosts"), config=_fixture("config"))
    before = _snapshot(home)
    code, out, err = _run(["preview"], home=home)
    assert code == 0
    assert err == ""
    assert _snapshot(home) == before
    assert out == (
        "ssh writer: preview, nothing written\n"
        "~/.ssh/known_hosts: 2 key(s) to add, 1 already present, 0 conflict(s)\n"
        f"  add {A2}\n"
        f"  add {V6}\n"
        f"  present {A1}\n"
        "~/.ssh/config: managed block replaced\n" + BLOCK.decode()
    )


def test_preview_unchanged_block_and_warnings(home):
    config = b"Host *\n    ServerAliveInterval 30\nInclude other.conf\n" + BLOCK
    _setup(home, config=config)
    code, out, _ = _run(["preview"], home=home)
    assert code == 0
    assert "~/.ssh/config: managed block unchanged\n" in out
    assert f"warning: ~/.ssh/config line 1: {WARN_HOST_ALL}\n" in out
    assert f"warning: ~/.ssh/config line 3: {WARN_INCLUDE}\n" in out


def test_preview_conflicts_are_exit_1_and_write_nothing(home):
    known_hosts = (
        f"bastion.example.com {PLANTED}\n{A2} ssh-ed25519 {K9}\n@revoked {V6} ssh-ed25519 {K3}\n"
    ).encode()
    config = f"Host {A1} # {PLANTED}\n    User root\nMatch host 192.0.2.*\n".encode()
    _setup(home, known_hosts=known_hosts, config=config)
    before = _snapshot(home)
    code, out, err = _run(["preview"], home=home)
    assert code == 1
    assert err == ""
    assert _snapshot(home) == before
    assert PLANTED not in out
    assert "1 key(s) to add, 0 already present, 2 conflict(s)" in out
    assert f"conflict: ~/.ssh/known_hosts line 2: {A2} has a different ssh-ed25519 key\n" in out
    assert f"conflict: ~/.ssh/known_hosts line 3: {V6} has this key marked @revoked\n" in out
    assert f"conflict: ~/.ssh/config line 1: {A1} is matched by another Host entry\n" in out
    assert f"conflict: ~/.ssh/config line 3: {A2} is matched by a Match host entry\n" in out
    assert sw.HINT_KNOWN_HOSTS + "\n" in out
    assert sw.HINT_CONFIG + "\n" in out
    assert "ssh-keygen -R <address>" in sw.HINT_KNOWN_HOSTS


def test_preview_malformed_marker_is_fixed_error(home):
    _setup(home, config=f"{BEGIN_MARKER}\nHost x\n".encode())
    before = _snapshot(home)
    code, out, err = _run(["preview"], home=home)
    assert code == 1
    assert out == ""
    assert err.startswith("ssh writer: ssh config: ostack-agent markers are unpaired")
    assert _snapshot(home) == before


# --------------------------------------------------------------------------
# 5. write
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "known_hosts, config",
    [
        (f"{A1} ssh-ed25519 {K9}\n", None),
        (f"@revoked {A1} ssh-ed25519 {K1}\n", None),
        (None, f"Host {A2}\n    User root\n"),
        (None, f"Match originalhost {V6}\n"),
    ],
)
def test_write_with_any_conflict_touches_nothing(home, known_hosts, config):
    _setup(
        home,
        known_hosts=None if known_hosts is None else known_hosts.encode(),
        config=None if config is None else config.encode(),
    )
    before = _snapshot(home)
    code, out, err = _run(["write"], home=home)
    assert code == 1
    assert out == ""
    assert err.endswith(sw.ERR_CONFLICT + "\n")
    assert "conflict: " in err
    assert _snapshot(home) == before


def test_write_known_hosts_conflict_suggests_manual_check(home):
    _setup(home, known_hosts=f"{A1} ssh-ed25519 {K9}\n".encode())
    _, _, err = _run(["write"], home=home)
    assert sw.HINT_KNOWN_HOSTS in err
    assert "never removes or replaces" in err


def test_write_of_the_fixtures_keeps_old_text_and_backs_up(home):
    old_kh = _fixture("known_hosts")
    old_cfg = _fixture("config")
    _setup(home, known_hosts=old_kh, config=old_cfg)
    code, out, err = _run(["write"], home=home)
    assert code == 0, err
    assert err == ""
    new_kh = _kh(home).read_bytes()
    assert new_kh == old_kh + f"{A2} ssh-ed25519 {K2}\n{V6} ssh-ed25519 {K3}\n".encode()
    new_cfg = _cfg(home).read_bytes()
    start = old_cfg.index(BEGIN_MARKER.encode())
    end = old_cfg.index(END_MARKER.encode()) + len(END_MARKER) + 1
    assert new_cfg == old_cfg[:start] + BLOCK + old_cfg[end:]
    assert (_ssh(home) / f"known_hosts.bak.{STAMP}").read_bytes() == old_kh
    assert (_ssh(home) / f"config.bak.{STAMP}").read_bytes() == old_cfg
    assert _mode(_ssh(home) / f"known_hosts.bak.{STAMP}") == 0o600
    assert _mode(_ssh(home) / f"config.bak.{STAMP}") == 0o600
    assert _mode(_kh(home)) == 0o600
    assert _mode(_cfg(home)) == 0o600
    assert out == (
        "ssh writer: updated ~/.ssh/known_hosts (2 key(s) added)\n"
        f"ssh writer: the previous file is kept as ~/.ssh/known_hosts.bak.{STAMP}\n"
        "ssh writer: updated ~/.ssh/config (managed block replaced)\n"
        f"ssh writer: the previous file is kept as ~/.ssh/config.bak.{STAMP}\n"
    )
    assert sorted(_tree(_ssh(home))) == sorted(
        ["config", "known_hosts", f"config.bak.{STAMP}", f"known_hosts.bak.{STAMP}"]
    )


def test_write_twice_is_idempotent(home):
    _setup(home, known_hosts=_fixture("known_hosts"), config=_fixture("config"))
    assert _run(["write"], home=home)[0] == 0
    tree = _tree(_ssh(home))
    before = _snapshot(home)
    code, out, err = _run(["write"], home=home, now=LATER)
    assert code == 0
    assert out == (
        "ssh writer: unchanged ~/.ssh/known_hosts\nssh writer: unchanged ~/.ssh/config\n"
    )
    assert err == ""
    assert _tree(_ssh(home)) == tree
    assert _snapshot(home) == before


def test_preview_after_write_reports_nothing_to_do(home):
    assert _run(["write"], home=home)[0] == 0
    code, out, _ = _run(["preview"], home=home)
    assert code == 0
    assert "0 key(s) to add, 3 already present, 0 conflict(s)" in out
    assert "managed block unchanged" in out


def test_only_one_file_changes(home):
    _setup(home, known_hosts=_fixture("known_hosts"))
    assert _run(["write"], home=home)[0] == 0
    # A new node: known_hosts and config both change; no new key => only config.
    os.utime(_kh(home), (1_000_000_000, 1_000_000_000))
    kh_before = os.lstat(_kh(home)).st_mtime_ns
    _cfg(home).write_bytes(b"Host bastion\n    User operator\n")
    code, out, _ = _run(["write"], home=home, now=LATER)
    assert code == 0
    assert out.startswith("ssh writer: unchanged ~/.ssh/known_hosts\n")
    assert "updated ~/.ssh/config (managed block new)" in out
    assert os.lstat(_kh(home)).st_mtime_ns == kh_before
    assert _cfg(home).read_bytes() == b"Host bastion\n    User operator\n" + BLOCK


def test_hashed_and_non_utf8_lines_stay_byte_identical(home):
    old_kh = _fixture("known_hosts") + b"# caf\xe9 \xff\n"
    old_cfg = b"# \xfe comment\r\nHost bastion\n    User operator"  # no final newline
    _setup(home, known_hosts=old_kh, config=old_cfg)
    code, _, err = _run(["write"], home=home)
    assert code == 0, err
    assert _kh(home).read_bytes().startswith(old_kh)
    assert _cfg(home).read_bytes() == old_cfg + b"\n" + BLOCK


def test_warnings_are_printed_after_a_write(home):
    _setup(home, config=b"Include conf.d/*\n")
    code, out, err = _run(["write"], home=home)
    assert code == 0
    assert "updated ~/.ssh/config" in out
    assert err == f"warning: ~/.ssh/config line 1: {WARN_INCLUDE}\n"


def test_failure_on_first_file_changes_nothing(monkeypatch, home):
    _setup(home, known_hosts=_fixture("known_hosts"), config=_fixture("config"))

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(sw.os, "replace", fail)
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_WRITE_FIRST["known_hosts"] + "\n")
    assert _kh(home).read_bytes() == _fixture("known_hosts")
    assert _cfg(home).read_bytes() == _fixture("config")
    assert not [n for n in _tree(_ssh(home)) if ".tmp." in n]


@pytest.mark.parametrize("name", ["known_hosts", "config"])
def test_backup_is_removed_when_replace_fails(monkeypatch, home, name):
    _setup(home, known_hosts=_fixture("known_hosts"), config=_fixture("config"))
    real = os.replace

    def replace(src, dst, **kwargs):
        if dst == name:
            raise OSError("disk full")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(sw.os, "replace", replace)
    code, _, _ = _run(["write"], home=home)
    assert code == 1
    names = _tree(_ssh(home))
    assert f"{name}.bak.{STAMP}" not in names
    assert not [n for n in names if ".tmp." in n]
    assert (_ssh(home) / name).read_bytes() == _fixture(name)


def test_failure_on_second_file_names_the_first(monkeypatch, home):
    _setup(home, known_hosts=_fixture("known_hosts"), config=_fixture("config"))
    real = os.replace

    def replace(src, dst, **kwargs):
        if dst == "config":
            raise OSError("disk full")
        return real(src, dst, **kwargs)

    monkeypatch.setattr(sw.os, "replace", replace)
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_PARTIAL + "\n")
    assert "known_hosts was already updated" in sw.ERR_PARTIAL
    assert _kh(home).read_bytes() != _fixture("known_hosts")
    assert _cfg(home).read_bytes() == _fixture("config")
    assert not [n for n in _tree(_ssh(home)) if ".tmp." in n]


def test_failure_on_config_when_known_hosts_unchanged(monkeypatch, home):
    _setup(home, known_hosts=f"{A1} ssh-ed25519 {K1}\n".encode())

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(sw.os, "replace", fail)
    code, out, err = _run(["write"], f"{A1} ssh-ed25519 {K1}\n".encode(), home)
    assert (code, out, err) == (1, "", sw.ERR_WRITE_FIRST["config"] + "\n")


def test_existing_backup_name_stops_before_replacing(home):
    _setup(home, known_hosts=_fixture("known_hosts"))
    (_ssh(home) / f"known_hosts.bak.{STAMP}").write_bytes(b"older backup")
    code, _, err = _run(["write"], home=home)
    assert (code, err) == (1, sw.ERR_WRITE_FIRST["known_hosts"] + "\n")
    assert _kh(home).read_bytes() == _fixture("known_hosts")
    assert (_ssh(home) / f"known_hosts.bak.{STAMP}").read_bytes() == b"older backup"
    assert not _cfg(home).exists()


def test_backup_symlink_is_not_followed(home, tmp_path):
    _setup(home, known_hosts=_fixture("known_hosts"))
    target = tmp_path / "planted"
    os.symlink(str(target), str(_ssh(home) / f"known_hosts.bak.{STAMP}"))
    code, _, err = _run(["write"], home=home)
    assert (code, err) == (1, sw.ERR_WRITE_FIRST["known_hosts"] + "\n")
    assert not target.exists()
    assert _kh(home).read_bytes() == _fixture("known_hosts")


def test_partial_backup_is_removed(monkeypatch, home):
    _setup(home, known_hosts=_fixture("known_hosts"))

    def fail(fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(sw.os, "fsync", fail)
    code, _, err = _run(["write"], home=home)
    assert (code, err) == (1, sw.ERR_WRITE_FIRST["known_hosts"] + "\n")
    assert _tree(_ssh(home)) == ["known_hosts"]


def test_create_ssh_dir_failure_is_fixed(monkeypatch, home):
    def fail(*args, **kwargs):
        raise PermissionError("no")

    monkeypatch.setattr(sw.os, "mkdir", fail)
    code, out, err = _run(["write"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_CREATE_DIR + "\n")


def test_temp_file_is_exclusive_and_not_followed(monkeypatch, home):
    calls = []
    real = os.open

    def recording(path, flags, *args, **kwargs):
        calls.append((path, flags))
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(sw.os, "open", recording)
    assert _run(["write"], home=home)[0] == 0
    created = [(p, f) for p, f in calls if isinstance(p, str) and ".tmp." in p]
    assert len(created) == 2
    for _, flags in created:
        assert flags & os.O_CREAT and flags & os.O_EXCL and flags & os.O_NOFOLLOW


# --------------------------------------------------------------------------
# 5b. check (R4-5c)
# --------------------------------------------------------------------------


def test_check_without_ssh_dir_is_differs_and_creates_nothing(home):
    before = _snapshot(home)
    code, out, err = _run(["check"], home=home)
    assert (code, out, err) == (0, "differs\n", "")
    assert _snapshot(home) == before
    assert not _ssh(home).exists()


def test_check_old_block_is_differs_then_write_upgrades_it(home):
    """R4-9: a block written before ``UpdateHostKeys no`` is replaced once."""
    old_block = BLOCK.replace(b"    UpdateHostKeys no\n", b"")
    assert old_block != BLOCK
    head = b"Host bastion\n    User operator\n"
    tail = b"Host other-*\n    User someone\n"
    _setup(home, known_hosts=KEYS, config=head + old_block + tail)
    before = _snapshot(home)
    code, out, err = _run(["check"], home=home)
    assert (code, out, err) == (0, "differs\n", "")
    assert _snapshot(home) == before
    code, out, err = _run(["preview"], home=home)
    assert code == 0 and err == ""
    assert "~/.ssh/config: managed block replaced\n" in out
    code, out, err = _run(["write"], home=home)
    assert code == 0, err
    assert out == (
        "ssh writer: unchanged ~/.ssh/known_hosts\n"
        "ssh writer: updated ~/.ssh/config (managed block replaced)\n"
        f"ssh writer: the previous file is kept as ~/.ssh/config.bak.{STAMP}\n"
    )
    assert _kh(home).read_bytes() == KEYS
    assert _cfg(home).read_bytes() == head + BLOCK + tail
    code, out, err = _run(["check"], home=home, now=LATER)
    assert (code, out, err) == (0, "unchanged\n", "")


@pytest.mark.parametrize("missing", ["known_hosts", "config"])
def test_check_with_one_file_missing_is_differs(home, missing):
    assert _run(["write"], home=home)[0] == 0
    (_ssh(home) / missing).unlink()
    before = _snapshot(home)
    code, out, err = _run(["check"], home=home)
    assert (code, out, err) == (0, "differs\n", "")
    assert _snapshot(home) == before


def test_check_after_write_is_unchanged_and_touches_nothing(home):
    assert _run(["write"], home=home)[0] == 0
    for path in (_kh(home), _cfg(home), _ssh(home)):
        os.utime(path, (1_000_000_000, 1_000_000_000))
    inodes = [os.lstat(p).st_ino for p in (_kh(home), _cfg(home))]
    tree = _tree(_ssh(home))
    before = _snapshot(home)
    code, out, err = _run(["check"], home=home, now=LATER)
    assert (code, out, err) == (0, "unchanged\n", "")
    assert _snapshot(home) == before
    assert _tree(_ssh(home)) == tree
    assert [os.lstat(p).st_ino for p in (_kh(home), _cfg(home))] == inodes
    assert not [n for n in tree if ".bak." in n]


@pytest.mark.parametrize(
    "known_hosts, config",
    [
        (None, None),
        (b"", b""),
        (b"x", None),
        ("fixture", "fixture"),
        ("fixture", None),
        (None, "fixture"),
        ("done", "fixture"),
        ("fixture", "done"),
        ("done", b"Host bastion\n    User operator\n"),
        ("done", "done"),
        ("done+", "done"),
        ("done", "done+"),
    ],
)
def test_check_unchanged_iff_write_prints_two_unchanged(home, known_hosts, config):
    """``check`` = ``unchanged`` exactly when ``write`` writes nothing."""
    ref = Path(home).parent / "ref"
    ref.mkdir()
    assert _run(["write"], home=str(ref))[0] == 0
    done = ref / ".ssh"

    def value(spec, name):
        if spec == "fixture":
            return _fixture(name)
        if spec == "done":
            return (done / name).read_bytes()
        if spec == "done+":
            return (done / name).read_bytes() + b"# extra\n"
        return spec

    _setup(home, known_hosts=value(known_hosts, "known_hosts"), config=value(config, "config"))
    before = _snapshot(home)
    code, word, err = _run(["check"], home=home)
    assert code == 0
    assert err == ""
    assert word in ("unchanged\n", "differs\n")
    assert _snapshot(home) == before
    code, out, err = _run(["write"], home=home, now=LATER)
    assert code == 0, err
    untouched = _snapshot(home) == before
    two_unchanged = out == (
        "ssh writer: unchanged ~/.ssh/known_hosts\nssh writer: unchanged ~/.ssh/config\n"
    )
    assert two_unchanged == untouched
    assert (word == "unchanged\n") == two_unchanged


def test_check_uses_the_same_plan_as_write(monkeypatch, home):
    calls = []
    real = sw._plan

    def recording(raw, dir_fd):
        calls.append(raw)
        return real(raw, dir_fd)

    monkeypatch.setattr(sw, "_plan", recording)
    assert _run(["check"], home=home)[0] == 0
    assert calls == [KEYS]


def test_check_ignores_warnings_on_stdout(home):
    _setup(home, config=b"Include conf.d/*\n")
    assert _run(["write"], home=home)[0] == 0
    code, out, err = _run(["check"], home=home, now=LATER)
    assert (code, out, err) == (0, "unchanged\n", "")


@pytest.mark.parametrize(
    "known_hosts, config",
    [
        (f"{A1} ssh-ed25519 {K9}\n", None),
        (f"@revoked {A1} ssh-ed25519 {K1}\n", None),
        (None, f"Host {A2} # {PLANTED}\n    User root\n"),
        (None, f"Match originalhost {V6}\n"),
    ],
)
def test_check_conflict_is_exit_1_without_a_word(home, known_hosts, config):
    _setup(
        home,
        known_hosts=None if known_hosts is None else known_hosts.encode(),
        config=None if config is None else config.encode(),
    )
    before = _snapshot(home)
    code, out, err = _run(["check"], home=home)
    assert code == 1
    assert out == ""
    assert "conflict: " in err
    assert err.endswith(sw.ERR_CONFLICT + "\n")
    assert PLANTED not in err
    assert _snapshot(home) == before
    _, _, write_err = _run(["write"], home=home)
    assert write_err == err


@pytest.mark.parametrize("mode", [0o720, 0o702, 0o777])
def test_check_unsafe_ssh_dir_is_refused(home, mode):
    _setup(home, known_hosts=b"", dir_mode=mode)
    before = _snapshot(home)
    code, out, err = _run(["check"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_SSH_DIR + "\n")
    assert _snapshot(home) == before


def test_check_symlinked_ssh_dir_is_refused(home, tmp_path):
    real = tmp_path / "real-ssh"
    real.mkdir(mode=0o700)
    os.symlink(str(real), str(_ssh(home)))
    code, out, err = _run(["check"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_SSH_DIR + "\n")
    assert _tree(real) == []


@pytest.mark.parametrize("name", ["known_hosts", "config"])
def test_check_symlinked_file_is_refused(home, tmp_path, name):
    target = tmp_path / "target"
    target.write_bytes(b"")
    _setup(home)
    os.symlink(str(target), str(_ssh(home) / name))
    code, out, err = _run(["check"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_FILE[name] + "\n")


@pytest.mark.parametrize(
    "data",
    [
        f"{PLANTED} ssh-ed25519 {K1}\n".encode(),
        f"{A1} ssh-ed25519 {PLANTED}\n".encode(),
        b"\xff" + PLANTED.encode(),
        b"",
    ],
)
def test_check_bad_input_is_fixed_and_not_echoed(home, data):
    code, out, err = _run(["check"], data, home)
    assert code == 1
    assert out == ""
    assert err.count("\n") == 1
    assert err.startswith("ssh writer: ")
    assert PLANTED not in err
    assert _tree(home) == []


def test_check_missing_home_is_fixed_error(tmp_path):
    code, out, err = _run(["check"], home=str(tmp_path / "absent"))
    assert (code, out, err) == (1, "", sw.ERR_HOME + "\n")


@pytest.mark.parametrize("argv", [["check", "x"], ["check", "--force"], ["Check"]])
def test_check_extra_arguments_are_usage_errors(home, argv):
    out = io.BytesIO()
    err = io.StringIO()
    code = sw.main(argv, stdin=_NoRead(), stdout=out, stderr=err, home=home)
    assert (code, out.getvalue(), err.getvalue()) == (2, b"", sw.ERR_USAGE + "\n")


def test_usage_names_all_three_commands():
    assert "preview|write|check" in sw.USAGE
    assert "preview|write|check" in sw.ERR_USAGE


# --------------------------------------------------------------------------
# 6. output errors and unexpected errors
# --------------------------------------------------------------------------


def test_stdout_error_is_exit_1(home):
    class Broken(io.RawIOBase):
        def write(self, data):
            raise BrokenPipeError(32, "Broken pipe")

    err = io.StringIO()
    code = sw.main(["preview"], stdin=io.BytesIO(KEYS), stdout=Broken(), stderr=err, home=home)
    assert code == 1
    assert err.getvalue() == sw.ERR_OUTPUT + "\n"


def test_unexpected_error_is_fixed(monkeypatch, home):
    def boom(*args, **kwargs):
        raise RuntimeError(PLANTED)

    monkeypatch.setattr(sw, "merge_known_hosts", boom)
    code, out, err = _run(["preview"], home=home)
    assert (code, out, err) == (1, "", sw.ERR_UNEXPECTED + "\n")


def test_messages_are_single_fixed_lines():
    messages = [value for name, value in vars(sw).items() if name.startswith("ERR_")]
    flat = []
    for value in messages:
        flat.extend(value.values() if isinstance(value, dict) else [value])
    assert len(flat) > 10
    for message in flat:
        assert "\n" not in message
        assert message.startswith("ssh writer: ")
        for word in ("password", "token", "secret", "/home/"):
            assert word not in message.lower()


CHILD = """
import io, sys
from ostack_agent import provider_token, ssh_writer
home, command, mode = sys.argv[1], sys.argv[2], sys.argv[3]
provider_token.passwd_home = lambda: home
if mode == "unexpected":
    def boom(*args, **kwargs):
        raise RuntimeError("PLANTED-SECRET-VALUE")
    ssh_writer.merge_known_hosts = boom
sys.exit(ssh_writer.main([command]))
"""


def _child(home, command, stdout, stderr=subprocess.PIPE, mode="normal"):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-c", CHILD, home, command, mode],
        input=KEYS,
        stdout=stdout,
        stderr=stderr,
        cwd=home,
        check=False,
        timeout=60,
    )


def _closed_pipe():
    read_end, write_end = os.pipe()
    os.close(read_end)  # every write gets EPIPE (Python ignores SIGPIPE)
    return write_end


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@pytest.mark.parametrize("command", ["preview", "write", "check"])
def test_real_process_full_stdout_exits_1(home, command):
    with open("/dev/full", "wb") as full:
        proc = _child(home, command, full)
    assert proc.returncode == 1
    assert proc.stderr.decode() == sw.ERR_OUTPUT + "\n"


@pytest.mark.parametrize("command", ["preview", "write", "check"])
def test_real_process_closed_stdout_exits_1(home, command):
    fd = _closed_pipe()
    try:
        proc = _child(home, command, fd)
    finally:
        os.close(fd)
    assert proc.returncode == 1
    assert proc.stderr.decode() == sw.ERR_OUTPUT + "\n"


def test_real_process_closed_stdout_and_stderr_exits_1(home):
    out, err = _closed_pipe(), _closed_pipe()
    try:
        proc = _child(home, "preview", out, err)
    finally:
        os.close(out)
        os.close(err)
    assert proc.returncode == 1


def test_real_process_unexpected_error_has_no_traceback(home):
    proc = _child(home, "preview", subprocess.PIPE, mode="unexpected")
    assert proc.returncode == 1
    assert proc.stdout == b""
    assert proc.stderr.decode() == sw.ERR_UNEXPECTED + "\n"


def test_real_process_write_then_preview(home):
    proc = _child(home, "write", subprocess.PIPE)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == b""
    assert _cfg(home).read_bytes() == BLOCK
    again = _child(home, "write", subprocess.PIPE)
    assert again.stdout.decode() == (
        "ssh writer: unchanged ~/.ssh/known_hosts\nssh writer: unchanged ~/.ssh/config\n"
    )


def test_run_as_module_usage_error(tmp_path):
    proc = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-m", "ostack_agent.ssh_writer", "bogus", PLANTED],
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 2
    assert proc.stdout == b""
    assert proc.stderr.decode() == sw.ERR_USAGE + "\n"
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
        "os",
        "stat",
        "sys",
        "datetime",
        "typing",
        "ostack_agent",
        "ostack_agent.ssh_trust",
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
        "keyscan",
        "shell=",
    ):
        assert word not in text, word
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert not node.attr.startswith(("exec", "spawn", "popen", "system", "fork")), node.attr
        if isinstance(node, ast.Name):
            assert node.id not in ("print", "open", "eval", "exec"), node.id


def test_module_does_not_import_agent_modules():
    for name in _imports(MODULE):
        for banned in ("agent", "tui", "providers", "agent_cli", "agent_app", "export"):
            assert not name.startswith(f"ostack_agent.{banned}"), name
    text = MODULE.read_text(encoding="utf-8")
    assert "from ostack_agent import provider_token\n" in text


READ_TOOL_PATHS = ["cli.py", "readonly.py", "normalize.py", "detect.py", "api", "platform"]


def test_read_tool_modules_do_not_import_the_writer():
    files = []
    for rel in READ_TOOL_PATHS:
        path = PKG / rel
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    assert len(files) > len(READ_TOOL_PATHS)
    for path in files:
        assert "ssh_writer" not in path.read_text(encoding="utf-8"), path


def test_only_this_module_mentions_the_writer_in_the_package():
    importers = [
        path.relative_to(PKG).as_posix()
        for path in PKG.rglob("*.py")
        if path.name != "ssh_writer.py" and "ssh_writer" in path.read_text(encoding="utf-8")
    ]
    assert importers == []
