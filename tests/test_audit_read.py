"""Tests for the audit log reader ``audit.read_records`` (M5.4 item 1f-a).

Every test passes a temporary ``home``; ``tests/conftest.py`` makes the
passwd home lookup fail hard, so the real ``~/.local/state`` is never read.
The reader's clock (``now``) is injected. Secrets below are fake values.
"""

import datetime
import json
import os
import stat
from pathlib import Path

import pytest

from ostack_agent import audit
from ostack_agent.audit import AuditError, AuditLog, AuditReadResult, read_records

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "audit"
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 9, 12, 0, 0, tzinfo=UTC)
SESSION = "0123456789abcdef"


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    h.mkdir(mode=0o700)
    return h


def app_dir(home):
    return home / ".local" / "state" / "ostack-agent"


def make_dir(home):
    path = app_dir(home)
    path.mkdir(parents=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def put(home, name, data):
    path = app_dir(home) / name
    if not path.parent.exists():
        make_dir(home)
    path.write_bytes(data if isinstance(data, bytes) else data.encode("ascii"))
    os.chmod(path, 0o600)
    return path


def ts(moment):
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def question(moment, text="q", **extra):
    record = {
        "ts": ts(moment),
        "event": "question",
        "session": SESSION,
        "operator": "stack",
        "sudo_user": "stack",
        "runtime_user": "ostack-agent",
        "provider": "claude-code",
        "model": "sonnet",
        "question": text,
    }
    record.update(extra)
    return record


def tool(moment, argv=("ostack", "cp-health"), **extra):
    record = {
        "ts": ts(moment),
        "event": "tool",
        "session": SESSION,
        "operator": "stack",
        "sudo_user": "stack",
        "runtime_user": "ostack-agent",
        "argv": list(argv),
        "exit": 0,
        "duration_ms": 12,
    }
    record.update(extra)
    return record


def lines(*records):
    return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)


def at(minutes):
    return NOW - datetime.timedelta(minutes=minutes)


def snapshot(root):
    """Every path below ``root`` with its type, mode, owner, size and mtime."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            st = os.lstat(path)
            out[path] = (st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns, st.st_ino)
    st = os.lstat(root)
    out[str(root)] = (st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns, st.st_ino)
    return out


def _assert_fixed(err, expected):
    assert str(err.value) == expected
    assert err.value.__cause__ is None


# --------------------------------------------------------------------------
# result and order
# --------------------------------------------------------------------------


def test_missing_directory_is_an_empty_result_and_nothing_is_created(home):
    before = snapshot(home)
    result = read_records(now=NOW, home=str(home))
    assert result == AuditReadResult((), 0, 0)
    assert snapshot(home) == before
    assert os.listdir(home) == []


@pytest.mark.parametrize("depth", [1, 2, 3])
def test_partial_directory_path_is_empty_and_untouched(home, depth):
    path = home
    for name in (".local", "state", "ostack-agent")[:depth]:
        path = path / name
        path.mkdir(mode=0o700)
    before = snapshot(home)
    assert read_records(now=NOW, home=str(home)) == AuditReadResult((), 0, 0)
    assert snapshot(home) == before


def test_result_is_frozen(home):
    put(home, "audit.jsonl", lines(question(at(1))))
    result = read_records(now=NOW, home=str(home))
    assert isinstance(result, tuple)
    assert isinstance(result.records, tuple)
    with pytest.raises(AttributeError):
        result.omitted = 5  # type: ignore[misc]


def test_order_across_rotated_files(home):
    put(home, "audit.jsonl.3", lines(question(at(40), "q3")))
    put(home, "audit.jsonl.2", lines(question(at(30), "q2")))
    put(home, "audit.jsonl.1", lines(question(at(20), "q1a"), question(at(19), "q1b")))
    put(home, "audit.jsonl", lines(question(at(10), "q0"), tool(at(9))))
    result = read_records(now=NOW, home=str(home))
    got = [r.get("question", "tool") for r in result.records]
    assert got == ["q3", "q2", "q1a", "q1b", "q0", "tool"]
    assert result.omitted == 0
    assert result.malformed == 0


def test_only_existing_files_are_read(home):
    put(home, "audit.jsonl.2", lines(question(at(30), "old")))
    put(home, "audit.jsonl", lines(question(at(10), "new")))
    result = read_records(now=NOW, home=str(home))
    assert [r["question"] for r in result.records] == ["old", "new"]


def test_other_files_in_the_directory_are_ignored(home):
    put(home, "audit.jsonl.4", lines(question(at(50), "too-old")))
    put(home, "audit.jsonl", lines(question(at(10), "new")))
    result = read_records(now=NOW, home=str(home))
    assert [r["question"] for r in result.records] == ["new"]


def test_records_written_by_the_writer_read_back(home):
    clock = iter([1765281600.5, 1765281601.75]).__next__
    log = AuditLog(
        home=str(home),
        clock=clock,
        loginuid_reader=lambda: "1000\n",
        environ={"SUDO_USER": "stack"},
        euid=lambda: 1001,
        name_lookup={1000: "stack", 1001: "ostack-agent"}.get,
    )
    log.record_question("s1", "openai-compat", "m1", "why is vm-a down?")
    log.record_tool("s1", ["ostack", "info", "server", "vm-a"], 0, 0.25)
    now = datetime.datetime(2025, 12, 9, 12, 5, tzinfo=UTC)
    result = read_records(now=now, home=str(home))
    assert result.malformed == 0
    q, t = result.records
    assert q == {
        "ts": "2025-12-09T12:00:00.500Z",
        "event": "question",
        "session": "s1",
        "operator": "stack",
        "sudo_user": "stack",
        "runtime_user": "ostack-agent",
        "provider": "openai-compat",
        "model": "m1",
        "question": "why is vm-a down?",
        "credential": None,
    }
    assert t["argv"] == ["ostack", "info", "server", "vm-a"]
    assert t["exit"] == 0 and t["duration_ms"] == 250
    assert tuple(t) == audit.TOOL_KEYS


def test_fixture_mixed_lines(home):
    put(home, "audit.jsonl", (FIXTURES / "mixed.jsonl").read_bytes())
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 7
    assert result.omitted == 0
    assert [r["event"] for r in result.records] == ["question", "tool", "tool", "question"]
    assert result.records[2]["operator"] is None
    assert result.records[2]["duration_ms"] is None
    for record in result.records:
        assert "output" not in record
        assert tuple(record) in (audit.QUESTION_KEYS, audit.TOOL_KEYS)
    assert "must never be returned" not in repr(result)


# --------------------------------------------------------------------------
# since / now / limit
# --------------------------------------------------------------------------


def test_since_filters_with_the_injected_clock(home):
    put(home, "audit.jsonl.1", lines(question(at(120), "2h"), question(at(61), "61m")))
    put(home, "audit.jsonl", lines(question(at(60), "60m"), question(at(5), "5m")))
    result = read_records(since=datetime.timedelta(hours=1), now=NOW, home=str(home))
    assert [r["question"] for r in result.records] == ["60m", "5m"]
    assert result.omitted == 0
    later = NOW + datetime.timedelta(minutes=10)
    result = read_records(since=datetime.timedelta(hours=1), now=later, home=str(home))
    assert [r["question"] for r in result.records] == ["5m"]


def test_since_none_keeps_everything(home):
    put(home, "audit.jsonl", lines(question(at(60 * 24 * 365), "old"), question(at(1), "new")))
    result = read_records(now=NOW, home=str(home))
    assert [r["question"] for r in result.records] == ["old", "new"]


def test_now_in_another_timezone_is_compared_in_utc(home):
    put(home, "audit.jsonl", lines(question(at(90), "90m"), question(at(30), "30m")))
    plus7 = NOW.astimezone(datetime.timezone(datetime.timedelta(hours=7)))
    result = read_records(since=datetime.timedelta(hours=1), now=plus7, home=str(home))
    assert [r["question"] for r in result.records] == ["30m"]


def test_limit_keeps_the_newest_and_counts_omitted(home):
    put(home, "audit.jsonl.1", lines(*(question(at(100 - i), f"a{i}") for i in range(5))))
    put(home, "audit.jsonl", lines(*(question(at(50 - i), f"b{i}") for i in range(5))))
    result = read_records(now=NOW, home=str(home), limit=3)
    assert [r["question"] for r in result.records] == ["b2", "b3", "b4"]
    assert result.omitted == 7


def test_omitted_counts_only_records_in_range(home):
    put(home, "audit.jsonl", lines(*(question(at(100 - i * 10), f"q{i}") for i in range(10))))
    result = read_records(since=datetime.timedelta(minutes=45), now=NOW, home=str(home), limit=2)
    # in range: at(40), at(30), at(20), at(10) -> q6..q9
    assert [r["question"] for r in result.records] == ["q8", "q9"]
    assert result.omitted == 2


def test_default_limit(home):
    assert audit.MAX_READ_RECORDS == 1000
    put(
        home,
        "audit.jsonl",
        lines(*(tool(NOW - datetime.timedelta(seconds=2000 - i)) for i in range(1005))),
    )
    result = read_records(now=NOW, home=str(home))
    assert len(result.records) == 1000
    assert result.omitted == 5


@pytest.mark.parametrize(
    "kwargs",
    [
        {"since": 3600},
        {"since": datetime.timedelta(0)},
        {"since": datetime.timedelta(seconds=-1)},
        {"since": datetime.timedelta(days=31)},
        {"now": datetime.datetime(2026, 12, 9, 12, 0)},  # naive
        {"now": 1765281600.0},
        {"limit": 0},
        {"limit": audit.MAX_READ_RECORDS + 1},
        {"limit": True},
        {"limit": 2.0},
    ],
)
def test_invalid_arguments_are_value_errors(home, kwargs):
    args = {"now": NOW, "home": str(home)}
    args.update(kwargs)
    with pytest.raises(ValueError):
        read_records(**args)


def test_since_of_30_days_is_accepted(home):
    put(home, "audit.jsonl", lines(question(at(60 * 24 * 29), "29d")))
    result = read_records(since=datetime.timedelta(days=30), now=NOW, home=str(home))
    assert [r["question"] for r in result.records] == ["29d"]


# --------------------------------------------------------------------------
# fail-closed validation
# --------------------------------------------------------------------------

GOOD_Q = question(at(1))
GOOD_T = tool(at(1))


def _without(record, key):
    return {k: v for k, v in record.items() if k != key}


MALFORMED = [
    "not json",
    "[]",
    '"string"',
    "null",
    "",
    "   ",
    json.dumps(dict(GOOD_T, output="secret output")),
    json.dumps(dict(GOOD_Q, extra=1)),
    json.dumps(_without(GOOD_Q, "model")),
    json.dumps(_without(GOOD_T, "duration_ms")),
    json.dumps(dict(GOOD_Q, event="tool")),
    json.dumps(dict(GOOD_T, event="question")),
    json.dumps(dict(GOOD_Q, event="login")),
    json.dumps(dict(GOOD_Q, event=None)),
    json.dumps(dict(GOOD_Q, ts=None)),
    json.dumps(dict(GOOD_Q, ts="2026-12-09T11:59:00Z")),
    json.dumps(dict(GOOD_Q, ts="2026-12-09T11:59:00.000+00:00")),
    json.dumps(dict(GOOD_Q, ts="2026-13-09T11:59:00.000Z")),
    json.dumps(dict(GOOD_Q, ts="2026-02-30T11:59:00.000Z")),
    json.dumps(dict(GOOD_Q, ts=1765281600)),
    json.dumps(dict(GOOD_Q, question=["a"])),
    json.dumps(dict(GOOD_Q, question="x" * (audit.MAX_QUESTION_CHARS + 1))),
    json.dumps(dict(GOOD_Q, model=5)),
    json.dumps(dict(GOOD_Q, session={"a": 1})),
    json.dumps(dict(GOOD_Q, operator="x" * (audit.MAX_LABEL_CHARS + 1))),
    json.dumps(dict(GOOD_T, argv="ostack cp-health")),
    json.dumps(dict(GOOD_T, argv=None)),
    json.dumps(dict(GOOD_T, argv=["ostack", 1])),
    json.dumps(dict(GOOD_T, argv=["ostack"] * (audit.MAX_ARGV_ITEMS + 1))),
    json.dumps(dict(GOOD_T, argv=["x" * (audit.MAX_ARG_CHARS + 1)])),
    json.dumps(dict(GOOD_T, exit=True)),
    json.dumps(dict(GOOD_T, exit=1.0)),
    json.dumps(dict(GOOD_T, exit="0")),
    json.dumps(dict(GOOD_T, exit=2**31)),
    json.dumps(dict(GOOD_T, duration_ms=-1)),
    json.dumps(dict(GOOD_T, duration_ms=1.5)),
    json.dumps(dict(GOOD_T, duration_ms=10**13)),
    json.dumps(GOOD_T).replace('"duration_ms": 12', '"duration_ms": NaN'),
    json.dumps(GOOD_T).replace('"duration_ms": 12', '"duration_ms": Infinity'),
    json.dumps(GOOD_Q)[:-1] + ', "model": "dup"}',
    json.dumps(GOOD_Q).replace("q", "é", 1),  # non-ascii bytes
    "[" * 5000 + "]" * 5000,
]


@pytest.mark.parametrize("line", MALFORMED)
def test_malformed_lines_are_counted_never_returned(home, line):
    data = lines(GOOD_Q).encode() + line.encode("utf-8") + b"\n" + lines(GOOD_T).encode()
    put(home, "audit.jsonl", data)
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 1
    assert [r["event"] for r in result.records] == ["question", "tool"]


def test_nan_line_parse_helper_rejects_constants():
    line = json.dumps(GOOD_T).replace('"duration_ms": 12', '"duration_ms": NaN').encode()
    with pytest.raises(audit._Malformed):
        audit._parse_line(line)


def test_null_fields_allowed_where_the_writer_writes_null(home):
    rec_q = dict(GOOD_Q, session=None, operator=None, sudo_user=None, provider=None)
    rec_q.update(runtime_user=None, model=None, question=None)
    rec_t = dict(GOOD_T, exit=None, duration_ms=None, argv=[])
    put(home, "audit.jsonl", lines(rec_q, rec_t))
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 0
    assert result.records[0]["question"] is None
    assert result.records[1]["argv"] == []


def test_line_over_the_record_limit_is_malformed(home):
    big = dict(GOOD_Q, question="x" * audit.MAX_QUESTION_CHARS)
    padded = json.dumps(big, separators=(",", ":"))
    padded = padded[:-1] + " " * (audit.MAX_RECORD_BYTES - len(padded)) + "}"
    assert len(padded) == audit.MAX_RECORD_BYTES  # + newline = one byte too many
    fits = json.dumps(big, separators=(",", ":"))
    fits = fits[:-1] + " " * (audit.MAX_RECORD_BYTES - 1 - len(fits)) + "}"
    put(home, "audit.jsonl", padded + "\n" + fits + "\n")
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 1
    assert len(result.records) == 1


def test_unterminated_last_line_is_malformed(home):
    put(home, "audit.jsonl", lines(GOOD_Q) + json.dumps(GOOD_T))
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 1
    assert [r["event"] for r in result.records] == ["question"]


# --------------------------------------------------------------------------
# re-redaction
# --------------------------------------------------------------------------

PLANTED = (
    "Hunter2-fake-pw",
    "gAAAAAfaketoken0123456789abcdefghijklmnopqrstuvwxyz",
    "OsPassFake99",
    "rabbitfakepass",
)


def test_planted_secrets_and_control_characters_never_pass_raw(home):
    rec_q = dict(
        GOOD_Q,
        question="why\nnext line\x1b[31mred\x07 token "
        "gAAAAAfaketoken0123456789abcdefghijklmnopqrstuvwxyz password=Hunter2-fake-pw",
        model="m\rodel\x00x",
        operator="op‮erator",
    )
    rec_t = dict(
        GOOD_T,
        argv=[
            "ostack",
            "--os-password",
            "OsPassFake99",
            "transport_url=rabbit://u:rabbitfakepass@h",
        ],
        session="s\nid",
    )
    put(home, "audit.jsonl", lines(rec_q, rec_t))
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 0
    text = repr(result) + json.dumps([dict(r) for r in result.records])
    for secret in PLANTED:
        assert secret not in text
    q, t = result.records
    for record in (q, t):
        for value in record.values():
            items = value if isinstance(value, list) else [value]
            for item in items:
                if isinstance(item, str):
                    assert item.isprintable(), item
                    assert "\n" not in item and "\x1b" not in item
    assert "next line" in q["question"]
    assert t["argv"][:2] == ["ostack", "--os-password"]
    assert t["argv"][2] == audit.REDACTED


def test_secret_split_over_lines_is_redacted_after_joining(home):
    rec_q = dict(GOOD_Q, question="password\n=Hunter2-fake-pw")
    put(home, "audit.jsonl", lines(rec_q))
    result = read_records(now=NOW, home=str(home))
    assert "Hunter2-fake-pw" not in result.records[0]["question"]


def test_returned_records_are_copies(home):
    put(home, "audit.jsonl", lines(GOOD_T))
    first = read_records(now=NOW, home=str(home))
    first.records[0]["argv"].append("x")
    second = read_records(now=NOW, home=str(home))
    assert second.records[0]["argv"] == GOOD_T["argv"]


# --------------------------------------------------------------------------
# size limits
# --------------------------------------------------------------------------


def _filler(count, minutes=50):
    return lines(
        *(tool(at(minutes), argv=("ostack", "info", "server", f"vm-{i:06d}")) for i in range(count))
    )


def test_large_file_is_cut_to_its_tail(home, monkeypatch):
    monkeypatch.setattr(audit, "MAX_READ_BYTES", 4096)
    body = _filler(100) + lines(question(at(1), "last"))
    put(home, "audit.jsonl", body)
    result = read_records(now=NOW, home=str(home))
    assert result.records[-1]["question"] == "last"
    # only the tail fits; the first (cut) line is counted malformed
    assert result.malformed == 1
    assert len(result.records) + result.omitted < 101
    raw_len = sum(len(json.dumps(dict(r), separators=(",", ":"))) + 1 for r in result.records)
    assert raw_len <= 4096


def test_cut_on_a_line_boundary_counts_nothing(home, monkeypatch):
    rec = lines(GOOD_T)
    monkeypatch.setattr(audit, "MAX_READ_BYTES", len(rec) * 3)
    put(home, "audit.jsonl", rec * 5)
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 0
    assert len(result.records) == 3


def test_file_without_newlines_counts_one_fragment(home, monkeypatch):
    monkeypatch.setattr(audit, "MAX_READ_BYTES", 1000)
    put(home, "audit.jsonl", b"x" * 5000)
    result = read_records(now=NOW, home=str(home))
    assert result == AuditReadResult((), 0, 1)


def test_default_read_bound():
    assert audit.MAX_READ_BYTES == audit.MAX_BYTES + audit.MAX_RECORD_BYTES


def test_reads_are_bounded(home, monkeypatch):
    monkeypatch.setattr(audit, "MAX_READ_BYTES", 2048)
    put(home, "audit.jsonl", _filler(200))
    requested = []
    real_read = os.read

    def spy(fd, n):
        requested.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(audit.os, "read", spy)
    read_records(now=NOW, home=str(home))
    assert requested and sum(requested) <= 2048 + 1


# --------------------------------------------------------------------------
# directory and file safety
# --------------------------------------------------------------------------


def test_app_dir_symlink_refused(home, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (target / "audit.jsonl").write_text(lines(GOOD_Q))
    os.chmod(target / "audit.jsonl", 0o600)
    (home / ".local" / "state").mkdir(parents=True, mode=0o700)
    os.symlink(target, app_dir(home))
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_DIR)


def test_app_dir_not_a_directory_refused(home):
    (home / ".local" / "state").mkdir(parents=True, mode=0o700)
    app_dir(home).write_text("x")
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_DIR)


@pytest.mark.parametrize("mode", [0o720, 0o702, 0o777])
def test_app_dir_group_or_other_writable_refused(home, mode):
    make_dir(home)
    put(home, "audit.jsonl", lines(GOOD_Q))
    os.chmod(app_dir(home), mode)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_DIR)


def test_app_dir_owned_by_another_user_refused(home, monkeypatch):
    make_dir(home)
    real = os.geteuid()
    monkeypatch.setattr(audit.os, "geteuid", lambda: real + 1)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_DIR)


@pytest.mark.parametrize("name", list(audit.READ_ORDER))
def test_file_symlink_refused_target_untouched(home, tmp_path, name):
    make_dir(home)
    target = tmp_path / "target.jsonl"
    target.write_text(lines(GOOD_Q))
    os.chmod(target, 0o600)
    before = target.stat()
    os.symlink(target, app_dir(home) / name)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_FILE)
    after = target.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)


def test_dangling_file_symlink_refused(home, tmp_path):
    make_dir(home)
    os.symlink(tmp_path / "missing", app_dir(home) / "audit.jsonl")
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_FILE)
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644, 0o610])
def test_file_with_group_or_other_bits_refused(home, mode):
    path = put(home, "audit.jsonl.1", lines(GOOD_Q))
    os.chmod(path, mode)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_FILE)


def test_file_owned_by_another_user_refused(home, monkeypatch):
    put(home, "audit.jsonl", lines(GOOD_Q))
    real = os.geteuid()
    real_fstat = os.fstat

    def fstat(fd):
        st = real_fstat(fd)
        if stat.S_ISREG(st.st_mode):
            values = list(st)
            values[stat.ST_UID] = real + 1
            return os.stat_result(values)
        return st

    monkeypatch.setattr(audit.os, "fstat", fstat)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_FILE)


def test_fifo_refused_without_hanging(home):
    make_dir(home)
    os.mkfifo(app_dir(home) / "audit.jsonl", 0o600)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_FILE)


def test_directory_in_place_of_a_file_refused(home):
    make_dir(home)
    (app_dir(home) / "audit.jsonl.2").mkdir(mode=0o700)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_FILE)


def test_read_flags():
    flags = audit._READ_FLAGS
    for flag in ("O_NOFOLLOW", "O_NONBLOCK", "O_NOCTTY", "O_CLOEXEC"):
        assert flags & getattr(os, flag), flag
    for flag in ("O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC", "O_EXCL"):
        assert not flags & getattr(os, flag), flag


def test_files_are_opened_through_the_directory_fd(home, monkeypatch):
    put(home, "audit.jsonl", lines(GOOD_Q))
    calls = []
    real_open = os.open

    def spy(path, flags, *args, **kwargs):
        calls.append((path, flags, kwargs.get("dir_fd")))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(audit.os, "open", spy)
    read_records(now=NOW, home=str(home))
    file_calls = [c for c in calls if str(c[0]).startswith("audit.jsonl")]
    assert [c[0] for c in file_calls] == list(audit.READ_ORDER)
    for _, flags, dir_fd in file_calls:
        assert dir_fd is not None
        assert flags == audit._READ_FLAGS
    for _, flags, _ in calls:
        assert not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)


def test_bad_home_is_a_fixed_error(tmp_path):
    for bad in (str(tmp_path / "missing"), "relative/home", "/a\x00b"):
        with pytest.raises(AuditError) as err:
            read_records(now=NOW, home=bad)
        _assert_fixed(err, audit.ERR_HOME)


def test_default_home_uses_passwd_lookup(home, monkeypatch):
    put(home, "audit.jsonl", lines(GOOD_Q))
    monkeypatch.setattr(audit.provider_token, "passwd_home", lambda: str(home))
    assert len(read_records(now=NOW).records) == 1


def test_passwd_lookup_failure_is_a_fixed_error(monkeypatch):
    def fail():
        raise KeyError("x")

    monkeypatch.setattr(audit.provider_token, "passwd_home", fail)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW)
    _assert_fixed(err, audit.ERR_HOME)


def test_read_oserror_is_a_fixed_error(home, monkeypatch):
    put(home, "audit.jsonl", lines(GOOD_Q))

    def boom(fd, n):
        raise OSError(5, str(home))

    monkeypatch.setattr(audit.os, "read", boom)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_READ)


def test_unexpected_exception_becomes_audit_error(home, monkeypatch):
    put(home, "audit.jsonl", lines(GOOD_Q))

    def boom(*args, **kwargs):
        raise RuntimeError(str(home))

    monkeypatch.setattr(audit, "redact_text", boom)
    with pytest.raises(AuditError) as err:
        read_records(now=NOW, home=str(home))
    _assert_fixed(err, audit.ERR_READ)


def test_read_error_message_is_fixed():
    assert audit.ERR_READ == "audit: cannot read ~/.local/state/ostack-agent/audit.jsonl"


# --------------------------------------------------------------------------
# never writes
# --------------------------------------------------------------------------


def test_reading_leaves_the_tree_identical(home):
    put(home, "audit.jsonl.3", lines(question(at(40))))
    put(home, "audit.jsonl.1", lines(question(at(20)), "garbage"))
    put(home, "audit.jsonl", lines(tool(at(1))) + "partial")
    before = snapshot(home)
    read_records(now=NOW, home=str(home))
    read_records(since=datetime.timedelta(minutes=5), now=NOW, home=str(home), limit=1)
    assert snapshot(home) == before


def test_reading_never_calls_a_writing_primitive(home, monkeypatch):
    put(home, "audit.jsonl", lines(GOOD_Q))

    def forbidden(*args, **kwargs):
        pytest.fail("the reader called a writing or locking primitive")

    for name in ("mkdir", "makedirs", "rename", "replace", "remove", "unlink", "write"):
        monkeypatch.setattr(audit.os, name, forbidden)
    for name in ("chmod", "fchmod", "chown", "fchown", "ftruncate", "truncate"):
        monkeypatch.setattr(audit.os, name, forbidden)
    monkeypatch.setattr(audit.fcntl, "flock", forbidden)
    monkeypatch.setattr(audit.fcntl, "lockf", forbidden)
    assert len(read_records(now=NOW, home=str(home)).records) == 1


def test_reading_into_a_missing_tree_never_calls_mkdir(home, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("the reader tried to create something")

    monkeypatch.setattr(audit.os, "mkdir", forbidden)
    assert read_records(now=NOW, home=str(home)).records == ()


def test_read_order_is_oldest_first():
    assert audit.READ_ORDER == (
        "audit.jsonl.3",
        "audit.jsonl.2",
        "audit.jsonl.1",
        "audit.jsonl",
    )
    assert audit.LOG_FILE == audit.READ_ORDER[-1]


# --------------------------------------------------------------------------
# credential role class (M5.5 R4-e7b): new and legacy question records
# --------------------------------------------------------------------------


def test_legacy_and_new_question_records_are_read(home):
    legacy = question(at(3), "legacy")
    assert "credential" not in legacy
    put(
        home,
        "audit.jsonl",
        lines(
            legacy,
            question(at(2), "new-null", credential=None),
            question(at(1), "new-admin", credential="admin"),
            tool(at(1)),
        ),
    )
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 0
    q_legacy, q_null, q_admin, t = result.records
    for record in (q_legacy, q_null, q_admin):
        assert tuple(record) == audit.QUESTION_KEYS  # always the full shape
    assert q_legacy["credential"] is None
    assert q_null["credential"] is None
    assert q_admin["credential"] == "admin"
    assert tuple(t) == audit.TOOL_KEYS


@pytest.mark.parametrize("role", audit.CREDENTIAL_CLASSES)
def test_every_credential_class_is_read(home, role):
    put(home, "audit.jsonl", lines(question(at(1), credential=role)))
    (record,) = read_records(now=NOW, home=str(home)).records
    assert record["credential"] == role


@pytest.mark.parametrize(
    "value", ["Admin", "", "admin ", "LEAKMARK-read-cred", 1, True, ["admin"], {"r": 1}, 1.5]
)
def test_credential_outside_the_classes_is_malformed(home, value):
    put(home, "audit.jsonl", lines(question(at(1), credential=value), question(at(1), "ok")))
    result = read_records(now=NOW, home=str(home))
    assert result.malformed == 1
    assert [r["question"] for r in result.records] == ["ok"]
    assert "LEAKMARK" not in repr(result)


def test_question_with_credential_and_another_extra_key_is_malformed(home):
    put(home, "audit.jsonl", lines(question(at(1), credential="reader", role="admin")))
    result = read_records(now=NOW, home=str(home))
    assert result.records == () and result.malformed == 1


def test_question_with_a_duplicate_credential_key_is_malformed(home):
    base = json.dumps(question(at(1), credential="reader"), separators=(",", ":"))
    line = base[:-1] + ',"credential":"admin"}\n'
    put(home, "audit.jsonl", line)
    result = read_records(now=NOW, home=str(home))
    assert result.records == () and result.malformed == 1


@pytest.mark.parametrize("value", [None, "admin"])
def test_tool_record_with_credential_is_malformed(home, value):
    put(home, "audit.jsonl", lines(tool(at(1), credential=value)))
    result = read_records(now=NOW, home=str(home))
    assert result.records == () and result.malformed == 1


def test_writer_credential_reads_back(home):
    log = AuditLog(
        home=str(home),
        clock=lambda: NOW.timestamp() - 60,
        loginuid_reader=lambda: "1000\n",
        environ={},
        euid=lambda: os.geteuid(),
        name_lookup={1000: "stack"}.get,
    )
    session = audit.AuditSession(log, "openai-compat", credential="member")
    session.question("m", "q")
    (record,) = read_records(now=NOW, home=str(home)).records
    assert record["credential"] == "member"
