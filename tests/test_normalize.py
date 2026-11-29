import dataclasses
import datetime
import inspect
import time
from pathlib import Path

import pytest

from ostack_agent import normalize
from ostack_agent.normalize import (
    CLIP_MARKER,
    MAX_LOG_MESSAGE_LEN,
    WITHHELD,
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
    out = format_record(rec)
    unrec = _p(f"    password=ab{ctrl}cd next")
    assert "cd" not in rec.message.replace("next", "")
    assert "cd" not in unrec.message.replace("next", "")
    if ctrl == "\x1b":
        # ESC c is a two-byte escape (RIS): the line is withheld, fail closed.
        assert rec.message.endswith(WITHHELD) and unrec.message.endswith(WITHHELD)
        return
    assert "password=*** next" in rec.message
    assert "password=*** next" in out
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


# A control character right BEFORE a sensitive key must not glue the key to
# the previous word (``a\x0bpassword=zz`` -> ``apassword=zz`` escaped
# redaction because ``apassword`` is not a sensitive key name).
LEADING_CTRL_CASES = [
    ("x\x0bpassword=zz", "zz"),
    ("x\x00token: abc", "abc"),
    ("x\u2028secret=abc", "abc"),
    ("x\x85password=zz", "zz"),
    ("x\x1b[0mpassword=zz", "zz"),
    ("x\u200bpassword=zz", "zz"),
    ("x\x0b--password zz", "zz"),
    ("x\x0bAuthorization: Bearer abc", "abc"),
    ("x\x0bX-Auth-Token: abc", "abc"),
    ("x\x0brabbit://u:abc@h:5672/", "abc"),
    ("x\x0bgAAAAA" + "B" * 50, "B" * 20),
    ("x\x0bAQ" + "C" * 36 + "==", "C" * 20),
    # Control char in or after the auth scheme word (fix round 1).
    ("Authorization: Bearer \x0bTOKEN9", "TOKEN9"),
    ("Authorization: Be\x0barer TOKEN9", "TOKEN9"),
    ("Proxy-Authorization: Basic \x0bTOKEN9", "TOKEN9"),
    ("Authorization: Token\x00 TOKEN9", "TOKEN9"),
    ("Authorization: Bearer\u2028TOKEN9", "TOKEN9"),
    ("Authorization: Bearer \x1b[0mTOKEN9", "TOKEN9"),
    ("Authorization: Bearer \xa0TOKEN9", "TOKEN9"),
    ("Authorization: Bearer \u200bTOKEN9", "TOKEN9"),
    ("Authorization: Bearer \x85TOKEN9", "TOKEN9"),
    ("X-Auth-Token:\x0b TOKEN9", "TOKEN9"),
    # Sensitive key inside a URL password right after a control char.
    ("rabbit://u:Pw1\x0bpassword=Pw2@h:5672/", "Pw1"),
]


def test_leading_control_char_bare_line_is_masked():
    rec = parse_line("a\x0bpassword=zz", NODE, SVC)
    assert "zz" not in rec.message
    assert "zz" not in format_record(rec)


@pytest.mark.parametrize("ctrl", CTRL_CHARS)
def test_leading_control_char_any_kind_is_masked(ctrl):
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] a{ctrl}password=zz9 next")
    assert "zz9" not in rec.message
    assert "zz9" not in format_record(rec)
    # Escape sequences near a key fragment withhold the rest of the line.
    assert rec.message.endswith(("password=*** next", WITHHELD))


@pytest.mark.parametrize("text, secret", LEADING_CTRL_CASES)
def test_leading_control_char_before_secret_is_masked(text, secret):
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] {text} done")
    assert secret not in rec.message
    assert secret not in format_record(rec)
    assert rec.message.endswith(("done", WITHHELD))
    unrec = _p(f"   {text} done")
    assert secret not in unrec.message
    assert secret not in format_record(unrec)


@pytest.mark.parametrize("ctrl", CTRL_CHARS)
def test_control_char_inside_key_is_masked(ctrl):
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] pass{ctrl}word=abcd next")
    assert "abcd" not in rec.message
    assert "abcd" not in format_record(rec)


@pytest.mark.parametrize("ctrl", CTRL_CHARS)
def test_several_control_chars_inside_value_are_masked(ctrl):
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] password=ab{ctrl}cd{ctrl}ef next")
    assert "cd" not in rec.message and "ef" not in rec.message
    # ESC c / ESC e are two-byte escapes: the line is withheld, fail closed.
    assert rec.message.endswith(("password=*** next", WITHHELD))


@pytest.mark.parametrize("ctrl", CTRL_CHARS)
def test_control_char_inside_fernet_token_is_masked(ctrl):
    token = "gAAAAA" + "B" * 45 + ctrl + "D" * 30
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] tok {token} next")
    assert "B" * 10 not in rec.message and "D" * 10 not in rec.message
    assert rec.message.endswith(("*** next", WITHHELD))


def test_quoted_mask_followed_by_control_char_keeps_text():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] password='ab'\x0bvisible")
    assert rec.message == "x [-] password='***'visible"


# Fuzz: every control-character kind at every position of several secret
# lines; no 3-character piece of the secret may ever show up.
FUZZ_VALUE = "QZXQZXQZXQ"
FUZZ_LINES = [
    "password=" + FUZZ_VALUE,
    "Authorization: Bearer " + FUZZ_VALUE,
    "Proxy-Authorization: Basic " + FUZZ_VALUE,
    "Authorization: " + FUZZ_VALUE,
    "X-Auth-Token: " + FUZZ_VALUE,
    "transport_url=rabbit://user:" + FUZZ_VALUE + "@h:5672/",
    "--os-password " + FUZZ_VALUE,
    '"token": "' + FUZZ_VALUE + '"',
    "auth_token=" + FUZZ_VALUE,
    "gAAAAA" + "QZX" * 15,
    "AQ" + "QZX" * 12 + "==",
]
FUZZ_PIECES = ("QZX", "ZXQ", "XQZ")


def _fuzz_leaks(text):
    return [piece for piece in FUZZ_PIECES if piece in text]


# Escape sequences whose final byte (CSI/nF) can be the next character of
# the line, e.g. the first letter of a key: ``a\x1b[1password`` must not
# become ``aassword``, ``\x1b(Bpassword`` must not become ``(Bpassword``.
ESC_SEQUENCES = [
    "\x1b[1",  # CSI whose final byte is the next char
    "\x1b[38;5;1",
    "\x1b[1;31\x1b",  # unterminated CSI then a lone ESC
    "\x1b(",  # nF whose final byte is the next char
    "\x1b)",
    "\x1b#",
    "\x1b(B",  # complete nF sequences
    "\x1b)0",
    "\x1b#8",
    "\x1b(\x1b[0m",  # nF intro without final byte, then another escape
    "\x1b)\x1b[1m",
    "\x1b#\x1b[0m",
    "\x1b[0m",  # complete CSI
    # Two-byte Fp/Fe/Fs escapes, and the same intro whose second byte is
    # the next char of the line when it is a letter (ESC c, ESC n).
    "\x1b7",
    "\x1b8",
    "\x1b=",
    "\x1b>",
    "\x1bc",
    "\x1b`",
    "\x1b~",
    "\x1b|",
    "\x1bn",
    "\x1bM",
]

ESC_KEY_CASES = [
    "a\x1b[1password=zz9q",
    "\x1b(Bpassword=zz9q",
    "a\x1b[1;31\x1bpassword=zz9q",
    "\x1b[38;5;1password=zz9q",
    "\x1b)0password=zz9q",
    "\x1b#8password=zz9q",
    "a\x1b(password=zz9q",
    "a\x1b(ppassword=zz9q",
    "\x1b7password=zz9q",
    "p\x1b8assword=zz9q",
    "\x1bcpassword=zz9q",
    "pa\x1b=ssword=zz9q",
    "\x1b>password=zz9q",
    "\x1b`password=zz9q",
    "\x1b~password=zz9q",
    "\x1b|password=zz9q",
    "\x1bnpassword=zz9q",
    "a\x1bpassword=zz9q",  # ESC p: final byte is the first letter of the key
]


@pytest.mark.parametrize(
    "seq",
    ["\x1b7", "\x1b8", "\x1b=", "\x1b>", "\x1bc", "\x1b`", "\x1b~", "\x1b|", "\x1bn"]
    + ["\x1bM", "\x1b_", "\x1b0"],
)
def test_ansi_re_matches_two_byte_escapes(seq):
    match = normalize._ANSI_RE.match(seq + "rest")
    assert match is not None and match.group(0) == seq


def test_ansi_re_csi_and_osc_take_precedence():
    assert normalize._ANSI_RE.match("\x1b[31mx").group(0) == "\x1b[31m"
    assert normalize._ANSI_RE.match("\x1b]0;t\x07x").group(0) == "\x1b]0;t\x07"


@pytest.mark.parametrize("text", ESC_KEY_CASES)
def test_escape_final_byte_cannot_hide_key(text):
    for line in (
        f"2026-01-01 10:00:00.000 1 INFO x [-] {text} done",
        f"2026-01-01 10:00:00.000 1 INFO x [-] a {text} done",
        text,
        f"   {text} done",
    ):
        rec = _p(line)
        assert "zz9q" not in rec.message, (repr(line), rec.message)
        assert "zz9q" not in format_record(rec), repr(line)
        assert "\x1b" not in rec.message
    assert "zz9q" not in normalize._clean(text)


@pytest.mark.parametrize("seq", ["\x1b(B", "\x1b)0", "\x1b#8", "\x1b(0", "\x1b%G", "\x1b ~"])
def test_ansi_re_matches_nf_escapes(seq):
    match = normalize._ANSI_RE.match(seq + "rest")
    assert match is not None and match.group(0) == seq


@pytest.mark.parametrize("seq", ["\x1b(", "\x1b)", "\x1b#", "\x1b%", "\x1b ("])
def test_ansi_re_matches_unfinished_nf_escapes(seq):
    # An nF intro followed by another ESC or the end of the line is still
    # one (non-SGR) escape sequence.
    for after in ("\x1b[0m", ""):
        match = normalize._ANSI_RE.match(seq + after)
        assert match is not None and match.group(0) == seq


UNFINISHED_NF_CASES = [
    ("password\x1b(\x1b[0m=zz9q", "zz9q"),
    ("password=\x1b(\x1b[0mzz9q", "zz9q"),
    ("--os-password \x1b(\x1b[0mQZXZXQXQZ", "QZXZXQXQZ"),
    ("Authorization\x1b(\x1b[0m: QZXZXQXQZ", "QZXZXQXQZ"),
    ('"token": \x1b(\x1b[0m"QZXZXQXQZ"', "QZXZXQXQZ"),
    ("transport_url=rabbit:\x1b(\x1b[0m//user:QZXZXQXQZ@h:5672/", "QZXZXQXQZ"),
    ("password\x1b)\x1b[1m=zz9q", "zz9q"),
    ("password\x1b#\x1b[0m=zz9q", "zz9q"),
]


@pytest.mark.parametrize("text, secret", UNFINISHED_NF_CASES)
def test_unfinished_nf_escape_cannot_glue_key(text, secret):
    assert secret not in normalize._clean(text)
    for line in (
        f"2026-01-01 10:00:00.000 1 INFO x [-] {text}",
        f"2026-01-01 10:00:00.000 1 INFO x [-] a {text} done",
    ):
        rec = _p(line)
        out = format_record(rec)
        assert secret not in rec.message, (repr(line), rec.message)
        assert secret not in out, (repr(line), out)
        assert rec.message.endswith(WITHHELD)
        assert "\x1b" not in out


def test_unfinished_nf_escape_at_end_of_line_is_withheld():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] ok password=zz9q\x1b(")
    assert rec.message == "x [-] ok " + WITHHELD
    assert normalize._clean("ok done\x1b(") == "ok " + WITHHELD


def test_non_sgr_escape_withholds_rest_of_line():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] ok \x1b(Bplain\x1b)0 text\x1b#8")
    assert rec.message == "x [-] ok " + WITHHELD
    assert "\x1b" not in format_record(rec)


def test_colored_line_keeps_plain_text():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] \x1b[0;32mINFO\x1b[0m service started ok")
    assert rec.message == "x [-] INFO service started ok"
    assert "\x1b" not in format_record(rec)
    assert normalize._clean("\x1b[0;32mINFO\x1b[0m ready") == "INFO ready"


# 8-bit C1 escapes (CSI 0x9B, OSC 0x9D), backspace, and printable but
# invisible characters that must be treated as holes.
C1_SEQUENCES = ["\x9b", "\x9b1", "\x9b1;2", "\x9b0m", "\x9d", "\x9d0;t\x9c", "\x9d0;t\x07"] + [
    intro + body for intro in "\x90\x98\x9e\x9f" for body in ("", "x\x9c")
]
INVISIBLE_CHARS = (
    ["\u034f", "\u115f", "\u1160", "\u17b4", "\u17b5", "\u3164", "\uffa0"]
    + [chr(code) for code in range(0x180B, 0x1810)]
    + [chr(code) for code in range(0xFE00, 0xFE10)]
    + ["\U000e0100", "\U000e0150", "\U000e01ef"]  # Variation Selectors Supplement (sample)
)
NEW_HIDDEN = C1_SEQUENCES + ["\x08"] + INVISIBLE_CHARS


@pytest.mark.parametrize("ctrl", CTRL_CHARS + ESC_SEQUENCES + NEW_HIDDEN)
@pytest.mark.parametrize("secret_line", FUZZ_LINES)
def test_fuzz_control_char_at_every_position(ctrl, secret_line):
    for pos in range(len(secret_line) + 1):
        text = secret_line[:pos] + ctrl + secret_line[pos:]
        lines = [
            f"2026-01-01 10:00:00.000 1 INFO x [-] a {text} done",
            f"2026-01-01 10:00:00.000 1 INFO x [-] {text}",
            f"  a {text} done",
        ]
        if pos == 0:
            # Control char glued between a word and the secret line.
            lines.append(f"2026-01-01 10:00:00.000 1 INFO x [-] a{text} done")
        for line in lines:
            rec = _p(line)
            out = format_record(rec)
            assert not _fuzz_leaks(rec.message), (repr(line), rec.message)
            assert not _fuzz_leaks(out), (repr(line), out)


# A hidden character between ESC and the rest of an escape must not stop
# the escape from being recognised: removed, it would glue the tail of the
# escape to the key (``\x1b\x0b7password=v`` -> ``7password=v``).
ESC_FILLERS = ["\x00", "\x0b", "\r", "\u200b", "\xa0", "\x1b", "\t", "\x1b\x0b"]

ESC_FILLER_CASES = [
    ("\x1b\x0b7password=zz9q", "zz9q"),
    ("\x1b\x007password=zz9q", "zz9q"),
    ("x \x1b\u200b7password=zz9q", "zz9q"),
    ("\x1b\x0b(Bpassword=zz9q", "zz9q"),
    ("\x1b\x0b[1password=zz9q", "zz9q"),
    ("\x1b\x0b[38;5;1password=zz9q", "zz9q"),
    ("\x1b\x0b#8password=zz9q", "zz9q"),
    ("a\x1b\x00[1token=zz9q", "zz9q"),
    ("\x1b\x0b7Authorization: Bearer tok123", "tok123"),
    ("\x1b\r7password=zz9q", "zz9q"),
    ("\x1b\xa07password=zz9q", "zz9q"),
    ("\x1b\x1b\x0b7password=zz9q", "zz9q"),
    ("\x1b\t7password=zz9q", "zz9q"),
    ("\x1b\x0b7token=zz9q", "zz9q"),
    ("\x1b\x0b7secret=zz9q", "zz9q"),
    ("\x1b\x0b7password: zz9q", "zz9q"),
    ('\x1b\x0b7"password": zz9q', "zz9q"),
    ("\x1b\u200b[1;31\x1b\x0bpassword=zz9q", "zz9q"),
]


@pytest.mark.parametrize("text, secret", ESC_FILLER_CASES)
def test_hidden_char_inside_escape_cannot_hide_key(text, secret):
    for line in (
        f"2026-01-01 10:00:00.000 1 INFO x [-] {text} done",
        f"2026-01-01 10:00:00.000 1 INFO x [-] a{text} done",
        text,
        f"   {text} done",
    ):
        rec = _p(line)
        assert secret not in rec.message, (repr(line), rec.message)
        assert secret not in format_record(rec), repr(line)
    assert secret not in normalize._clean(text)


def test_colored_line_with_hidden_char_inside_sgr_stays_readable():
    assert normalize._clean("\x1b\x0b[0;32mINFO\x1b\u200b[0m nova started") == "INFO nova started"


@pytest.mark.parametrize("filler", ESC_FILLERS)
@pytest.mark.parametrize("seq", ESC_SEQUENCES)
def test_fuzz_escape_with_filler_at_every_position(seq, filler):
    ctrl = seq[0] + filler + seq[1:]
    for secret_line in FUZZ_LINES[:2] + FUZZ_LINES[7:9]:
        for pos in range(len(secret_line) + 1):
            text = secret_line[:pos] + ctrl + secret_line[pos:]
            lines = [f"2026-01-01 10:00:00.000 1 INFO x [-] a {text} done", f"  {text}"]
            if pos == 0:
                lines.append(f"2026-01-01 10:00:00.000 1 INFO x [-] a{text} done")
            for line in lines:
                rec = _p(line)
                assert not _fuzz_leaks(rec.message), (repr(line), rec.message)
                assert not _fuzz_leaks(format_record(rec)), repr(line)


@pytest.mark.parametrize("secret_line", FUZZ_LINES)
def test_fuzz_two_control_chars(secret_line):
    for first in range(len(secret_line) + 1):
        for second in range(first, len(secret_line) + 1):
            text = (
                secret_line[:first]
                + "\x0b"
                + secret_line[first:second]
                + "\x00"
                + secret_line[second:]
            )
            rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] a\x0c{text} done")
            assert not _fuzz_leaks(rec.message), (repr(text), rec.message)


C1_CASES = [
    "pass\x90x\x9cword=zz9q",
    "password\x90x\x9c=zz9q",
    "pass\x98x\x9cword=zz9q",
    "password\x98x\x9c=zz9q",
    "pass\x9ex\x9cword=zz9q",
    "password\x9ex\x9c=zz9q",
    "pass\x9fx\x9cword=zz9q",
    "password\x9fx\x9c=zz9q",
    "\x9fx\x07password=zz9q",
    "password\x9b1=zz9q",
    "\x9b1password=zz9q",
    "pass\x9b1;2word=zz9q",
    "a\x9b1password=zz9q",
    "password\x9d1=zz9q",
    "\x9d0;x\x9cpassword=zz9q",
    "pass\x9d0;x\x07word=zz9q",
]


@pytest.mark.parametrize("text", C1_CASES)
def test_8bit_csi_and_osc_are_non_sgr_escapes(text):
    for line in (text, f"ok {text} done", f"2026-01-01 10:00:00.000 1 INFO x [-] ok {text}"):
        rec = _p(line)
        assert "zz9q" not in rec.message, (repr(line), rec.message)
        assert "zz9q" not in format_record(rec)
        assert rec.message.endswith(WITHHELD)
        assert not any(ch in rec.message for ch in "\x90\x98\x9b\x9c\x9d\x9e\x9f")
        assert "x=" not in rec.message and "xword" not in rec.message
    assert normalize._clean(f"keep {text}") == "keep " + WITHHELD


@pytest.mark.parametrize(
    "seq",
    ["\x9b1m", "\x9b38;5;1H", "\x9d0;title\x9c", "\x9d0;t\x1b\\"]
    + ["\x90x\x9c", "\x98x\x9c", "\x9ex\x07", "\x9fx\x1b\\", "\x9f"],
)
def test_ansi_re_matches_8bit_escapes(seq):
    assert normalize._ANSI_RE.fullmatch(seq)


@pytest.mark.parametrize(
    "text", ["pa\x08assword=zz9q", "password\x08=zz9q", "password=z\x08zz9q", "\x08password=zz9q"]
)
def test_backspace_withholds_from_its_token(text):
    assert normalize._clean(text) == WITHHELD
    assert normalize._clean(f"keep this {text} tail") == "keep this " + WITHHELD
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] ok {text}")
    assert rec.message == "x [-] ok " + WITHHELD
    assert "zz9q" not in format_record(rec)


def test_backspace_before_escape_withholds_from_backspace():
    assert normalize._clean("a b\x08c d \x1b(Bx") == "a " + WITHHELD
    assert normalize._clean("a \x1b[0mb c\x08d") == "a b " + WITHHELD


INVISIBLE_SECRET_LINES = [
    ("password=zz9q", "zz9q"),
    ("Authorization: Bearer tok9zz", "tok9zz"),
    ("rabbit://u:pw9zz@h:5672/", "pw9zz"),
    ("X-Auth-Token: tok9zz", "tok9zz"),
]


@pytest.mark.parametrize("hidden", INVISIBLE_CHARS)
@pytest.mark.parametrize("line, secret", INVISIBLE_SECRET_LINES)
def test_invisible_printable_char_is_a_hole(hidden, line, secret):
    assert normalize._is_hole(hidden)
    for pos in range(len(line) + 1):
        text = line[:pos] + hidden + line[pos:]
        raws = [text, f"a {text} done"]
        if pos == 0:
            # Hidden char glued between a word and the secret line.
            raws.append(f"a{text} done")
        for raw in raws:
            out = normalize._clean(raw)
            assert secret not in out, (repr(raw), out)
            assert hidden not in out
            rec = LogRecord(timestamp=None, node="n", service="s", level="INFO", message=raw)
            assert secret not in format_record(rec), repr(raw)


@pytest.mark.parametrize(
    "text", ["pass{}word=zz9q", "token{}=zz9q", "Author{}ization: Bearer zz9q", "password=zz{}9q"]
)
def test_variation_selectors_supplement_are_holes(text):
    for code in range(0xE0100, 0xE01F0):
        assert normalize._is_hole(chr(code))
        out = normalize._clean(text.format(chr(code)))
        assert "zz9q" not in out and chr(code) not in out, out


def test_plain_lines_unchanged_by_two_variant_cleaning():
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] user=admin  host=h1 a*b token=t1 x")
    assert rec.message == "x [-] user=admin host=h1 a*b token=*** x"
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] url rabbit://nova:pw@ctrl-0:5672/ ok")
    assert rec.message == "x [-] url rabbit://nova:***@ctrl-0:5672/ ok"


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
    rec = _p("2026-01-01 10:00:00.000 1 INFO x [-] " + "a" * 3000)
    assert len(rec.message) == MAX_LOG_MESSAGE_LEN
    assert rec.message.startswith("x [-] aaa") and CLIP_MARKER in rec.message
    raw = _p("b" * 3000)
    assert len(raw.message) == MAX_LOG_MESSAGE_LEN and CLIP_MARKER in raw.message


def test_truncation_cannot_leak_url_password():
    # The raw secret straddles the head/tail clip point and its '@' lies in
    # the clipped middle: redaction must happen before the clip.
    marker = "S3cr3tValue"
    pad = "x" * 680
    secret = marker + "y" * 50
    filler = "z" * MAX_LOG_MESSAGE_LEN
    rec = _p(f"2026-01-01 10:00:00.000 1 INFO x [-] {pad} rabbit://u:{secret}@h:5672/ {filler}")
    assert CLIP_MARKER in rec.message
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
    assert len(message) == MAX_LOG_MESSAGE_LEN and CLIP_MARKER in message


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
        "password=a" + "\x0b" * 100_000 + "b",
        "password=" + "a\x0b" * 50_000,
        "***" + "\x0b***" * 30_000,
        "\x0bpassword=" * 20_000,
        "\x1b[1" * 30_000,
        "\x1b(" * 50_000,
        "password\x1b[1=" * 10_000,
    ],
)
def test_pathological_input_is_fast(line):
    start = time.monotonic()
    rec = _p(line)
    format_record(rec)
    assert time.monotonic() - start < 2.0
    assert len(rec.message) <= MAX_LOG_MESSAGE_LEN


@pytest.mark.parametrize(
    "unit",
    ["\x1b[1", "\x1b(", "\x1b[1;31\x1b", "\x1b#8", "\x1b[0m", "\x1b]x\x07", "\x1b"]
    + ["\x1b\x0b7", "\x1b\x00[1", "\x1b\u200b(", "\x1b\x0b\x0b\x0b"]
    + ["\x9b1", "\x9d0;", "\x08", "\u034f", "\x9b\u3164\x08\ufe0f", "\u180b\x9d\uffa0\x9b1"]
    + ["\x90x\x9c", "\x98", "\x9ex\x07", "\x9f\x1b\\", "\x90\x98\x9e\x9f\x9c"],
)
def test_hostile_escape_line_4096_is_fast(unit):
    line = ("password=" + unit) * (4096 // (9 + len(unit)) + 1)
    line = line[:4096]
    assert len(line) == 4096
    start = time.monotonic()
    out = normalize._clean(line)
    assert time.monotonic() - start < 1.0
    assert "\x1b" not in out
    assert not any(ch in out for ch in "\x08\x90\x98\x9b\x9c\x9d\x9e\x9f")


def test_hostile_mixed_new_hidden_chars_4096_is_fast():
    units = ["pass", "\x9b1", "word", "\u3164", "=", "\x08", "v", "\ufe0f", "\x9d", " ", "\u034f"]
    line = ("".join(units) * 4096)[:4096]
    start = time.monotonic()
    out = normalize._clean(line)
    assert time.monotonic() - start < 1.0
    assert out == WITHHELD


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


# --------------------------------------------------------------------------
# log_timezone: naive timestamps read in a zone, converted to UTC
# --------------------------------------------------------------------------

TZ_LINE = "2026-11-29 09:44:05.325 7 ERROR nova.compute.manager [-] boom"


def _tz_stamp(line, zone):
    record = normalize.parse_line(line, "n", "s", tz=normalize.resolve_timezone(zone))
    return normalize.format_timestamp(record.timestamp)


@pytest.mark.parametrize("zone", ["+07:00", "Asia/Jakarta"])
def test_naive_timestamp_in_zone_converted_to_utc(zone):
    assert _tz_stamp(TZ_LINE, zone) == "2026-11-29T02:44:05.325Z"


def test_utc_zone_and_default_are_the_same():
    assert _tz_stamp(TZ_LINE, "UTC") == "2026-11-29T09:44:05.325Z"
    assert _tz_stamp(TZ_LINE, "-00:00") == "2026-11-29T09:44:05.325Z"
    default = normalize.parse_line(TZ_LINE, "n", "s")
    assert normalize.format_timestamp(default.timestamp) == "2026-11-29T09:44:05.325Z"


def test_negative_offset_zone():
    assert _tz_stamp(TZ_LINE, "-05:30") == "2026-11-29T15:14:05.325Z"


def test_explicit_offset_wins_over_zone():
    line = "2026-11-29T09:44:05.325+02:00 7 INFO nova.x [-] msg"
    assert _tz_stamp(line, "+07:00") == "2026-11-29T07:44:05.325Z"
    line_z = "2026-11-29T09:44:05.325Z 7 INFO nova.x [-] msg"
    assert _tz_stamp(line_z, "Asia/Jakarta") == "2026-11-29T09:44:05.325Z"


def test_dst_zone_summer_and_winter_differ():
    summer = "2026-07-01 12:00:00.000 7 INFO nova.x [-] msg"
    winter = "2026-01-15 12:00:00.000 7 INFO nova.x [-] msg"
    assert _tz_stamp(summer, "Europe/Amsterdam") == "2026-07-01T10:00:00.000Z"
    assert _tz_stamp(winter, "Europe/Amsterdam") == "2026-01-15T11:00:00.000Z"


def test_dst_ambiguous_and_missing_hours_use_fold_0():
    # 2026-10-25 02:30 happens twice in Europe/Amsterdam: fold=0 -> CEST (+02:00).
    ambiguous = "2026-10-25 02:30:00.000 7 INFO nova.x [-] msg"
    assert _tz_stamp(ambiguous, "Europe/Amsterdam") == "2026-10-25T00:30:00.000Z"
    # 2026-03-29 02:30 does not exist: fold=0 -> offset before the jump (+01:00).
    missing = "2026-03-29 02:30:00.000 7 INFO nova.x [-] msg"
    assert _tz_stamp(missing, "Europe/Amsterdam") == "2026-03-29T01:30:00.000Z"


@pytest.mark.parametrize(
    "zone, offset",
    [
        ("UTC", datetime.timedelta(0)),
        ("+07:00", datetime.timedelta(hours=7)),
        ("-23:59", -datetime.timedelta(hours=23, minutes=59)),
        ("+00:00", datetime.timedelta(0)),
    ],
)
def test_resolve_timezone_fixed(zone, offset):
    tz = normalize.resolve_timezone(zone)
    assert tz.utcoffset(datetime.datetime(2026, 1, 1)) == offset


def test_resolve_timezone_iana():
    tz = normalize.resolve_timezone("Asia/Jakarta")
    assert tz.utcoffset(datetime.datetime(2026, 1, 1)) == datetime.timedelta(hours=7)


EVIL_TZ = "Evil/INPUT_zz9"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "../etc",
        "/etc/localtime",
        "Asia//Jakarta",
        "Asia/",
        "+24:00",
        "+07:60",
        "+0700",
        "+7:00",
        "07:00",
        "Z",
        "utc+7",
        "Asia/Jakarta x",
        "Asia/Jakarta;id",
        "A" * 65,
        "Asia/Jakarta\n",
        EVIL_TZ,
        7,
        7.0,
        None,
        True,
        ["UTC"],
    ],
)
def test_resolve_timezone_rejects(value):
    with pytest.raises(ValueError) as info:
        normalize.resolve_timezone(value)
    assert "INPUT" not in str(info.value)
    assert "etc" not in str(info.value)


def test_resolve_timezone_without_zone_database(monkeypatch):
    def missing(key):
        raise normalize.zoneinfo.ZoneInfoNotFoundError(key)

    monkeypatch.setattr(normalize.zoneinfo, "ZoneInfo", missing)
    with pytest.raises(ValueError, match="time zone database not available"):
        normalize.resolve_timezone("Asia/Jakarta")
    # UTC and fixed offsets do not need the database.
    assert normalize.resolve_timezone("UTC") is datetime.timezone.utc
    assert normalize.resolve_timezone("+07:00").utcoffset(None) == datetime.timedelta(hours=7)


# --------------------------------------------------------------------------
# Long log messages: MAX_LOG_MESSAGE_LEN, head and tail kept (N-5)
# --------------------------------------------------------------------------

LOGS_DIR = Path(__file__).parent / "fixtures" / "rhosp" / "logs"
LONG_PREFIX = f"2026-01-01 10:00:00.000 1 INFO placement.requestlog [{REQ1}] "
LONG_TAIL = "status: 400 len: 123"
# Secret values whose 4-char fragments cannot appear in the filler or keys.
HEAD_SECRET = "FAKEhd7Qz9Kp"  # noqa: S105 - fake value for tests
TAIL_SECRET = "FAKEtl3Wv8Jx"  # noqa: S105 - fake value for tests
CUT_SECRET = "FAKEct5Nb2Gy6Rf4Hs1Ud"  # noqa: S105 - fake value for tests


def _fragments(secret, size=4):
    return {secret[i : i + size] for i in range(len(secret) - size + 1)}


def _assert_no_fragment(text, secret):
    for fragment in _fragments(secret):
        assert fragment not in text, (fragment, text)


def test_log_limit_constants():
    assert MAX_LOG_MESSAGE_LEN == 1000
    assert MAX_VALUE_LEN == 300
    assert CLIP_MARKER == " ... "


def test_clip_middle_unit():
    assert normalize.clip_middle("short", 10) == "short"
    assert normalize.clip_middle("x" * 10, 10) == "x" * 10
    text = "H" * 50 + "M" * 50 + "T" * 50
    out = normalize.clip_middle(text, 45)
    assert len(out) == 45
    assert out == "H" * 28 + CLIP_MARKER + "T" * 12
    # No room for head and tail: plain head cut.
    assert normalize.clip_middle("abcdefgh", 6) == "abc..."


def test_message_3000_keeps_head_marker_and_tail():
    filler = "a" * (3000 - len(LONG_TAIL) - 12)
    rec = _p(f"{LONG_PREFIX}HEADSTART {filler} {LONG_TAIL}")
    assert len(rec.message) <= MAX_LOG_MESSAGE_LEN
    assert rec.message.startswith(f"placement.requestlog [{REQ1}] HEADSTART aaa")
    assert rec.message.count(CLIP_MARKER) == 1
    assert rec.message.endswith(" " + LONG_TAIL)
    unrec = _p(f"no timestamp HEADSTART {filler} {LONG_TAIL}")
    assert unrec.level == "-"
    assert len(unrec.message) <= MAX_LOG_MESSAGE_LEN
    assert unrec.message.startswith("no timestamp HEADSTART")
    assert unrec.message.endswith(" " + LONG_TAIL)


def test_long_message_secrets_redacted_at_head_and_tail():
    filler = "a" * 2500
    line = (
        f"{LONG_PREFIX}password={HEAD_SECRET} {filler} "
        f"token: {TAIL_SECRET} rabbit://u:{TAIL_SECRET}@h:5672/ {LONG_TAIL}"
    )
    rec = _p(line)
    out = format_record(rec)
    assert CLIP_MARKER in rec.message and rec.message.endswith(LONG_TAIL)
    for text in (rec.message, out):
        assert "password=***" in text and "token: ***" in text
        _assert_no_fragment(text, HEAD_SECRET)
        _assert_no_fragment(text, TAIL_SECRET)


@pytest.mark.parametrize("key", ["password=", "auth_token: ", "rabbit://u:"])
def test_secret_split_at_clip_point_never_leaks(key):
    room = MAX_LOG_MESSAGE_LEN - len(CLIP_MARKER)
    head = int(room * normalize.CLIP_HEAD_SHARE)
    tail = room - head
    total = 3000
    suffix = "@h:5672/" if key.startswith("rabbit") else ""
    prefix_len = len("placement.requestlog [") + len(REQ1) + len("] ")
    # Slide the secret over the head cut and the tail cut (message offsets).
    starts = [head - shift for shift in range(0, 30, 3)]
    starts += [total - tail - shift for shift in range(0, 30, 3)]
    for start in starts:
        pad = "a" * (start - prefix_len - len(key))
        body = f"{pad}{key}{CUT_SECRET}{suffix} "
        rest = "b" * (total - prefix_len - len(body))
        rec = _p(LONG_PREFIX + body + rest)
        # The marker itself may be redacted when it follows a bare key
        # (``password= ***``): fail closed, but the text is still clipped.
        assert len(rec.message) <= MAX_LOG_MESSAGE_LEN, start
        assert rec.message.startswith("placement.requestlog") and rec.message.endswith("bbb")
        for text in (rec.message, format_record(rec)):
            _assert_no_fragment(text, CUT_SECRET)
        assert normalize._clean_message(rec.message) == rec.message


def test_clip_regrowth_stays_within_limit():
    # A redacted value cut to "**" at the head cut must not grow past the limit.
    room = MAX_LOG_MESSAGE_LEN - len(CLIP_MARKER)
    head = int(room * normalize.CLIP_HEAD_SHARE)
    for shift in range(0, 6):
        pad = "a" * (head - len("password=") - shift)
        text = f"{pad} password={HEAD_SECRET} " + "b" * 3000
        out = normalize._clean(text, MAX_LOG_MESSAGE_LEN, keep_tail=True)
        assert len(out) <= MAX_LOG_MESSAGE_LEN
        _assert_no_fragment(out, HEAD_SECRET)
        assert normalize._clean(out, MAX_LOG_MESSAGE_LEN, keep_tail=True) == out


def test_long_line_with_escape_near_secret_still_withheld():
    filler = "a" * 2500
    for line in (
        f"{LONG_PREFIX}ok {filler} \x1b[1pass\x1b[0mword={HEAD_SECRET} {LONG_TAIL}",
        f"{LONG_PREFIX}ok {filler} x\x08y password={HEAD_SECRET} {LONG_TAIL}",
    ):
        rec = _p(line)
        assert rec.message.endswith(WITHHELD)
        assert len(rec.message) <= MAX_LOG_MESSAGE_LEN
        # Fail closed: no tail after a withheld cut.
        assert CLIP_MARKER not in rec.message
        assert LONG_TAIL not in rec.message
        _assert_no_fragment(rec.message, HEAD_SECRET)
        assert format_record(rec).endswith(WITHHELD)


def test_long_message_format_record_and_dict_consistent_and_idempotent():
    lines = [
        f"{LONG_PREFIX}start {'c' * 2800} password={HEAD_SECRET} {LONG_TAIL}",
        f"{LONG_PREFIX}{'d' * 600} {LONG_TAIL}",
        f"{LONG_PREFIX}{'e' * 990}",
    ]
    for line in lines:
        rec = _p(line)
        out = format_record(rec)
        message = out.split(" | ", 4)[4]
        assert message == rec.message
        assert normalize.record_to_dict(rec)["message"] == rec.message
        assert normalize._clean_message(rec.message) == rec.message
        again = dataclasses.replace(rec, message=message)
        assert format_record(again) == out


def test_short_fixture_messages_unchanged(monkeypatch):
    # Regression: lines whose old (300-char) message was not cut are unchanged.
    lines = []
    for name in ("nova-compute.log", "nova-compute-1.log", "placement.log"):
        lines += (LOGS_DIR / name).read_text(encoding="utf-8").splitlines()
    new = [_p(line) for line in lines]
    monkeypatch.setattr(normalize, "_clean_message", lambda text: normalize._clean(text))
    old = [_p(line) for line in lines]
    assert len(lines) > 10
    unchanged = 0
    for before, after in zip(old, new):
        if len(before.message) < MAX_VALUE_LEN:
            unchanged += 1
            assert after == before
            assert format_record(after) == format_record(before)
        else:
            # Cut at 300 before; now the whole (redacted) message is shown.
            assert before.message.endswith("...")
            assert after.message.startswith(before.message[:-3])
            assert len(after.message) <= MAX_LOG_MESSAGE_LEN
    assert unchanged >= 10


def test_clean_line_keeps_old_limit():
    out = normalize.clean_line("z" * 400)
    assert len(out) == MAX_VALUE_LEN and out.endswith("...")
    assert CLIP_MARKER not in out
