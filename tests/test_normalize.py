import dataclasses
import datetime
import inspect
import time
from pathlib import Path

import pytest

from ostack_agent import normalize
from ostack_agent.normalize import (
    LogRecord,
    format_record,
    matches_req_id,
    parse_line,
    parse_since,
    validate_req_id,
)
from ostack_agent.output import MAX_VALUE_LEN

FIXTURE = Path(__file__).parent / "fixtures" / "rhosp" / "logs" / "nova-compute.log"
NODE = "overcloud-novacompute-0"
SVC = "nova_compute"
UTC = datetime.timezone.utc

REQ1 = "req-11111111-aaaa-4bbb-8ccc-000000000001"
REQ2 = "req-22222222-bbbb-4ccc-8ddd-000000000002"
REQ3 = "req-33333333-cccc-4ddd-8eee-000000000003"
REQ4 = "req-44444444-dddd-4eee-8fff-000000000004"
USER = "0a1b2c3d4e5f40718293a4b5c6d7e8f9"
PROJ = "f9e8d7c6b5a4438291706f5e4d3c2b1a"


def _p(line):
    return parse_line(line, NODE, SVC)


# --------------------------------------------------------------------------
# AC1/AC2: oslo.log prefix, timestamp, level
# --------------------------------------------------------------------------


def test_parse_basic_line_with_request_context():
    rec = _p(
        f"2026-01-15 10:00:01.101 7 INFO nova.compute.manager "
        f"[{REQ1} {USER} {PROJ} - default default] Starting instance..."
    )
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 1, 101000, tzinfo=UTC)
    assert rec.node == NODE
    assert rec.service == SVC
    assert rec.level == "INFO"
    assert rec.message.startswith("nova.compute.manager [req-11111111")
    assert rec.message.endswith("Starting instance...")
    assert rec.request_ids == (REQ1,)


def test_parse_global_and_local_request_ids():
    rec = _p(
        f"2026-01-15 10:00:01.250 7 INFO nova.compute.claims [{REQ2} {REQ1.upper()} u p - - -] ok"
    )
    assert rec.request_ids == (REQ2, REQ1)


def test_parse_empty_context():
    rec = _p("2026-01-15 10:00:05.000 7 INFO nova.compute.resource_tracker [-] view")
    assert rec.request_ids == ()
    assert rec.level == "INFO"
    assert rec.message == "nova.compute.resource_tracker [-] view"


def test_parse_iso_t_with_offset_converted_to_utc():
    rec = _p(f"2026-01-01T10:00:00.123+02:00 7 INFO x [{REQ4} - - - - -] m")
    assert rec.timestamp == datetime.datetime(2026, 1, 1, 8, 0, 0, 123000, tzinfo=UTC)
    assert rec.timestamp.tzinfo is not None
    assert rec.timestamp.utcoffset() == datetime.timedelta(0)


@pytest.mark.parametrize(
    "stamp,expected",
    [
        ("2026-01-01 10:00:00", datetime.datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)),
        ("2026-01-01T10:00:00Z", datetime.datetime(2026, 1, 1, 10, 0, 0, tzinfo=UTC)),
        (
            "2026-01-01T00:30:00.5-0130",
            datetime.datetime(2026, 1, 1, 2, 0, 0, 500000, tzinfo=UTC),
        ),
        (
            "2026-01-01 10:00:00.123456789",
            datetime.datetime(2026, 1, 1, 10, 0, 0, 123456, tzinfo=UTC),
        ),
    ],
)
def test_timestamp_variants(stamp, expected):
    rec = _p(f"{stamp} 12 ERROR svc [-] m")
    assert rec.timestamp == expected
    assert rec.level == "ERROR"


def test_naive_timestamp_assumed_utc():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] m")
    assert rec.timestamp.tzinfo == UTC


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("info", "INFO"),
        ("Warning", "WARNING"),
        ("WARN", "WARNING"),
        ("warn", "WARNING"),
        ("DEBUG", "DEBUG"),
        ("CRITICAL", "CRITICAL"),
        ("TRACE", "TRACE"),
    ],
)
def test_level_normalized(raw, expected):
    assert _p(f"2026-01-01 10:00:00.000 1 {raw} x [-] m").level == expected


@pytest.mark.parametrize("raw", ["AUDIT", "NOTICE", "FATAL", "INFO1"])
def test_unknown_level_is_unrecognized(raw):
    line = f"2026-01-01 10:00:00.000 1 {raw} x [{REQ1}] m"
    rec = _p(line)
    assert rec.level == "-"
    assert rec.timestamp is None
    assert rec.message == line
    assert rec.request_ids == (REQ1,)


@pytest.mark.parametrize(
    "line",
    [
        "2026-13-01 10:00:00.000 1 INFO x [-] m",
        "2026-02-30 10:00:00.000 1 INFO x [-] m",
        "2026-01-01 25:00:00.000 1 INFO x [-] m",
        "2026-01-01T10:00:00+24:00 1 INFO x [-] m",
    ],
)
def test_impossible_timestamp_is_unrecognized(line):
    rec = _p(line)
    assert rec.timestamp is None
    assert rec.level == "-"


def test_record_is_frozen_dataclass():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] m")
    assert dataclasses.is_dataclass(LogRecord)
    assert isinstance(rec.request_ids, tuple)
    with pytest.raises(dataclasses.FrozenInstanceError):
        rec.level = "ERROR"  # type: ignore[misc]


# --------------------------------------------------------------------------
# AC3: message cleaning
# --------------------------------------------------------------------------


def test_message_strips_terminal_escapes_and_control_chars():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] \x1b[31mred\x1b[0m\tand\x07bell\x00\r")
    assert "\x1b" not in rec.message
    assert "[31m" not in rec.message
    assert "\x07" not in rec.message and "\x00" not in rec.message
    assert rec.message == "x [-] red andbell"


CTRL_CHARS = [
    "\x00",
    "\x07",
    "\x0b",
    "\x0c",
    "\r",
    "\x1b",
    "\x1c",
    "\x1f",
    "\x7f",
    "\x85",
    "\xa0",
    "\u2028",
    "\u2029",
    "\u3000",
    "\u200b",
    "\x1b[31m",
]


@pytest.mark.parametrize("ctrl", CTRL_CHARS)
def test_control_char_inside_password_is_fully_masked(ctrl):
    line = f"2026-01-01 10:00:00.000 1 INFO x [-] password=ab{ctrl}cd next"
    rec = _p(line)
    assert "password=*** next" in rec.message
    assert "cd" not in rec.message.replace("next", "")
    out = format_record(rec)
    assert "password=*** next" in out
    unrec = _p(f"    password=ab{ctrl}cd next")
    assert unrec.message.startswith("password=***")
    assert "cd" not in unrec.message


@pytest.mark.parametrize("ctrl", CTRL_CHARS)
def test_control_char_inside_transport_url_password_is_masked(ctrl):
    line = (
        f"2026-01-01 10:00:00.000 1 INFO x [-] transport_url=rabbit://u:Pw1{ctrl}Pw2@h:5672/ done"
    )
    rec = _p(line)
    assert "Pw1" not in rec.message and "Pw2" not in rec.message
    assert "Pw1" not in format_record(rec) and "Pw2" not in format_record(rec)


def test_only_space_tab_newline_separate_words():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] a\xa0b\u3000c\x1fd e\tf\ng")
    assert rec.message == "x [-] abcd e f g"


@pytest.mark.parametrize("ctrl", CTRL_CHARS)
def test_format_record_masks_control_chars_in_constructed_record(ctrl):
    rec = LogRecord(
        None,
        "n",
        "s",
        "INFO",
        f"password=ab{ctrl}cd rabbit://u:Pw1{ctrl}Pw2@h/",
    )
    out = format_record(rec)
    assert "cd" not in out
    assert "Pw1" not in out and "Pw2" not in out


def test_message_never_multiline():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] one\ntwo\rthree")
    assert "\n" not in rec.message and "\r" not in rec.message


def test_message_truncated():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] " + "a" * 1000)
    assert len(rec.message) <= MAX_VALUE_LEN
    assert rec.message.endswith("...")
    raw = _p("b" * 1000)
    assert len(raw.message) <= MAX_VALUE_LEN


def test_truncation_cannot_leak_url_password():
    # The '@' falls beyond the cut: redaction must happen before truncation.
    marker = "S3cr3tValue"
    pad = "x" * (MAX_VALUE_LEN - 40)
    tail = "y" * 50
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] {pad} rabbit://u:{marker}{tail}@h:5672/")
    assert "S3cr3t" not in rec.message
    assert "S3cr3t" not in format_record(rec)


# --------------------------------------------------------------------------
# AC4/AC5: request ids, unrecognized lines
# --------------------------------------------------------------------------


def test_request_ids_only_from_context_bracket():
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] caller passed {REQ1}")
    assert rec.request_ids == ()


def test_request_ids_dedup_lowercase_ordered():
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [{REQ3.upper()} {REQ1} {REQ3} u p] m")
    assert rec.request_ids == (REQ3, REQ1)


def test_request_id_glued_to_other_chars_ignored():
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [x{REQ1} {REQ2}abc] m")
    assert rec.request_ids == ()


def test_no_context_bracket():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x plain message")
    assert rec.request_ids == ()
    assert rec.message == "x plain message"


@pytest.mark.parametrize(
    "line",
    [
        "    raise exception.VirtualInterfaceCreateException()",
        "random garbage line",
        "",
        "2026-01-01",
        "2026-01-01 10:00:00.000 INFO missing pid",
    ],
)
def test_unrecognized_lines_do_not_error(line):
    rec = _p(line)
    assert rec.timestamp is None
    assert rec.level == "-"
    assert rec.message == " ".join(line.split())
    assert rec.request_ids == ()


def test_unrecognized_line_extracts_request_ids_anywhere():
    rec = _p(f"Traceback for {REQ2.upper()} and {REQ1} again {REQ2}")
    assert rec.level == "-"
    assert rec.request_ids == (REQ2, REQ1)


def test_unrecognized_line_is_redacted():
    rec = _p("    connecting with password=hunter2 to db")
    assert "hunter2" not in rec.message


# --------------------------------------------------------------------------
# AC6: format_record
# --------------------------------------------------------------------------


def test_format_record_shape():
    rec = _p(f"2026-01-15 10:00:01.101 7 INFO nova.compute.manager [{REQ1} u p - - -] Hi")
    out = format_record(rec)
    assert out == (
        f"2026-01-15T10:00:01.101Z | {NODE} | {SVC} | INFO | "
        f"nova.compute.manager [{REQ1} u p - - -] Hi"
    )


def test_format_record_unrecognized_uses_dash():
    out = format_record(_p("    raise Boom()"))
    assert out == f"- | {NODE} | {SVC} | - | raise Boom()"


def test_format_record_redacts_even_constructed_records():
    rec = LogRecord(
        timestamp=datetime.datetime(2026, 1, 1, 10, 0, 0, 999999, tzinfo=UTC),
        node="n\nfake-line",
        service="s",
        level="INFO",
        message="transport_url=rabbit://u:pass@host:5672/ password=hunter2\nINJECTED",
    )
    out = format_record(rec)
    assert "\n" not in out
    assert "pass@" not in out
    assert "hunter2" not in out
    assert out.startswith("2026-01-01T10:00:00.999Z | n fake-line | s | INFO | ")


def test_format_record_truncates_constructed_record():
    rec = LogRecord(None, "n" * 500, "s" * 500, "L" * 500, "m" * 5000)
    out = format_record(rec)
    ts, node, service, level, message = out.split(" | ")
    assert ts == "-"
    assert len(node) <= normalize.MAX_NAME_LEN and node.endswith("...")
    assert len(service) <= normalize.MAX_NAME_LEN
    assert len(level) <= normalize.MAX_NAME_LEN
    assert len(message) <= MAX_VALUE_LEN and message.endswith("...")


def test_format_record_empty_fields_become_dash():
    assert format_record(LogRecord(None, "", "\x00", "", "")) == "- | - | - | - | -"


def test_format_record_converts_non_utc_timestamp():
    tz = datetime.timezone(datetime.timedelta(hours=7))
    rec = LogRecord(datetime.datetime(2026, 1, 1, 7, 0, tzinfo=tz), "n", "s", "INFO", "m")
    assert format_record(rec).startswith("2026-01-01T00:00:00.000Z | ")


def test_format_record_parsed_secrets():
    line = (
        "2026-01-15 10:00:10.000 7 DEBUG oslo_messaging [-] "
        "transport_url=rabbit://u:pass@host password=FAKEpass123"
    )
    out = format_record(_p(line))
    assert "u:pass@" not in out
    assert "FAKEpass123" not in out
    assert "transport_url=" in out
    assert "password=***" in out


# --------------------------------------------------------------------------
# AC7: matches_req_id
# --------------------------------------------------------------------------


def test_matches_req_id_case_insensitive():
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [{REQ2} {REQ1} u p] m")
    assert matches_req_id(rec, REQ1)
    assert matches_req_id(rec, REQ2.upper())
    assert not matches_req_id(rec, REQ3)
    assert not matches_req_id(_p("2026-01-01 10:00:00.000 1 INFO x [-] m"), REQ1)


# --------------------------------------------------------------------------
# AC8: validate_req_id
# --------------------------------------------------------------------------


def test_validate_req_id_accepts_and_lowercases():
    assert validate_req_id(REQ1) == REQ1
    assert validate_req_id("req-" + REQ1[4:].upper()) == REQ1


@pytest.mark.parametrize(
    "value",
    [
        "",
        "-",
        "-req-11111111-aaaa-4bbb-8ccc-000000000001",
        "--help",
        "11111111-aaaa-4bbb-8ccc-000000000001",
        "REQ-11111111-aaaa-4bbb-8ccc-000000000001",
        "request-11111111-aaaa-4bbb-8ccc-000000000001",
        "req-11111111-aaaa-4bbb-8ccc-00000000001",
        "req-11111111-aaaa-4bbb-8ccc-0000000000011",
        "req-11111111aaaa4bbb8ccc000000000001",
        "req-1111111g-aaaa-4bbb-8ccc-000000000001",
        "req-11111111-aaaa-4bbb-8ccc-000000000001\n",
        "req-11111111-aaaa-4bbb-8ccc-000000000001 ",
        " req-11111111-aaaa-4bbb-8ccc-000000000001",
        "req-11111111-aaaa-4bbb-8ccc-00000000000\t1",
        "req-*",
        ".*",
        "req-.*",
        "req-11111111-aaaa-4bbb-8ccc-00000000000[01]",
        "req-１111111-aaaa-4bbb-8ccc-000000000001",
    ],
)
def test_validate_req_id_rejects(value):
    with pytest.raises(ValueError):
        validate_req_id(value)


@pytest.mark.parametrize("value", [None, 123, b"req-11111111-aaaa-4bbb-8ccc-000000000001"])
def test_validate_req_id_rejects_non_str(value):
    with pytest.raises(ValueError):
        validate_req_id(value)  # type: ignore[arg-type]


def test_validate_req_id_error_does_not_echo_input():
    with pytest.raises(ValueError) as exc:
        validate_req_id("evil\x1b[31m")
    assert "evil" not in str(exc.value)


# --------------------------------------------------------------------------
# AC9: parse_since
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        ("30s", datetime.timedelta(seconds=30)),
        ("30m", datetime.timedelta(minutes=30)),
        ("1h", datetime.timedelta(hours=1)),
        ("2d", datetime.timedelta(days=2)),
        ("30d", datetime.timedelta(days=30)),
        ("720h", datetime.timedelta(days=30)),
        ("9999s", datetime.timedelta(seconds=9999)),
        ("9999m", datetime.timedelta(minutes=9999)),
    ],
)
def test_parse_since_accepts(value, expected):
    assert parse_since(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "0h",
        "00h",
        "01h",
        "-1h",
        "-h",
        "1.5h",
        "1w",
        "1y",
        "1H",
        "h",
        "1",
        " 1h",
        "1h ",
        "1 h",
        "1h\n",
        "10000s",
        "31d",
        "721h",
        "9999h",
        "1h30m",
        "１h",
    ],
)
def test_parse_since_rejects(value):
    with pytest.raises(ValueError):
        parse_since(value)


def test_parse_since_rejects_non_str():
    with pytest.raises(ValueError):
        parse_since(None)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# AC10: fixture
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def records():
    lines = FIXTURE.read_text(encoding="utf-8").splitlines()
    return [parse_line(line, NODE, SVC) for line in lines]


def test_fixture_counts_and_levels(records):
    assert len(records) == 10
    assert [r.level for r in records] == [
        "INFO",
        "INFO",
        "INFO",
        "WARNING",
        "ERROR",
        "ERROR",
        "ERROR",
        "-",
        "DEBUG",
        "INFO",
    ]
    assert sum(1 for r in records if r.timestamp is None) == 1


def test_fixture_request_ids(records):
    assert records[0].request_ids == (REQ1,)
    assert records[1].request_ids == (REQ2, REQ1)
    assert records[2].request_ids == ()
    assert records[3].request_ids == (REQ3,)
    assert records[5].request_ids == (REQ3,)
    assert records[6].request_ids == ()
    assert records[7].request_ids == ()
    assert records[9].request_ids == (REQ4,)


def test_fixture_offset_line_in_utc(records):
    assert records[9].timestamp == datetime.datetime(2026, 1, 15, 8, 0, 11, tzinfo=UTC)


def test_fixture_filter_by_req_id(records):
    assert [i for i, r in enumerate(records) if matches_req_id(r, REQ1)] == [0, 1]
    assert [i for i, r in enumerate(records) if matches_req_id(r, REQ3)] == [3, 4, 5]
    assert [i for i, r in enumerate(records) if matches_req_id(r, REQ2.upper())] == [1]


def test_fixture_secrets_never_in_output(records):
    out = "\n".join(format_record(r) for r in records)
    assert "FAKE-not-a-secret" not in out
    assert "FAKEpass123" not in out
    assert len(out.splitlines()) == len(records)
    for line in out.splitlines():
        assert line.count(" | ") >= 4


# --------------------------------------------------------------------------
# AC11: linear-time regexes
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "[" * 100_000,
        "req-" * 100_000,
        "2026-01-01 10:00:00.000 1 INFO x " + "[" * 100_000,
        "2026-01-01 10:00:00.000 1 INFO x [" + "req-" * 100_000,
        "2026-01-01 10:00:00.000 1 INFO " + "a" * 100_000,
        "2026-01-01 10:00:00.000 " + " 1" * 50_000,
        "2026-01-01 10:00:00" + "0" * 100_000,
        "\x1b[" + "0" * 100_000,
        "\x1b]" + "x" * 100_000,
        "req-11111111-aaaa-4bbb-8ccc-" + "0" * 100_000,
    ],
)
def test_pathological_input_is_fast(line):
    start = time.monotonic()
    rec = _p(line)
    format_record(rec)
    assert time.monotonic() - start < 2.0
    assert len(rec.message) <= MAX_VALUE_LEN


@pytest.mark.parametrize("value", ["req-" * 100_000, "1" * 100_000 + "h"])
def test_pathological_validators_fast(value):
    start = time.monotonic()
    with pytest.raises(ValueError):
        validate_req_id(value)
    with pytest.raises(ValueError):
        parse_since(value)
    assert time.monotonic() - start < 2.0


# --------------------------------------------------------------------------
# purity
# --------------------------------------------------------------------------


def test_module_is_pure():
    source = inspect.getsource(normalize)
    for forbidden in ("subprocess", "import os", "open(", "socket", "paramiko"):
        assert forbidden not in source
