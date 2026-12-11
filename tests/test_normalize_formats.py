"""libvirt daemon and OVS/OVN vlog formats in ``normalize.parse_line``."""

import datetime
import re
import time
from pathlib import Path

import pytest

from ostack_agent import normalize
from ostack_agent.normalize import (
    MAX_LOG_MESSAGE_LEN,
    LogRecord,
    format_record,
    parse_line,
)

LOGS = Path(__file__).parent / "fixtures" / "rhosp" / "logs"
NODE = "overcloud-novacompute-0"
UTC = datetime.timezone.utc
JAKARTA = datetime.timezone(datetime.timedelta(hours=7))
REQ = "req-11111111-aaaa-4bbb-8ccc-000000000001"

LIBVIRT = (
    "2026-01-15 10:00:07.320+0000: 12345: error : qemuProcessReportLogError:2051 : "
    "internal error: qemu unexpectedly closed the monitor"
)
VLOG = "2026-01-15T10:00:07.320Z|00042|binding|INFO|Claiming lport 0000 for this chassis."


def _p(line, service="libvirt", tz=None):
    return parse_line(line, NODE, service, tz)


def _unrecognized(rec: LogRecord, raw: str) -> None:
    assert rec.timestamp is None
    assert rec.level == "-"
    assert rec.message == normalize._clean_message(raw)


# --------------------------------------------------------------------------
# AC1: libvirt daemon log
# --------------------------------------------------------------------------


def test_libvirt_basic_line():
    rec = _p(LIBVIRT)
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 7, 320000, tzinfo=UTC)
    assert rec.level == "ERROR"
    assert rec.message == (
        "qemuProcessReportLogError:2051 : internal error: qemu unexpectedly closed the monitor"
    )
    assert rec.request_ids == ()
    assert rec.node == NODE and rec.service == "libvirt"


@pytest.mark.parametrize(
    "offset, expected_hour",
    [("+0000", 10), ("+0700", 3), ("-0230", 12), ("+07:00", 3)],
)
def test_libvirt_explicit_offset_wins_over_tz(offset, expected_hour):
    line = f"2026-01-15 10:00:07.320{offset}: 1: info : f:1 : x"
    rec = _p(line, tz=JAKARTA)
    assert rec.timestamp.hour == expected_hour
    assert rec.timestamp.tzinfo == UTC


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("debug", "DEBUG"),
        ("info", "INFO"),
        ("warning", "WARNING"),
        ("error", "ERROR"),
        ("ERROR", "ERROR"),
        ("Warning", "WARNING"),
        ("dEbUg", "DEBUG"),
    ],
)
def test_libvirt_levels_any_case(raw, expected):
    rec = _p(f"2026-01-15 10:00:07.320+0000: 1: {raw} : f:1 : x")
    assert rec.level == expected


def test_libvirt_message_without_function_kept_whole():
    rec = _p("2026-01-15 10:00:05.101+0000: 12345: info : libvirt version: 9.0.0")
    assert rec.level == "INFO"
    assert rec.message == "libvirt version: 9.0.0"


def test_libvirt_request_id_in_message_not_collected():
    rec = _p(f"2026-01-15 10:00:07.320+0000: 1: error : f:1 : {REQ}")
    assert rec.level == "ERROR"
    assert rec.request_ids == ()


# --------------------------------------------------------------------------
# AC2: OVS/OVN vlog
# --------------------------------------------------------------------------


def test_vlog_basic_line():
    rec = _p(VLOG, service="ovn-controller")
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 7, 320000, tzinfo=UTC)
    assert rec.level == "INFO"
    assert rec.message == "binding: Claiming lport 0000 for this chassis."
    assert rec.request_ids == ()


def test_vlog_z_is_utc_even_with_tz():
    rec = _p(VLOG, tz=JAKARTA)
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 7, 320000, tzinfo=UTC)


def test_vlog_without_zone_read_in_tz():
    rec = _p("2026-01-15T10:00:07.320|00042|binding|INFO|x", tz=JAKARTA)
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 3, 0, 7, 320000, tzinfo=UTC)
    rec = _p("2026-01-15T10:00:07|00042|binding|INFO|x")
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("DBG", "DEBUG"),
        ("INFO", "INFO"),
        ("WARN", "WARNING"),
        ("ERR", "ERROR"),
        ("EMER", "CRITICAL"),
    ],
)
def test_vlog_levels(raw, expected):
    rec = _p(f"2026-01-15T10:00:07.320Z|00001|mod|{raw}|x")
    assert rec.level == expected


def test_vlog_sequence_dropped_and_empty_text():
    rec = _p("2026-01-15T10:00:07.320Z|99999|reconnect|INFO|")
    assert rec.level == "INFO"
    assert rec.message == "reconnect:"
    assert "99999" not in rec.message


def test_vlog_pipes_in_text_kept():
    rec = _p("2026-01-15T10:00:07.320Z|00001|mod|ERR|a|b|c")
    assert rec.level == "ERROR"
    assert rec.message == "mod: a|b|c"


def test_vlog_request_id_in_text_not_collected():
    rec = _p(f"2026-01-15T10:00:07.320Z|00001|mod|ERR|{REQ}")
    assert rec.request_ids == ()


# --------------------------------------------------------------------------
# R4-2: vlog module with a thread suffix (``pinctrl(ovn_pinctrl0)``)
# --------------------------------------------------------------------------

PINCTRL = (
    "2026-01-15T10:00:07.320Z|14604|pinctrl(ovn_pinctrl0)|INFO|DHCPACK 02:00:00:00:00:01 192.0.2.50"
)


def test_vlog_thread_suffix_basic_line():
    rec = _p(PINCTRL, service="ovn-controller")
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 7, 320000, tzinfo=UTC)
    assert rec.level == "INFO"
    assert rec.message == "pinctrl(ovn_pinctrl0): DHCPACK 02:00:00:00:00:01 192.0.2.50"
    assert rec.request_ids == ()
    assert format_record(rec) == (
        f"2026-01-15T10:00:07.320Z | {NODE} | ovn-controller | INFO | "
        "pinctrl(ovn_pinctrl0): DHCPACK 02:00:00:00:00:01 192.0.2.50"
    )


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("DBG", "DEBUG"),
        ("INFO", "INFO"),
        ("WARN", "WARNING"),
        ("ERR", "ERROR"),
        ("EMER", "CRITICAL"),
    ],
)
def test_vlog_thread_suffix_levels(raw, expected):
    rec = _p(f"2026-01-15T10:00:07.320Z|00001|pinctrl(ovn_pinctrl0)|{raw}|x")
    assert rec.level == expected
    assert rec.message == "pinctrl(ovn_pinctrl0): x"


def test_vlog_thread_suffix_without_zone_read_in_tz():
    rec = _p("2026-01-15T10:00:07.320|00001|pinctrl(ovn_pinctrl0)|INFO|x", tz=JAKARTA)
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 3, 0, 7, 320000, tzinfo=UTC)
    assert rec.level == "INFO"
    rec = _p("2026-01-15T10:00:07|00001|pinctrl(ovn_pinctrl0)|INFO|x")
    assert rec.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 7, tzinfo=UTC)


@pytest.mark.parametrize(
    "module", ["a(b)", "ovs-rcu(urcu5)", "x.y(t_1-2.z)", "A9(Z0)", "stopwatch(stopwatch0)"]
)
def test_vlog_thread_suffix_character_class(module):
    rec = _p(f"2026-01-15T10:00:07.320Z|00001|{module}|ERR|text")
    assert rec.level == "ERROR"
    assert rec.message == f"{module}: text"


@pytest.mark.parametrize(
    "module",
    [
        "pinctrl()",
        "pinctrl(a)(b)",
        "pinctrl(a",
        "pinctrl)a(",
        "(a)",
        "pinctrl (a)",
        "pinctrl(a b)",
        "pinctrl(a|b)",
        "pinctrl(a)b",
        "pinctrl((a))",
        "pinctrl(a))",
        "pinctrl(a)\t",
        "pinctrl(a) ",
        " pinctrl(a)",
    ],
)
def test_vlog_malformed_thread_suffix_unrecognized(module):
    line = f"2026-01-15T10:00:07.320Z|14604|{module}|INFO|DHCPACK 02:00:00:00:00:01"
    _unrecognized(_p(line), line)


@pytest.mark.parametrize(
    "line, message",
    [
        (VLOG, "binding: Claiming lport 0000 for this chassis."),
        ("2026-01-15T10:00:01.010Z|00002|reconnect|INFO|connecting...", "reconnect: connecting..."),
        ("2026-01-15T10:00:01.000Z|00001|vlog|INFO|opened", "vlog: opened"),
        ("2026-01-15T10:00:09.000Z|00047|main|WARN|m", "main: m"),
    ],
)
def test_vlog_plain_modules_unchanged(line, message):
    assert _p(line).message == message


# --------------------------------------------------------------------------
# AC3: oslo first; an oslo match never reaches another parser
# --------------------------------------------------------------------------


def test_oslo_line_unchanged():
    rec = _p(f"2026-01-15 10:00:01.101 7 INFO nova.compute.manager [{REQ} u p - - -] msg")
    assert rec.level == "INFO"
    assert rec.message == f"nova.compute.manager [{REQ} u p - - -] msg"
    assert rec.request_ids == (REQ,)


def test_oslo_match_with_bad_level_does_not_fall_through(monkeypatch):
    called = []

    class _Spy:
        def fullmatch(self, text):
            called.append(text)
            return None

    monkeypatch.setattr(normalize, "_LIBVIRT_RE", _Spy())
    monkeypatch.setattr(normalize, "_VLOG_RE", _Spy())
    line = "2026-01-15 10:00:01.101 7 BOGUS x : y|INFO|z"
    rec = _p(line)
    _unrecognized(rec, line)
    rec = _p("2026-13-15 10:00:01.101 7 INFO x")
    assert rec.timestamp is None
    assert called == []


def test_vlog_not_tried_for_libvirt_match(monkeypatch):
    class _Boom:
        def fullmatch(self, text):
            raise AssertionError("vlog parser reached")

    monkeypatch.setattr(normalize, "_VLOG_RE", _Boom())
    assert _p(LIBVIRT).level == "ERROR"
    line = "2026-01-15 10:00:07.320+0000: 1: notice : f:1 : x"
    _unrecognized(_p(line), line)


# --------------------------------------------------------------------------
# AC4: malformed lines are unrecognized, never dropped
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        # libvirt: level outside the table
        "2026-01-15 10:00:07.320+0000: 1: notice : f:1 : x",
        "2026-01-15 10:00:07.320+0000: 1: critical : f:1 : x",
        # libvirt: invalid date / time
        "2026-13-15 10:00:07.320+0000: 1: error : f:1 : x",
        "2026-02-30 10:00:07.320+0000: 1: error : f:1 : x",
        "2026-01-15 25:00:07.320+0000: 1: error : f:1 : x",
        # libvirt: offset out of range
        "2026-01-15 10:00:07.320+2400: 1: error : f:1 : x",
        "2026-01-15 10:00:07.320+0099: 1: error : f:1 : x",
        "2026-01-15 10:00:07.320-9959: 1: error : f:1 : x",
        # libvirt: missing / extra fields
        "2026-01-15 10:00:07.320+0000: 1: error: f:1 : x",
        "2026-01-15 10:00:07.320+0000: 1: error",
        "2026-01-15 10:00:07.320+0000: error : f:1 : x",
        "2026-01-15 10:00:07.320: 1: error : f:1 : x",
        "2026-01-15 10:00:07+0000: 1: error : f:1 : x",
        "2026-01-15 10:00:07.320+0000: 1: 2: error : f:1 : x",
        # vlog: level outside the table / wrong case
        "2026-01-15T10:00:07.320Z|00001|mod|NOTICE|x",
        "2026-01-15T10:00:07.320Z|00001|mod|info|x",
        "2026-01-15T10:00:07.320Z|00001|mod|WARNING|x",
        # vlog: invalid date / time
        "2026-13-15T10:00:07.320Z|00001|mod|INFO|x",
        "2026-01-15T10:61:07.320Z|00001|mod|INFO|x",
        # vlog: missing / extra fields
        "2026-01-15T10:00:07.320Z|00001|mod|x",
        "2026-01-15T10:00:07.320Z|00001|INFO",
        "2026-01-15T10:00:07.320Z|mod|INFO|x",
        "2026-01-15T10:00:07.320Z|00001|INFO|mod|INFO|x",
        "2026-01-15T10:00:07.320Z|00001||INFO|x",
        "2026-01-15T10:00:07.320+0000|00001|mod|INFO|x",
        "2026-01-15 10:00:07.320Z|00001|mod|INFO|x",
    ],
)
def test_malformed_lines_are_unrecognized(line):
    _unrecognized(_p(line), line)


def test_malformed_line_keeps_request_ids_from_anywhere():
    line = f"2026-01-15T10:00:07.320Z|00001|mod|NOTICE|{REQ}"
    rec = _p(line)
    assert rec.level == "-"
    assert rec.request_ids == (REQ,)


# --------------------------------------------------------------------------
# AC5: linear time, cleaning and redaction
# --------------------------------------------------------------------------

_LV = "2026-01-15 10:00:07.320+0000: "
_VL = "2026-01-15T10:00:07.320Z|"


@pytest.mark.parametrize(
    "line",
    [
        "|" * 100_000,
        _VL + "|" * 100_000,
        _VL + "1|" * 50_000,
        _VL + "00001|" + "a|" * 50_000,
        _VL + "00001|mod|" + "INFO|" * 20_000,
        _VL + "00001|" + "a" * 100_000,
        ": " * 50_000,
        _LV + ": " * 50_000,
        _LV + "1: " * 30_000,
        _LV + "1: error " * 10_000,
        _LV + "1: error : " * 10_000,
        _LV + "1: " + "e" * 100_000,
        "2026-01-15 10:00:07." + "0" * 100_000,
        "2026-01-15T10:00:07." + "0" * 100_000,
        _VL + "00001|a(" + "a" * 100_000,
        _VL + "00001|a(" + "a" * 100_000 + "|INFO|x",
        _VL + "00001|" + "a" * 50_000 + "(" * 50_000,
        _VL + "00001|" + "a" * 50_000 + "(" * 50_000 + "|INFO|x",
        _VL + "00001|" + "a(a)" * 25_000 + "|INFO|x",
        _VL + "00001|" + "(" * 50_000 + ")" * 50_000 + "|INFO|x",
    ],
)
def test_pathological_lines_are_fast(line):
    start = time.monotonic()
    rec = _p(line)
    format_record(rec)
    assert time.monotonic() - start < 1.0
    assert len(rec.message) <= MAX_LOG_MESSAGE_LEN


def test_long_message_clipped_and_cleaned():
    libvirt = _p(f"{_LV}1: error : f:1 : \x1b[31mred\x1b[0m " + "x" * 5000)
    vlog = _p(f"{_VL}00001|mod|ERR|\x07bell " + "y" * 5000)
    for rec in (libvirt, vlog):
        assert rec.level == "ERROR"
        assert len(rec.message) <= MAX_LOG_MESSAGE_LEN
        assert "\x1b" not in rec.message and "\x07" not in rec.message


@pytest.mark.parametrize(
    "line",
    [
        f"{_LV}1: debug : virSecretDefParse:200 : password=FAKE-not-a-secret",
        f"{_VL}00001|main|INFO|password=FAKE-not-a-secret",
        f"{_VL}00001|pinctrl(x)|INFO|password=FAKE-not-a-secret",
        f"{_VL}00001|pinctrl(ovn_pinctrl0)|DBG|ssl key password=FAKE-not-a-secret",
    ],
)
def test_secret_masked_in_message_and_formatted_line(line):
    rec = _p(line)
    assert rec.level in ("DEBUG", "INFO")
    assert "FAKE-not-a-secret" not in rec.message
    out = format_record(rec)
    assert "FAKE-not-a-secret" not in out
    assert "password=***" in out


# --------------------------------------------------------------------------
# AC6: fixtures end to end
# --------------------------------------------------------------------------


def _lines(name):
    return (LOGS / name).read_text(encoding="utf-8").splitlines()


def test_libvirt_fixture_end_to_end():
    records = [parse_line(line, NODE, "libvirt") for line in _lines("libvirt.log")]
    assert [r.level for r in records] == [
        "INFO",
        "INFO",
        "WARNING",
        "ERROR",
        "ERROR",
        "DEBUG",
        "-",
        "-",
    ]
    assert all(r.request_ids == () for r in records)
    # +0100 offset converted to UTC.
    assert records[4].timestamp == datetime.datetime(2026, 1, 15, 10, 0, 8, tzinfo=UTC)
    out = [format_record(r) for r in records]
    assert out[3] == (
        f"2026-01-15T10:00:07.320Z | {NODE} | libvirt | ERROR | "
        "qemuProcessReportLogError:2051 : internal error: qemu unexpectedly closed the monitor"
    )
    assert out[7].startswith(f"- | {NODE} | libvirt | - | qemu-kvm: -chardev")
    joined = "\n".join(out)
    assert "FAKE-libvirt-not-a-secret" not in joined
    for line in out:
        assert line.count(" | ") >= 4


def test_ovn_controller_fixture_end_to_end():
    records = [parse_line(line, NODE, "ovn-controller") for line in _lines("ovn-controller.log")]
    assert [r.level for r in records] == [
        "INFO",
        "INFO",
        "INFO",
        "WARNING",
        "ERROR",
        "DEBUG",
        "CRITICAL",
        "INFO",
        "-",
        "INFO",
    ]
    assert all(r.request_ids == () for r in records)
    out = [format_record(r) for r in records]
    assert out[2] == (
        f"2026-01-15T10:00:07.320Z | {NODE} | ovn-controller | INFO | "
        "binding: Claiming lport 00000000-0000-4000-8000-000000000001 for this chassis."
    )
    # The oslo line in the same file is parsed as oslo (logger kept, no module prefix).
    assert out[9] == (
        f"2026-01-15T10:00:10.000Z | {NODE} | ovn-controller | INFO | "
        "neutron.agent.ovn.metadata.agent [-] oslo line in the same file"
    )
    joined = "\n".join(out)
    assert "FAKE-ovn-not-a-secret" not in joined
    for line in out:
        assert line.count(" | ") >= 4


def test_ovn_controller_pinctrl_fixture_end_to_end():
    lines = _lines("ovn-controller-pinctrl.log")
    records = [parse_line(line, NODE, "ovn-controller") for line in lines]
    assert [r.level for r in records] == [
        "INFO",
        "INFO",
        "INFO",
        "INFO",
        "WARNING",
        "INFO",
        "INFO",
    ]
    assert all(r.timestamp is not None for r in records)
    assert all(r.request_ids == () for r in records)
    pinctrl = [r for r in records if r.message.startswith("pinctrl(ovn_pinctrl0): ")]
    assert len(pinctrl) >= 3
    assert {r.level for r in pinctrl} >= {"INFO", "WARNING"}
    out = [format_record(r) for r in records]
    assert out[3] == (
        f"2026-01-15T10:00:07.320Z | {NODE} | ovn-controller | INFO | "
        "pinctrl(ovn_pinctrl0): DHCPACK 02:00:00:00:00:01 192.0.2.50"
    )
    joined = "\n".join(out)
    assert "FAKE-pinctrl-not-a-secret" not in joined
    assert "password=***" in joined


def test_ovn_controller_pinctrl_fixture_is_scrubbed():
    text = (LOGS / "ovn-controller-pinctrl.log").read_text(encoding="utf-8")
    for addr in re.findall(r"\b[0-9]{1,3}(?:\.[0-9]{1,3}){3}\b", text):
        assert addr.startswith("192.0.2."), addr
    for mac in re.findall(r"\b[0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}\b", text):
        assert mac.lower().startswith("02:00:"), mac
    for host in re.findall(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}", text):
        assert host.endswith(".example.invalid"), host


def test_module_docstring_names_three_formats():
    doc = normalize.__doc__ or ""
    for word in ("oslo.log", "libvirt", "vlog"):
        assert word in doc
