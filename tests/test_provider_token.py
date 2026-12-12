"""Tests for the provider token store (M5.2 item 13a).

Every test uses a temporary home (``tmp_path``); ``tests/conftest.py`` makes
the passwd home lookup fail hard, so the real ``~/.config`` is never used.
The tokens here are fake values of the allowed form.
"""

import ast
import os
import pwd
import stat
import tempfile
from pathlib import Path

import pytest

from ostack_agent import provider_token as pt
from ostack_agent.provider_token import TokenError

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
MODULE = PKG / "provider_token.py"

TOKEN = "fake-token_0123456789.ABC~+/="  # noqa: S105 - fake value
OTHER = "another-fake-token-0123456789"

ALL_ERRORS = (
    pt.ERR_INVALID,
    pt.ERR_HOME,
    pt.ERR_DIR,
    pt.ERR_TARGET,
    pt.ERR_WRITE,
    pt.ERR_READ,
    pt.ERR_REMOVE,
)


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    return str(h)


@pytest.fixture
def umask_022():
    old = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(old)


def _app(home):
    return Path(home) / ".config" / "ostack-agent"


def _file(home):
    return _app(home) / "provider-token"


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def _tree(root):
    return sorted(str(p.relative_to(root)) for p in Path(root).rglob("*"))


# --------------------------------------------------------------------------
# 1. fixed path, home from passwd
# --------------------------------------------------------------------------


def test_token_path_is_fixed(home):
    assert pt.token_path(home) == os.path.join(home, ".config", "ostack-agent", "provider-token")
    assert pt.DISPLAY_PATH == "~/.config/ostack-agent/provider-token"


def test_default_home_comes_from_passwd_not_env(monkeypatch, tmp_path):
    monkeypatch.undo()  # drop the conftest guard: only the lookup is tested
    monkeypatch.setenv("HOME", str(tmp_path / "env-home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    expected = pwd.getpwuid(os.geteuid()).pw_dir
    assert pt._passwd_home() == expected
    assert pt.token_path() == os.path.join(expected, ".config", "ostack-agent", "provider-token")


def test_source_never_reads_home_or_xdg_from_env():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    docstrings = {
        id(n.body[0].value)
        for n in ast.walk(tree)
        if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))
        and n.body
        and isinstance(n.body[0], ast.Expr)
        and isinstance(n.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if id(node) in docstrings:
            continue
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("environ", "getenv", "expanduser", "home"), node.attr
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert "XDG_CONFIG_HOME" not in node.value and "$HOME" not in node.value


def test_injected_passwd_home_is_used(monkeypatch, home):
    monkeypatch.setattr(pt, "passwd_home", lambda: home)
    pt.save_token(TOKEN)
    assert pt.load_token() == TOKEN
    assert _file(home).read_text() == TOKEN + "\n"


@pytest.mark.parametrize("exc", [KeyError("uid"), OSError("passwd")])
def test_passwd_lookup_failure_is_token_error(monkeypatch, exc):
    def fail():
        raise exc

    monkeypatch.setattr(pt, "passwd_home", fail)
    for call in (lambda: pt.save_token(TOKEN), pt.load_token, pt.remove_token):
        with pytest.raises(TokenError) as info:
            call()
        assert str(info.value) == pt.ERR_HOME


@pytest.mark.parametrize("bad", ["relative/home", "", "/x\x00y", 42])
def test_bad_home_is_token_error(bad):
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, bad)
    assert str(info.value) == pt.ERR_HOME
    with pytest.raises(TokenError):
        pt.load_token(bad)


def test_missing_home_is_token_error(tmp_path):
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, str(tmp_path / "missing"))
    assert str(info.value) == pt.ERR_HOME
    assert not (tmp_path / "missing").exists()


# --------------------------------------------------------------------------
# 2. validation first
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token",
    [
        "a" * 20,
        "A" * 1024,
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._~+/=-",
        TOKEN,
    ],
)
def test_valid_tokens(token, home):
    assert pt.valid_token(token)
    pt.save_token(token, home)
    assert pt.load_token(home) == token


@pytest.mark.parametrize(
    "token",
    [
        "",
        "a" * 19,
        "a" * 1025,
        "fake token with spaces 0123",
        "fake-token-0123456789\n",
        "fake-token-\n0123456789",
        "fake-token-0123456789\r",
        "fake-token-0123456789\t",
        "fake-token-0123456789\x00",
        "fake-token-0123456789\x1b",
        "fake-token-0123456789\x7f",
        "fake-token-0123456789:x",
        "fake-token-0123456789;x",
        "fake-token-0123456789$x",
        "fake-token-0123456789é",
        "fake-token-0123456789 ",
        None,
        b"fake-token-0123456789",
        12345678901234567890,
    ],
)
def test_invalid_token_creates_nothing(token, home):
    assert not pt.valid_token(token)
    with pytest.raises(TokenError) as info:
        pt.save_token(token, home)
    assert str(info.value) == pt.ERR_INVALID
    assert _tree(home) == []


def test_invalid_message_never_holds_the_token(home):
    secret = "planted-secret-value 0123456789"  # noqa: S105 - fake value
    with pytest.raises(TokenError) as info:
        pt.save_token(secret, home)
    assert "planted-secret-value" not in str(info.value)


def test_error_messages_are_fixed_and_hold_no_full_path():
    for message in ALL_ERRORS:
        assert message.startswith("provider token: ")
        assert "/home" not in message and "/root" not in message
    assert len(set(ALL_ERRORS)) == len(ALL_ERRORS)


# --------------------------------------------------------------------------
# 3. directories
# --------------------------------------------------------------------------


def test_creates_both_directories_0700(home, umask_022):
    pt.save_token(TOKEN, home)
    assert _mode(Path(home) / ".config") == 0o700
    assert _mode(_app(home)) == 0o700


def test_directories_0700_even_with_restrictive_umask(home):
    old = os.umask(0o077)
    try:
        pt.save_token(TOKEN, home)
    finally:
        os.umask(old)
    assert _mode(Path(home) / ".config") == 0o700
    assert _mode(_app(home)) == 0o700
    assert _mode(_file(home)) == 0o600


def test_existing_config_dir_is_left_alone(home):
    cfg = Path(home) / ".config"
    cfg.mkdir(mode=0o755)
    os.chmod(cfg, 0o755)  # noqa: S103 - an existing ~/.config is left alone
    pt.save_token(TOKEN, home)
    assert _mode(cfg) == 0o755
    assert _mode(_app(home)) == 0o700


def test_existing_safe_app_dir_is_used(home):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    pt.save_token(TOKEN, home)
    assert _file(home).read_text() == TOKEN + "\n"


def test_app_dir_symlink_refused(home, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (Path(home) / ".config").mkdir()
    _app(home).symlink_to(elsewhere)
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_DIR
    assert list(elsewhere.iterdir()) == []
    assert _app(home).is_symlink()


def test_app_dir_dangling_symlink_refused(home, tmp_path):
    (Path(home) / ".config").mkdir()
    _app(home).symlink_to(tmp_path / "nowhere")
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) in (pt.ERR_DIR, pt.ERR_WRITE)
    assert not (tmp_path / "nowhere").exists()


def test_app_dir_not_a_directory_refused(home):
    (Path(home) / ".config").mkdir()
    _app(home).write_text("x")
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_DIR
    assert _app(home).read_text() == "x"


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o720, 0o702, 0o777])
def test_app_dir_writable_by_others_refused(home, mode):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), mode)
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_DIR
    assert list(_app(home).iterdir()) == []
    assert _mode(_app(home)) == mode


def test_app_dir_owned_by_other_uid_refused(monkeypatch, home):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    real = os.geteuid()
    monkeypatch.setattr(pt.os, "geteuid", lambda: real + 1)
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_DIR
    assert list(_app(home).iterdir()) == []


def test_config_not_a_directory_is_an_error(home):
    (Path(home) / ".config").write_text("x")
    with pytest.raises(TokenError):
        pt.save_token(TOKEN, home)
    assert (Path(home) / ".config").read_text() == "x"


# --------------------------------------------------------------------------
# 4. atomic write
# --------------------------------------------------------------------------


def test_final_file_is_regular_0600_with_newline(home, umask_022):
    pt.save_token(TOKEN, home)
    st = os.lstat(_file(home))
    assert stat.S_ISREG(st.st_mode)
    assert stat.S_IMODE(st.st_mode) == 0o600
    assert st.st_uid == os.geteuid()
    assert _file(home).read_bytes() == (TOKEN + "\n").encode()
    assert sorted(os.listdir(_app(home))) == ["provider-token"]


def test_overwrite_replaces_atomically(home):
    pt.save_token(TOKEN, home)
    before = os.lstat(_file(home)).st_ino
    pt.save_token(OTHER, home)
    assert pt.load_token(home) == OTHER
    assert os.lstat(_file(home)).st_ino != before  # a new file, renamed in place
    assert sorted(os.listdir(_app(home))) == ["provider-token"]


def test_existing_wide_mode_file_is_replaced_with_0600(home):
    _app(home).mkdir(parents=True, mode=0o700)
    os.chmod(_app(home), 0o700)
    _file(home).write_text("old")
    os.chmod(_file(home), 0o644)
    pt.save_token(TOKEN, home)
    assert _mode(_file(home)) == 0o600


def test_uses_mkstemp_in_the_same_directory(monkeypatch, home):
    seen = []
    real = tempfile.mkstemp

    def spy(*args, **kwargs):
        fd, path = real(*args, **kwargs)
        seen.append((os.stat(kwargs["dir"]), os.fstat(fd), os.path.dirname(path)))
        return fd, path

    monkeypatch.setattr(pt.tempfile, "mkstemp", spy)
    pt.save_token(TOKEN, home)
    assert len(seen) == 1
    dir_st, st, parent = seen[0]
    app_st = os.stat(_app(home))
    assert (dir_st.st_dev, dir_st.st_ino) == (app_st.st_dev, app_st.st_ino)
    assert stat.S_IMODE(st.st_mode) == 0o600
    assert parent.startswith("/proc/self/fd/")


def _fail_on(monkeypatch, name):
    real = getattr(os, name)

    def fail(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(pt.os, name, fail)
    return real


@pytest.mark.parametrize("name", ["write", "fsync", "replace", "fchmod"])
def test_failure_removes_the_temp_file(monkeypatch, home, name):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    # The directory exists already, so fchmod here is the temp file's.
    _fail_on(monkeypatch, name)
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_WRITE
    assert os.listdir(_app(home)) == []


def test_failure_keeps_the_old_token(monkeypatch, home):
    pt.save_token(TOKEN, home)
    _fail_on(monkeypatch, "replace")
    with pytest.raises(TokenError):
        pt.save_token(OTHER, home)
    monkeypatch.undo()
    assert _file(home).read_text() == TOKEN + "\n"
    assert sorted(os.listdir(_app(home))) == ["provider-token"]


def test_mkstemp_failure_is_write_error(monkeypatch, home):
    def fail(*args, **kwargs):
        raise PermissionError(13, "denied")

    monkeypatch.setattr(pt.tempfile, "mkstemp", fail)
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_WRITE


def test_target_symlink_refused_and_unchanged(home, tmp_path):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    victim = tmp_path / "victim"
    victim.write_text("keep")
    _file(home).symlink_to(victim)
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_TARGET
    assert _file(home).is_symlink()
    assert os.readlink(_file(home)) == str(victim)
    assert victim.read_text() == "keep"
    assert sorted(os.listdir(_app(home))) == ["provider-token"]


def test_target_dangling_symlink_refused(home, tmp_path):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    _file(home).symlink_to(tmp_path / "nowhere")
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_TARGET
    assert not (tmp_path / "nowhere").exists()


def test_target_directory_refused(home):
    _file(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    with pytest.raises(TokenError) as info:
        pt.save_token(TOKEN, home)
    assert str(info.value) == pt.ERR_TARGET
    assert sorted(os.listdir(_app(home))) == ["provider-token"]


# --------------------------------------------------------------------------
# 5. load_token
# --------------------------------------------------------------------------


def test_load_missing_is_none(home):
    assert pt.load_token(home) is None
    (Path(home) / ".config").mkdir()
    assert pt.load_token(home) is None
    _app(home).mkdir(mode=0o700)
    assert pt.load_token(home) is None
    assert not _file(home).exists()


def _plant(home, data, mode=0o600):
    _app(home).mkdir(parents=True, exist_ok=True)
    os.chmod(_app(home), 0o700)
    _file(home).write_bytes(data)
    os.chmod(_file(home), mode)


def test_load_without_trailing_newline(home):
    _plant(home, TOKEN.encode())
    assert pt.load_token(home) == TOKEN


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        b"short\n",
        (TOKEN + "\n\n").encode(),
        (TOKEN + " \n").encode(),
        (TOKEN + "\r\n").encode(),
        b"planted-secret-value 0123456789\n",
        b"\xff" * 30,
        ("x" * 1025 + "\n").encode(),
        b"a" * 4097,
        b"a" * 100000,
    ],
)
def test_load_bad_content_is_fixed_error(home, data):
    _plant(home, data)
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_READ
    assert "planted-secret-value" not in str(info.value)


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660, 0o606, 0o610, 0o601])
def test_load_group_or_other_bits_refused(home, mode):
    _plant(home, (TOKEN + "\n").encode(), mode=mode)
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_READ


@pytest.mark.parametrize("mode", [0o400, 0o600, 0o700])
def test_load_owner_only_modes_accepted(home, mode):
    _plant(home, (TOKEN + "\n").encode(), mode=mode)
    assert pt.load_token(home) == TOKEN


def test_load_other_owner_refused(monkeypatch, home):
    pt.save_token(TOKEN, home)
    real_fstat = os.fstat

    class _St:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, name):
            if name == "st_uid":
                return self._st.st_uid + 1
            return getattr(self._st, name)

    def fstat(fd):
        st = real_fstat(fd)
        return _St(st) if stat.S_ISREG(st.st_mode) else st

    monkeypatch.setattr(pt.os, "fstat", fstat)
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_READ


def test_load_symlink_refused(home, tmp_path):
    victim = tmp_path / "victim"
    victim.write_text(TOKEN + "\n")
    os.chmod(victim, 0o600)
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    _file(home).symlink_to(victim)
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_READ


def test_load_fifo_refused_without_hanging(home):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    os.mkfifo(_file(home), 0o600)
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_READ


def test_load_directory_refused(home):
    _file(home).mkdir(parents=True)
    os.chmod(_app(home), 0o700)
    with pytest.raises(TokenError):
        pt.load_token(home)


def test_load_unsafe_app_dir_refused(home):
    pt.save_token(TOKEN, home)
    os.chmod(_app(home), 0o777)  # noqa: S103 - the unsafe directory under test
    try:
        with pytest.raises(TokenError) as info:
            pt.load_token(home)
        assert str(info.value) == pt.ERR_DIR
    finally:
        os.chmod(_app(home), 0o700)


def test_load_app_dir_symlink_refused(home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    pt.save_token(TOKEN, str(other))
    (Path(home) / ".config").mkdir()
    _app(home).symlink_to(_app(str(other)))
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_DIR


@pytest.mark.parametrize("exc", [RuntimeError("boom"), MemoryError(), ValueError("x")])
def test_load_never_raises_other_exceptions(monkeypatch, home, exc):
    pt.save_token(TOKEN, home)

    def fail(*args, **kwargs):
        raise exc

    monkeypatch.setattr(pt.os, "read", fail)
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_READ


def test_load_unreadable_file_is_fixed_error(monkeypatch, home):
    pt.save_token(TOKEN, home)

    def fail(*args, **kwargs):
        raise PermissionError(13, "denied")

    real_open = os.open

    def fake_open(path, flags, *args, **kwargs):
        if path == "provider-token":
            fail()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(pt.os, "open", fake_open)
    with pytest.raises(TokenError) as info:
        pt.load_token(home)
    assert str(info.value) == pt.ERR_READ


# --------------------------------------------------------------------------
# 6. remove_token
# --------------------------------------------------------------------------


def test_remove_existing(home):
    pt.save_token(TOKEN, home)
    assert pt.remove_token(home) is True
    assert not _file(home).exists()
    assert _app(home).is_dir()
    assert pt.remove_token(home) is False


def test_remove_missing(home):
    assert pt.remove_token(home) is False
    (Path(home) / ".config").mkdir()
    assert pt.remove_token(home) is False
    _app(home).mkdir()
    assert pt.remove_token(home) is False
    assert _tree(home) == [".config", ".config/ostack-agent"]


def test_remove_symlink_unlinks_only_the_link(home, tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("keep")
    _app(home).mkdir(parents=True)
    _file(home).symlink_to(victim)
    assert pt.remove_token(home) is True
    assert not os.path.lexists(_file(home))
    assert victim.read_text() == "keep"


def test_remove_dangling_symlink(home, tmp_path):
    _app(home).mkdir(parents=True)
    _file(home).symlink_to(tmp_path / "nowhere")
    assert pt.remove_token(home) is True
    assert not os.path.lexists(_file(home))


def test_remove_through_symlinked_app_dir_refused(home, tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    pt.save_token(TOKEN, str(other))
    (Path(home) / ".config").mkdir()
    _app(home).symlink_to(_app(str(other)))
    with pytest.raises(TokenError) as info:
        pt.remove_token(home)
    assert str(info.value) == pt.ERR_DIR
    assert _file(str(other)).exists()


def test_remove_directory_target_is_error(home):
    _file(home).mkdir(parents=True)
    with pytest.raises(TokenError) as info:
        pt.remove_token(home)
    assert str(info.value) == pt.ERR_REMOVE
    assert _file(home).is_dir()


# --------------------------------------------------------------------------
# 7. static checks: stdlib only, no process, not imported by tool modules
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


def test_module_imports_stdlib_only():
    for name in _imports(MODULE):
        assert name.split(".")[0] in ("os", "pwd", "re", "stat", "tempfile", "typing"), name


def test_module_runs_no_process():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert not node.attr.startswith(("exec", "spawn", "popen", "system", "fork")), node.attr
        if isinstance(node, ast.Name):
            assert node.id not in ("subprocess", "print", "open"), node.id


def test_only_agent_cli_and_agent_app_import_the_store():
    importers = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        text = path.read_text(encoding="utf-8")
        if rel != "provider_token.py" and "provider_token" in text:
            importers.append(rel)
    # agent_app: the claude-code path reads the stored token (M5.2 item 13b).
    # config_writer: shares the directory rules and the atomic write (R3-21b).
    # ssh_writer: shares only the passwd home lookup (R3-22b).
    # audit: shares only the passwd home lookup (M5.4 item 1a).
    # doctor: only load_token for the provider-cli login state (R4-4).
    # setup_token: only valid_token for the parsed token (M5.5 R4-a1).
    assert sorted(importers) == [
        "agent_app.py",
        "agent_cli.py",
        "audit.py",
        "config_writer.py",
        "doctor.py",
        "setup_token.py",
        "ssh_writer.py",
    ]


# --------------------------------------------------------------------------
# shared helpers used by the config.yaml writer (R3-21b)
# --------------------------------------------------------------------------


def test_open_app_dir_without_create_returns_none(home):
    assert pt.open_app_dir(home, create=False) is None
    assert _tree(home) == []


def test_open_app_dir_and_write_atomic_other_name(home):
    fd = pt.open_app_dir(home, create=True)
    try:
        pt.write_atomic(fd, "other.yaml", b"x: 1\n")
    finally:
        os.close(fd)
    assert (_app(home) / "other.yaml").read_bytes() == b"x: 1\n"
    assert _mode(_app(home) / "other.yaml") == 0o600
    assert _tree(_app(home)) == ["other.yaml"]


def test_open_app_dir_unsafe_is_refused(home):
    _app(home).mkdir(parents=True)
    os.chmod(_app(home), 0o777)  # noqa: S103 - unsafe on purpose
    with pytest.raises(TokenError) as info:
        pt.open_app_dir(home, create=True)
    assert str(info.value) == pt.ERR_DIR
