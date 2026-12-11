"""Tests for the audit log writer (M5.4 item 1a).

Every test passes a temporary ``home`` (``tmp_path``); ``tests/conftest.py``
makes the passwd home lookup fail hard, so the real ``~/.local/state`` is
never used. Identity sources (login uid, environment, euid, passwd lookup)
and the clock are injected. Secrets below are fake values.
"""

import ast
import json
import os
import re
import stat
from pathlib import Path

import pytest

from ostack_agent import audit
from ostack_agent.audit import AuditError, AuditLog

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
MODULE = PKG / "audit.py"

FIXED_TS = 1765281600.5  # 2025-12-09T12:00:00.500Z
NAMES = {1000: "stack", 1001: "ostack-agent", 4242: "Bad Name!"}

ALL_ERRORS = (
    audit.ERR_HOME,
    audit.ERR_DIR,
    audit.ERR_FILE,
    audit.ERR_WRITE,
    audit.ERR_ROTATE,
    audit.ERR_READ,
)

SECRETS = (
    "Hunter2-fake-pw",
    "gAAAAAfaketoken0123456789abcdefghijklmnopqrstuvwxyz",
    "rabbitfakepass",
    "OsPassFake99",
    "TokFake-abcdef",
)


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir(mode=0o700)
    return h


def make_log(home, **kwargs):
    defaults = dict(
        home=None if home is None else str(home),
        clock=lambda: FIXED_TS,
        loginuid_reader=lambda: "1000\n",
        environ={"SUDO_USER": "stack"},
        euid=lambda: 1001,
        name_lookup=NAMES.get,
    )
    defaults.update(kwargs)
    return AuditLog(**defaults)


def app_dir(home):
    return home / ".local" / "state" / "ostack-agent"


def log_path(home):
    return app_dir(home) / "audit.jsonl"


def records(path):
    return [json.loads(line) for line in path.read_bytes().decode("ascii").splitlines()]


# --------------------------------------------------------------------------
# location and permissions
# --------------------------------------------------------------------------


def test_location_and_modes_whatever_the_umask(home):
    old = os.umask(0)
    try:
        make_log(home).record_question("s1", "claude-code", "m", "hello")
    finally:
        os.umask(old)
    for path in (home / ".local", home / ".local" / "state", app_dir(home)):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, path
    assert stat.S_IMODE(log_path(home).stat().st_mode) == 0o600
    assert sorted(os.listdir(app_dir(home))) == ["audit.jsonl"]


def test_existing_parents_are_not_chmoded(home):
    (home / ".local").mkdir(mode=0o755)
    (home / ".local" / "state").mkdir(mode=0o755)
    # Distinct from 0700 so a chmod by the writer would show.
    os.chmod(home / ".local", 0o755)  # noqa: S103
    os.chmod(home / ".local" / "state", 0o755)  # noqa: S103
    make_log(home).record_question("s1", "p", "m", "q")
    assert stat.S_IMODE((home / ".local").stat().st_mode) == 0o755
    assert stat.S_IMODE((home / ".local" / "state").stat().st_mode) == 0o755
    assert log_path(home).is_file()


def test_existing_app_dir_and_file_are_reused(home):
    log = make_log(home)
    log.record_question("s1", "p", "m", "one")
    log.record_question("s1", "p", "m", "two")
    assert [r["question"] for r in records(log_path(home))] == ["one", "two"]


def _assert_fixed(err, expected):
    assert str(err.value) == expected
    assert "/" not in str(err.value).replace(audit.DISPLAY_PATH, "").replace(
        "~/.local/state/ostack-agent", ""
    )
    assert err.value.__cause__ is None


def test_app_dir_symlink_refused(home, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (home / ".local" / "state").mkdir(parents=True, mode=0o700)
    os.symlink(target, app_dir(home))
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_DIR)
    assert os.listdir(target) == []


def test_app_dir_not_a_directory_refused(home):
    (home / ".local" / "state").mkdir(parents=True, mode=0o700)
    app_dir(home).write_text("x")
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_DIR)


@pytest.mark.parametrize("mode", [0o720, 0o702, 0o777])
def test_app_dir_group_or_other_writable_refused(home, mode):
    app_dir(home).mkdir(parents=True, mode=0o700)
    os.chmod(app_dir(home), mode)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_DIR)
    assert not log_path(home).exists()


def test_app_dir_owned_by_another_user_refused(home, monkeypatch):
    app_dir(home).mkdir(parents=True, mode=0o700)
    real = os.geteuid()
    monkeypatch.setattr(audit.os, "geteuid", lambda: real + 1)
    with pytest.raises(AuditError) as err:
        make_log(home, euid=lambda: 1001).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_DIR)


def test_bad_home_is_a_fixed_error(tmp_path):
    for bad in ("relative/home", str(tmp_path / "missing"), str(tmp_path / "a\x00b")):
        with pytest.raises(AuditError) as err:
            make_log(bad).record_question("s", "p", "m", "q")
        _assert_fixed(err, audit.ERR_HOME)


def test_default_home_uses_passwd_lookup(home, monkeypatch):
    monkeypatch.setattr(audit.provider_token, "passwd_home", lambda: str(home))
    make_log(None).record_tool("s", ["detect"], 0, 0.1)
    assert log_path(home).is_file()


def test_passwd_lookup_failure_is_a_fixed_error(monkeypatch):
    def missing():
        raise KeyError(1)

    monkeypatch.setattr(audit.provider_token, "passwd_home", missing)
    with pytest.raises(AuditError) as err:
        make_log(None).record_tool("s", ["detect"], 0, 0.1)
    _assert_fixed(err, audit.ERR_HOME)


# --------------------------------------------------------------------------
# the log file
# --------------------------------------------------------------------------


def test_log_symlink_refused_and_target_untouched(home, tmp_path):
    app_dir(home).mkdir(parents=True, mode=0o700)
    target = tmp_path / "target"
    target.write_bytes(b"")
    os.symlink(target, log_path(home))
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_FILE)
    assert target.read_bytes() == b""


def test_dangling_log_symlink_refused(home, tmp_path):
    app_dir(home).mkdir(parents=True, mode=0o700)
    os.symlink(tmp_path / "nowhere", log_path(home))
    with pytest.raises(AuditError):
        make_log(home).record_question("s", "p", "m", "q")
    assert not (tmp_path / "nowhere").exists()


def test_log_fifo_refused_without_hanging(home):
    app_dir(home).mkdir(parents=True, mode=0o700)
    os.mkfifo(log_path(home), 0o600)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_FILE)


def test_log_directory_refused(home):
    log_path(home).mkdir(parents=True, mode=0o700)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    assert str(err.value) in ALL_ERRORS


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620, 0o666])
def test_log_with_group_or_other_bits_refused(home, mode):
    app_dir(home).mkdir(parents=True, mode=0o700)
    log_path(home).write_bytes(b"")
    os.chmod(log_path(home), mode)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_FILE)
    assert log_path(home).read_bytes() == b""


def test_log_owned_by_another_user_refused(home, monkeypatch):
    app_dir(home).mkdir(parents=True, mode=0o700)
    log_path(home).write_bytes(b"")
    os.chmod(log_path(home), 0o600)
    real = os.geteuid()
    calls = {"n": 0}

    def geteuid():
        # The directory check (first call) passes; the file check fails.
        calls["n"] += 1
        return real if calls["n"] == 1 else real + 1

    monkeypatch.setattr(audit.os, "geteuid", geteuid)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_FILE)
    assert log_path(home).read_bytes() == b""


def test_open_flags():
    for flag in ("O_WRONLY", "O_APPEND", "O_CREAT", "O_NOFOLLOW", "O_CLOEXEC"):
        assert audit._LOG_FLAGS & getattr(os, flag), flag
    assert not audit._LOG_FLAGS & os.O_TRUNC


def test_one_write_per_record_ending_in_newline(home, monkeypatch):
    real_write = os.write
    writes = []

    def write(fd, data):
        writes.append(bytes(data))
        return real_write(fd, data)

    monkeypatch.setattr(audit.os, "write", write)
    log = make_log(home)
    log.record_question("s", "p", "m", "line one\nline two")
    log.record_tool("s", ["info", "server", "x"], 0, 1.5)
    assert len(writes) == 2
    for data in writes:
        assert data.endswith(b"\n") and data.count(b"\n") == 1
        data.decode("ascii")
    assert log_path(home).read_bytes() == b"".join(writes)


def test_short_write_is_an_error(home, monkeypatch):
    monkeypatch.setattr(audit.os, "write", lambda fd, data: len(data) - 1)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_WRITE)


def test_write_oserror_is_a_fixed_error(home, monkeypatch):
    def boom(fd, data):
        raise OSError(28, "No space left on device", str(home))

    monkeypatch.setattr(audit.os, "write", boom)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_WRITE)
    assert str(home) not in str(err.value)


def test_mkdir_oserror_is_a_fixed_error(home, monkeypatch):
    def boom(*args, **kwargs):
        raise PermissionError(13, "Permission denied", str(home))

    monkeypatch.setattr(audit.os, "mkdir", boom)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_WRITE)


def test_unexpected_exception_becomes_audit_error(home, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError(str(home))

    monkeypatch.setattr(audit, "redact_text", boom)
    with pytest.raises(AuditError) as err:
        make_log(home).record_question("s", "p", "m", "q")
    _assert_fixed(err, audit.ERR_WRITE)


def test_all_messages_are_fixed_and_pathless():
    for message in ALL_ERRORS:
        assert message.startswith("audit: ")
        assert "/" not in message.replace(audit.DISPLAY_PATH, "").replace(
            "~/.local/state/ostack-agent", ""
        )


# --------------------------------------------------------------------------
# records
# --------------------------------------------------------------------------


def test_question_record_has_exactly_the_allowed_keys(home):
    make_log(home).record_question("sess-1", "claude-code", "sonnet", "why is vm1 in ERROR?")
    (rec,) = records(log_path(home))
    assert tuple(rec) == audit.QUESTION_KEYS
    assert rec == {
        "ts": "2025-12-09T12:00:00.500Z",
        "event": "question",
        "session": "sess-1",
        "operator": "stack",
        "sudo_user": "stack",
        "runtime_user": "ostack-agent",
        "provider": "claude-code",
        "model": "sonnet",
        "question": "why is vm1 in ERROR?",
        "credential": None,
    }


def test_tool_record_has_exactly_the_allowed_keys(home):
    make_log(home).record_tool("sess-1", ["info", "server", "vm1"], 1, 2.3456)
    (rec,) = records(log_path(home))
    assert tuple(rec) == audit.TOOL_KEYS
    assert rec["event"] == "tool"
    assert rec["argv"] == ["info", "server", "vm1"]
    assert rec["exit"] == 1
    assert rec["duration_ms"] == 2346
    assert not {"output", "stdout", "stderr", "result"} & set(rec)


def test_record_tool_signature_has_no_output_parameter():
    import inspect

    params = list(inspect.signature(AuditLog.record_tool).parameters)
    assert params == ["self", "session_id", "argv", "exit_code", "duration_s"]
    params = list(inspect.signature(AuditLog.record_question).parameters)
    assert params == ["self", "session_id", "provider", "model", "question", "credential"]


@pytest.mark.parametrize(
    "exit_code, duration, want_exit, want_ms",
    [
        (0, 0, 0, 0),
        (True, 1.0, None, 1000),
        ("0", -1, None, None),
        (None, float("nan"), None, None),
        (2, "3", 2, None),
        (2**31 - 1, 0, 2**31 - 1, 0),
        (-(2**31), 0, -(2**31), 0),
        (2**31, 0, None, 0),
        (-(2**31) - 1, 0, None, 0),
        (10**40, 0, None, 0),
    ],
)
def test_tool_values_are_typed(home, exit_code, duration, want_exit, want_ms):
    make_log(home).record_tool("s", ["detect"], exit_code, duration)
    (rec,) = records(log_path(home))
    assert rec["exit"] == want_exit
    assert rec["duration_ms"] == want_ms


def test_huge_exit_code_is_null_not_a_write_error(home):
    make_log(home).record_tool("s", ["detect"], 2**64, 0)
    (rec,) = records(log_path(home))
    assert rec["exit"] is None


def test_new_session_id_is_random_hex():
    ids = {audit.new_session_id() for _ in range(50)}
    assert len(ids) == 50
    for sid in ids:
        assert re.fullmatch(r"[0-9a-f]{16}", sid)


def test_audit_session_writes_both_records_with_one_id(home):
    session = audit.AuditSession(make_log(home), "openai-compat")
    session.question("m1", "q?")
    session.tool(["ostack", "detect"], 0, 0.25)
    q, t = records(log_path(home))
    assert q["session"] == t["session"] == session.session_id
    assert q["provider"] == "openai-compat"
    assert q["model"] == "m1"
    assert t["argv"] == ["ostack", "detect"]
    assert t["duration_ms"] == 250


def test_audit_session_keeps_a_given_id(home):
    session = audit.AuditSession(make_log(home), "p", session_id="fixed-id")
    session.question("m", "q")
    (rec,) = records(log_path(home))
    assert rec["session"] == "fixed-id"


def test_non_string_values_become_null(home):
    log = make_log(home)
    log.record_question(None, 1, object(), b"bytes")
    log.record_tool(7, "not-a-list", 0, 1)
    q, t = records(log_path(home))
    assert q["session"] is None and q["provider"] is None and q["model"] is None
    assert q["question"] is None
    assert t["session"] is None and t["argv"] == []


def test_bad_clock_gives_null_ts(home):
    make_log(home, clock=lambda: "later").record_question("s", "p", "m", "q")
    assert records(log_path(home))[0]["ts"] is None


# --------------------------------------------------------------------------
# redaction and truncation
# --------------------------------------------------------------------------


def test_secrets_never_reach_the_file(home):
    question = (
        f"login fails with password={SECRETS[0]} and token {SECRETS[1]} "
        f"transport_url=rabbit://guest:{SECRETS[2]}@ctl.example.invalid:5672/ "
        f"--os-password {SECRETS[3]}"
    )
    argv = [
        "os",
        "server",
        "list",
        "--os-password",
        SECRETS[3],
        f"--os-token={SECRETS[4]}",
        f"password={SECRETS[0]}",
        f"transport_url=rabbit://guest:{SECRETS[2]}@ctl.example.invalid:5672/",
        SECRETS[1],
    ]
    log = make_log(home)
    log.record_question("s", "p", "m", question)
    log.record_tool("s", argv, 0, 0.5)
    data = log_path(home).read_bytes()
    for secret in SECRETS:
        assert secret.encode() not in data, secret
    q, t = records(log_path(home))
    assert "password=***" in q["question"]
    assert t["argv"][:5] == ["os", "server", "list", "--os-password", "***"]


def test_question_is_cut_with_a_marker(home):
    make_log(home).record_question("s", "p", "m", "a" * 5000)
    (rec,) = records(log_path(home))
    assert len(rec["question"]) == audit.MAX_QUESTION_CHARS
    assert rec["question"].endswith(audit.TRUNCATED)


def test_secret_beyond_the_cut_is_redacted_first(home):
    question = "x" * 1990 + f" password={SECRETS[0]}"
    make_log(home).record_question("s", "p", "m", question)
    assert SECRETS[0][:5].encode() not in log_path(home).read_bytes()


def test_argv_is_cut_to_32_items_of_200_chars(home):
    argv = ["logs", "y" * 500] + [f"a{i}" for i in range(100)]
    make_log(home).record_tool("s", argv, 0, 1)
    (rec,) = records(log_path(home))
    assert len(rec["argv"]) == audit.MAX_ARGV_ITEMS
    assert all(len(item) <= audit.MAX_ARG_CHARS for item in rec["argv"])
    assert rec["argv"][1].endswith(audit.TRUNCATED)
    assert rec["argv"][-1].startswith(audit.TRUNCATED)
    assert rec["argv"][-1] == f"{audit.TRUNCATED} 71 more"


def test_long_labels_are_cut(home):
    make_log(home).record_question("s" * 500, "p" * 500, "m" * 500, "q")
    (rec,) = records(log_path(home))
    for key in ("session", "provider", "model"):
        assert len(rec[key]) == audit.MAX_LABEL_CHARS


@pytest.mark.parametrize("char", ["\U0001f600", "é", "\x01"])
def test_record_never_exceeds_8_kib(home, char):
    log = make_log(home)
    log.record_question("s" * 500, "p" * 500, "m" * 500, char * 5000)
    log.record_tool("s" * 500, [char * 500] * 100, 0, 1)
    for line in log_path(home).read_bytes().splitlines(keepends=True):
        assert len(line) <= audit.MAX_RECORD_BYTES
        json.loads(line)


# --------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw, want",
    [
        ("1000\n", "stack"),
        ("1000", "stack"),
        ("4294967295\n", None),
        ("4294967296", None),
        ("", None),
        (None, None),
        ("-1", None),
        ("12ab", None),
        ("99999999999", None),
        ("7777", "uid:7777"),
        ("4242", "uid:4242"),
    ],
)
def test_operator_from_loginuid(home, raw, want):
    make_log(home, loginuid_reader=lambda: raw).record_question("s", "p", "m", "q")
    assert records(log_path(home))[0]["operator"] == want


def test_loginuid_reader_failure_is_null(home):
    def boom():
        raise OSError("no proc")

    make_log(home, loginuid_reader=boom).record_question("s", "p", "m", "q")
    assert records(log_path(home))[0]["operator"] is None


@pytest.mark.parametrize(
    "env, want",
    [
        ({"SUDO_USER": "stack"}, "stack"),
        ({"SUDO_USER": "svc_ops-1"}, "svc_ops-1"),
        ({"SUDO_USER": "host$"}, "host$"),
        ({}, None),
        ({"SUDO_USER": ""}, None),
        ({"SUDO_USER": "Root"}, None),
        ({"SUDO_USER": "a b"}, None),
        ({"SUDO_USER": "x" * 40}, None),
        ({"SUDO_USER": 'evil\n{"event":"tool"}'}, None),
        ({"SUDO_USER": "password=Hunter2"}, None),
    ],
)
def test_sudo_user_only_when_strict(home, env, want):
    make_log(home, environ=env).record_question("s", "p", "m", "q")
    data = log_path(home).read_bytes()
    assert records(log_path(home))[0]["sudo_user"] == want
    if want is None and env.get("SUDO_USER"):
        assert env["SUDO_USER"].encode() not in data


def test_runtime_user_from_euid(home):
    make_log(home, euid=lambda: 9999).record_question("s", "p", "m", "q")
    assert records(log_path(home))[0]["runtime_user"] == "uid:9999"


def test_lookup_failure_falls_back_to_uid(home):
    def lookup(uid):
        raise KeyError(uid)

    make_log(home, name_lookup=lookup).record_question("s", "p", "m", "q")
    rec = records(log_path(home))[0]
    assert rec["operator"] == "uid:1000" and rec["runtime_user"] == "uid:1001"


def test_default_identity_sources_run(home):
    log = AuditLog(home=str(home), clock=lambda: FIXED_TS, environ={})
    log.record_question("s", "p", "m", "q")
    rec = records(log_path(home))[0]
    assert rec["runtime_user"] is not None
    assert rec["operator"] is None or re.fullmatch(r"[a-z_][a-z0-9_-]*\$?|uid:\d+", rec["operator"])


def test_parse_and_read_loginuid_helpers():
    assert audit.parse_loginuid(" 0\n") == 0
    assert audit.parse_loginuid("4294967294") == 4294967294
    raw = audit.read_loginuid()
    assert raw is None or isinstance(raw, str)


# --------------------------------------------------------------------------
# rotation
# --------------------------------------------------------------------------


def test_rotation_keeps_three_backups(home):
    log = make_log(home)
    one = len(log.question_record("s", "p", "m", "q00"))
    log.max_bytes = one * 2  # two records per file
    for i in range(12):
        log.record_question("s", "p", "m", f"q{i:02d}")
    names = sorted(os.listdir(app_dir(home)))
    assert names == ["audit.jsonl", "audit.jsonl.1", "audit.jsonl.2", "audit.jsonl.3"]
    base = log_path(home)
    got = {name: [r["question"] for r in records(app_dir(home) / name)] for name in names}
    assert got["audit.jsonl"] == ["q10", "q11"]
    assert got["audit.jsonl.1"] == ["q08", "q09"]
    assert got["audit.jsonl.2"] == ["q06", "q07"]
    assert got["audit.jsonl.3"] == ["q04", "q05"]
    for name in names:
        assert stat.S_IMODE((app_dir(home) / name).stat().st_mode) == 0o600
    assert base.stat().st_size <= log.max_bytes


def test_rotation_uses_dir_fd_renames(home, monkeypatch):
    real_rename = os.rename
    calls = []

    def rename(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        calls.append((src, dst, src_dir_fd is not None, dst_dir_fd is not None))
        return real_rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(audit.os, "rename", rename)
    log = make_log(home, max_bytes=10)
    log.record_question("s", "p", "m", "first")
    assert calls == []  # an empty file never rotates
    log.record_question("s", "p", "m", "second")
    assert calls[-1] == ("audit.jsonl", "audit.jsonl.1", True, True)
    assert all(c[2] and c[3] for c in calls)
    assert all("/" not in c[0] and "/" not in c[1] for c in calls)


def test_rotation_failure_is_a_fixed_error(home, monkeypatch):
    log = make_log(home, max_bytes=10)
    log.record_question("s", "p", "m", "first")

    def boom(*args, **kwargs):
        raise OSError(16, "busy", str(home))

    monkeypatch.setattr(audit.os, "rename", boom)
    with pytest.raises(AuditError) as err:
        log.record_question("s", "p", "m", "second")
    _assert_fixed(err, audit.ERR_ROTATE)


def test_default_max_bytes():
    assert audit.MAX_BYTES == 5 * 1024 * 1024
    assert audit.BACKUPS == 3
    assert AuditLog(home="/nonexistent").max_bytes == audit.MAX_BYTES


# --------------------------------------------------------------------------
# imports and isolation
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


def test_module_imports_only_stdlib_redact_and_token_home():
    for name in _imports(MODULE):
        top = name.split(".")[0]
        assert top in (
            "collections",
            "datetime",
            "fcntl",
            "json",
            "os",
            "pwd",
            "re",
            "secrets",
            "stat",
            "time",
            "typing",
            "ostack_agent",
        ), name
        if top == "ostack_agent":
            assert name in (
                "ostack_agent",
                "ostack_agent.provider_token",
                "ostack_agent.output",
                "ostack_agent.output.one_line",
                "ostack_agent.redact",
                "ostack_agent.redact.REDACTED",
                "ostack_agent.redact.redact_text",
            ), name


def test_module_imports_no_agent_or_openstack_module():
    banned = ("agent_cli", "agent_app", "agent", "tui", "providers", "export", "launcher")
    for name in _imports(MODULE):
        parts = name.lstrip(".").split(".")
        assert parts[0] not in ("openstack", "openstacksdk", "keystoneauth1", "openstackclient")
        if parts[0] == "ostack_agent":
            parts = parts[1:]
        assert not parts or parts[0] not in banned, name


def test_module_runs_no_process():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert not node.attr.startswith(("exec", "spawn", "popen", "system", "fork")), node.attr
        if isinstance(node, ast.Name):
            assert node.id not in ("subprocess", "print", "open", "socket"), node.id


def test_module_is_python39_compatible():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"), feature_version=(3, 9))
    for node in ast.walk(tree):
        assert type(node).__name__ != "Match"
        if isinstance(node, (ast.arg, ast.AnnAssign, ast.FunctionDef)):
            ann = node.returns if isinstance(node, ast.FunctionDef) else node.annotation
            if ann is not None:
                for sub in ast.walk(ann):
                    assert not (isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr))


READ_TOOL_PATHS = [
    "cli.py",
    "readonly.py",
    "normalize.py",
    "detect.py",
    "redact.py",
    "output.py",
    "config.py",
    "cphealth.py",
    "osc.py",
    "osc_inprocess.py",
    "rhoso_pods.py",
    "rhoso_status.py",
    "exit_signals.py",
    "api",
    "platform",
]


def test_read_tool_modules_do_not_import_audit():
    files = []
    for rel in READ_TOOL_PATHS:
        path = PKG / rel
        files.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    assert len(files) > len(READ_TOOL_PATHS)
    for path in files:
        for name in _imports(path):
            parts = name.lstrip(".").split(".")
            if parts[0] == "ostack_agent":
                parts = parts[1:]
            assert not parts or parts[0] != "audit", (path, name)
        assert not re.search(r"\baudit\b", path.read_text(encoding="utf-8")), path


def test_only_agent_app_and_agent_cli_import_audit():
    # M5.4 items 1b/1c: openai-compat `ask`, line chat and full-screen chat
    # (tui/ gets the audit classes through agent_app); 1d/1e add claude-code.
    # 1f-b: agent_cli uses the reader only (tests/test_agent_cli_audit.py).
    users = [
        path.relative_to(PKG).as_posix()
        for path in PKG.rglob("*.py")
        if path.name != "audit.py"
        and re.search(r"ostack_agent\.audit|from \.? *import audit|\baudit\.", path.read_text())
    ]
    assert sorted(users) == ["agent_app.py", "agent_cli.py"]


# --------------------------------------------------------------------------
# credential role class (M5.5 R4-e7b)
# --------------------------------------------------------------------------

LEAKMARK = "LEAKMARK-audit-cred-5520"


def test_credential_classes_match_the_role_classes():
    from ostack_agent import doctor
    from ostack_agent.api import credentials

    assert audit.CREDENTIAL_CLASSES == ("admin", "member", "reader", "unknown")
    assert audit.CREDENTIAL_CLASSES == credentials.ROLE_CLASSES
    assert audit.CREDENTIAL_CLASSES == doctor._ROLE_CLASSES
    assert audit.QUESTION_KEYS[-1] == "credential"
    assert audit.LEGACY_QUESTION_KEYS == audit.QUESTION_KEYS[:-1]
    assert "credential" not in audit.TOOL_KEYS


def test_credentials_module_does_not_import_audit():
    tree = ast.parse((PKG / "api" / "credentials.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        assert not any("audit" in name for name in names)


@pytest.mark.parametrize("role", audit.CREDENTIAL_CLASSES)
def test_question_record_keeps_a_credential_class(home, role):
    make_log(home).record_question("s", "claude-code", "m", "q", credential=role)
    (rec,) = records(log_path(home))
    assert tuple(rec) == audit.QUESTION_KEYS
    assert rec["credential"] == role


class _Str(str):
    pass


@pytest.mark.parametrize(
    "value",
    [
        None,
        "Admin",
        "ADMIN",
        " admin",
        "reader\n",
        "",
        "r" * 5000,
        LEAKMARK,
        f"admin {LEAKMARK}",
        b"admin",
        1,
        True,
        ["admin"],
        {"role": "admin"},
        _Str("admin"),
        object(),
    ],
)
def test_question_record_credential_outside_the_classes_is_null(home, value):
    make_log(home).record_question("s", "claude-code", "m", "q", credential=value)
    (rec,) = records(log_path(home))
    assert tuple(rec) == audit.QUESTION_KEYS
    assert rec["credential"] is None
    text = log_path(home).read_text(encoding="ascii")
    assert LEAKMARK not in text and "rrrr" not in text and "Admin" not in text


def test_question_record_without_credential_is_null(home):
    make_log(home).record_question("s", "claude-code", "m", "q")
    (rec,) = records(log_path(home))
    assert rec["credential"] is None


def test_tool_record_has_no_credential(home):
    log = make_log(home)
    session = audit.AuditSession(log, "claude-code", "sess", credential="admin")
    session.tool(["ostack", "detect"], 0, 0.1)
    (rec,) = records(log_path(home))
    assert tuple(rec) == audit.TOOL_KEYS


def test_audit_session_keeps_the_credential_for_every_question(home):
    log = make_log(home)
    session = audit.AuditSession(log, "openai-compat")
    assert session.credential is None
    session.question("m", "q0")
    session.credential = "reader"  # a chat sets it once, before its first question
    session.question("m", "q1")
    session.question("m2", "q2")
    explicit = audit.AuditSession(log, "openai-compat", "fixed", credential="admin")
    explicit.question("m", "q3")
    rows = records(log_path(home))
    assert [r["credential"] for r in rows] == [None, "reader", "reader", "admin"]
    assert rows[0]["session"] == rows[1]["session"] == rows[2]["session"]
    assert rows[3]["session"] == "fixed"


def test_audit_session_credential_outside_the_classes_is_null(home):
    session = audit.AuditSession(make_log(home), "openai-compat", credential=LEAKMARK)
    session.question("m", "q")
    (rec,) = records(log_path(home))
    assert rec["credential"] is None
    assert LEAKMARK not in log_path(home).read_text(encoding="ascii")
