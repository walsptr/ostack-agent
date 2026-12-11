"""One normalized log record format for all platforms.

Normalized line: ``timestamp | node | service | level | message`` with the
timestamp as ISO 8601 UTC (``YYYY-MM-DDTHH:MM:SS.mmmZ``) or ``-``.

This module only parses text it is given (pure functions: no I/O, no process
spawning). It understands three line formats, recognized by the shape of the
line only and tried in this order (a line matching oslo.log never reaches the
other parsers):

1. oslo.log, the default format of the OpenStack services of RHOSP 17.1
   (also ``ovn-metadata-agent``)::

       2026-01-15 10:00:01.101 7 INFO nova.compute.manager [req-<uuid> user project - - -] msg

2. the libvirt daemon log (``virtqemud``/``libvirtd``, ``log_outputs`` file):
   timestamp with an explicit offset, thread id, level
   (``debug|info|warning|error``), then ``function:line : text``, all kept
   in the message::

       2026-01-15 10:00:07.320+0000: 12345: error : qemuProcessReportLogError:2051 : msg

3. the OVS/OVN vlog file format (``ovn-controller``, ``ovs-vswitchd``):
   timestamp (``Z`` or no zone), sequence number (dropped), module, level
   (``DBG|INFO|WARN|ERR|EMER``), text; the message is ``<module>: <text>``.
   The module is ``name`` or ``name(thread)`` (one optional thread suffix,
   as written by threads such as ``pinctrl``); the suffix stays in the
   message::

       2026-01-15T10:00:07.320Z|00042|binding|INFO|Claiming lport ...
       2026-01-15T10:00:07.320Z|14604|pinctrl(ovn_pinctrl0)|INFO|DHCPACK ...

Only oslo.log lines carry request IDs (their context bracket). Lines that
do not match are never dropped: they come back with ``timestamp=None`` and
level ``-`` so no evidence is lost.

Timestamps without a zone are read in the node's ``log_timezone`` (see
:func:`resolve_timezone`, default UTC) and converted to UTC.

All regexes are anchored or use disjoint character classes so matching is
linear in the line length (log lines are untrusted input).
"""

import datetime
import re
import zoneinfo
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from ostack_agent.output import EMPTY, MAX_VALUE_LEN, truncate
from ostack_agent.redact import REDACTED, mask_text, redact_text

LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL", "TRACE"})
_LEVEL_ALIASES = {"WARN": "WARNING"}

MAX_NAME_LEN = 64

# Log messages get a larger budget than other values (MAX_VALUE_LEN): the
# evidence often sits at the end of a long line (``required_traits=...``,
# ``status: 400 len: 233``). Longer messages keep their head and tail around
# CLIP_MARKER (see :func:`clip_middle`).
MAX_LOG_MESSAGE_LEN = 1000
CLIP_MARKER = " ... "
CLIP_HEAD_SHARE = 0.7

MAX_SINCE = datetime.timedelta(days=30)
_SINCE_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}

_HEX = "[0-9a-fA-F]"
_UUID = f"{_HEX}{{8}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{4}}-{_HEX}{{12}}"

# ``req-<uuid>`` (any case, IDs are lower-cased) not glued to other identifier
# characters on either side.
_REQ_ID_RE = re.compile(r"(?<![A-Za-z0-9_\-])[Rr][Ee][Qq]-" + _UUID + r"(?![A-Za-z0-9_\-])")
_REQ_ID_FULL_RE = re.compile(r"req-" + _UUID)

# oslo.log prefix: timestamp, pid, level, then the rest (logger, context, message).
_OSLO_RE = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})[ T]"
    r"(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:[.,](?P<frac>[0-9]{1,9}))?"
    r"(?P<tz>Z|[+\-][0-9]{2}:?[0-9]{2})?"
    r"[ \t]+[0-9]+[ \t]+(?P<level>[A-Za-z]+)(?:[ \t]+(?P<rest>.*))?",
    re.DOTALL,
)

# libvirt daemon log: ``<date> <time>.<frac><+HHMM>: <thread>: <level> : <rest>``.
# ``rest`` keeps ``function:line : text``; the `` : `` after the level is required.
_LIBVIRT_RE = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2}) "
    r"(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"\.(?P<frac>[0-9]{1,9})"
    r"(?P<tz>[+\-][0-9]{2}:?[0-9]{2})"
    r": [0-9]+: (?P<level>[A-Za-z]+) : (?P<rest>.*)",
    re.DOTALL,
)
_LIBVIRT_LEVELS = {"DEBUG": "DEBUG", "INFO": "INFO", "WARNING": "WARNING", "ERROR": "ERROR"}

# OVS/OVN vlog file format: ``<date>T<time>[.<frac>][Z]|<seq>|<module>|<level>|<text>``.
# ``<module>`` is ``name`` or ``name(thread)``: neither class holds ``(``,
# ``)`` or ``|``, so the match stays linear.
_VLOG_RE = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})T"
    r"(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.(?P<frac>[0-9]{1,9}))?"
    r"(?P<tz>Z)?"
    r"\|[0-9]+\|(?P<module>[A-Za-z0-9_.\-]+(?:\([A-Za-z0-9_.\-]+\))?)"
    r"\|(?P<level>[A-Z]+)\|(?P<text>.*)",
    re.DOTALL,
)
_VLOG_LEVELS = {
    "DBG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARNING",
    "ERR": "ERROR",
    "EMER": "CRITICAL",
}

# ``logger [context]`` at the start of the rest of an oslo.log line.
_CTX_RE = re.compile(r"[^\s\[\]]+[ \t]+\[(?P<ctx>[^\[\]\n]*)\]")

# ANSI / terminal escape sequences (CSI, OSC, nF, and two-byte escapes).
# Alternation order matters: CSI (ESC [) and OSC (ESC ]) are tried before
# the generic two-byte branch, which covers every final byte 0x30-0x7E.
# An unterminated CSI or nF (no final byte, e.g. ``ESC (`` followed by
# another ESC or the end of the line) is still one non-SGR sequence, so
# its parameters cannot glue the text around it together and the line is
# withheld (see _withhold_from). The 8-bit C1 introducers are recognized
# too: CSI (0x9B), and the string controls DCS (0x90), SOS (0x98), OSC
# (0x9D), PM (0x9E) and APC (0x9F), whose body runs to BEL or ST. They never
# form a plain SGR, so a line holding one is always withheld from its token on.
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]?"  # CSI ... final byte
    r"|\x9b[0-?]*[ -/]*[@-~]?"  # 8-bit CSI
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC ... BEL or ST
    r"|[\x90\x98\x9d\x9e\x9f][^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)?"  # 8-bit DCS/SOS/OSC/PM/APC
    r"|\x1b[ -/]+[0-~]?"  # nF: intermediates then final byte, e.g. ESC ( B
    r"|\x1b[0-~]"  # other two-byte escapes: Fp (ESC 7), Fe (ESC M), Fs (ESC c)
)

# A plain SGR (colour) sequence. It can only swallow the letter ``m`` and
# numeric parameters, so lines with nothing but SGR escapes stay readable
# unless they could hide a secret key (see _withhold_from).
_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")

# Lower-case, letters-only fragments of the sensitive key names in
# ``redact.py`` (and of the auth/credential words around them), none of
# them containing ``m``.
_KEY_FRAGMENTS = (
    "pass",
    "word",
    "phrase",
    "secr",
    "cret",
    "toke",
    "oken",
    "kek",
    "auth",
    "bearer",
    "basic",
    "cred",
    "apikey",
    "privatekey",
    "encryptionkey",
    "accesskey",
    "fernet",
    "tlskey",
    "sslkey",
    "transport",
)

WITHHELD = "[withheld: escape or control characters near possible secret]"

_SINCE_RE = re.compile(r"(?P<n>[1-9][0-9]{0,3})(?P<unit>[smhd])")

# ``log_timezone`` values: charset/length first, then UTC, a fixed offset
# ``+HH:MM`` / ``-HH:MM`` (colon required) or an IANA name.
MAX_TZ_LEN = 64
_TZ_CHARS_RE = re.compile(r"[A-Za-z0-9_+:/-]{1,64}")
_TZ_OFFSET_RE = re.compile(r"(?P<sign>[+-])(?P<hh>[0-9]{2}):(?P<mm>[0-9]{2})")
_TZ_IANA_RE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9][A-Za-z0-9_+-]*)*")
_TZ_ERROR = "invalid log_timezone; expected UTC, an offset +HH:MM / -HH:MM or an IANA zone name"


@dataclass(frozen=True)
class LogRecord:
    """One parsed log line (message already cleaned, redacted and cut)."""

    timestamp: Optional[datetime.datetime]
    node: str
    service: str
    level: str
    message: str
    request_ids: Tuple[str, ...] = ()


_SEPARATORS = frozenset(" \t\n")

# Escape introducers (7-bit ESC; 8-bit CSI, DCS, SOS, OSC, PM, APC).
_INTRODUCERS = "\x1b\x9b\x90\x98\x9d\x9e\x9f"

# Printable (per ``str.isprintable``) but invisible characters: combining
# grapheme joiner, Hangul fillers, Khmer inherent vowels, Mongolian
# variation selectors, variation selectors and their supplement. Treated
# like Cf (holes) so they cannot split a key or a value unseen.
_INVISIBLE = frozenset(
    "\u034f\u115f\u1160\u17b4\u17b5\u3164\uffa0"
    + "".join(chr(code) for code in range(0x180B, 0x1810))
    + "".join(chr(code) for code in range(0xFE00, 0xFE10))
    + "".join(chr(code) for code in range(0xE0100, 0xE01F0))
)

# Lines with at most this many hole runs and characters also get one
# redaction variant per hole run (see _clean); longer or noisier lines only
# get the base variants so cleaning stays linear.
MAX_HOLE_VARIANTS = 16
MAX_HOLE_VARIANT_LEN = 4096


def _is_hole(ch: str) -> bool:
    """True for a character that is never shown (see :func:`_hole_runs`)."""
    return ch in _INVISIBLE or not (ch in _SEPARATORS or ch.isprintable())


def _escapes(text: str) -> List[Tuple[int, int, str]]:
    """``(start, end, sequence)`` of each escape sequence in ``text``.

    Matching runs on the text without its other hidden characters, tabs and
    newlines (terminals act on control characters inside an escape and go
    on with it), so ``\x1b\x0b7`` or ``\x1b\u200b[1`` is still one escape
    whose tail cannot end up glued to a key once the filler is removed.
    ``start``/``end`` are indices in ``text``; ``sequence`` is the escape
    without the filler.
    """
    if not any(ch in text for ch in _INTRODUCERS):
        return []
    kept = [
        index
        for index, ch in enumerate(text)
        if ch in _INTRODUCERS or not (ch in "\t\n" or _is_hole(ch))
    ]
    squeezed = "".join(text[index] for index in kept)
    return [
        (kept[match.start()], kept[match.end() - 1] + 1, match.group(0))
        for match in _ANSI_RE.finditer(squeezed)
    ]


def _hole_runs(text: str, strip_ansi: bool, keep_final: bool = False) -> List[int]:
    """Run id per character: -1 for a kept character, else the id of its
    run of consecutive removed characters (escape sequences when
    ``strip_ansi``, and every non-printable character other than space,
    tab and newline: Unicode Cc, Cf, Zl, Zp, and Zs other than the plain
    space, e.g. NUL, BEL, \\x0b, \\x0c, a lone \\r, \\x85, NBSP,
    U+2028/U+2029, U+3000).

    With ``keep_final`` only the introducer and parameters of each escape
    sequence are removed and its last character stays as text, so a final
    byte that is really the first letter of a key (``\\x1b[1password``) is
    seen by the redaction."""
    hole = [_is_hole(ch) for ch in text]
    if strip_ansi:
        for start, end, _ in _escapes(text):
            if keep_final:
                # The final byte is the last non-hidden char of the escape.
                end = max(start + 1, end - 1)
            hole[start:end] = [True] * (end - start)
    runs: List[int] = []
    count = -1
    for index, is_hole in enumerate(hole):
        if not is_hole:
            runs.append(-1)
            continue
        if index == 0 or not hole[index - 1]:
            count += 1
        runs.append(count)
    return runs


def _variant(text: str, runs: List[int], as_space: Callable[[int], bool]) -> Tuple[str, List[int]]:
    """One single-line variant of ``text`` plus the source index of each char.

    Each hole run becomes one space (``as_space(run)``) or disappears; every
    run of whitespace collapses to one space, which also keeps the redaction
    regexes away from long whitespace runs.
    """
    chars: List[str] = []
    positions: List[int] = []
    in_space = False
    for index, ch in enumerate(text):
        run = runs[index]
        if run >= 0:
            if (index > 0 and runs[index - 1] == run) or not as_space(run):
                continue
            ch = " "
        if ch in _SEPARATORS:
            if in_space:
                continue
            ch = " "
            in_space = True
        else:
            in_space = False
        chars.append(ch)
        positions.append(index)
    return "".join(chars), positions


def _mark_secrets(
    text: str, runs: List[int], as_space: Callable[[int], bool], secret: List[bool]
) -> None:
    """Set ``secret[i]`` for every source char ``mask_text`` masks in a variant."""
    variant, positions = _variant(text, runs, as_space)
    masked = mask_text(variant)
    if len(masked) != len(variant):  # defensive: fail closed
        for index in positions:
            secret[index] = True
        return
    for i, (before, after) in enumerate(zip(variant, masked)):
        if before != after:
            secret[positions[i]] = True


def _token_start(text: str, index: int) -> int:
    """Start of the whitespace-delimited token holding ``text[index]``."""
    while index > 0 and text[index - 1] not in _SEPARATORS:
        index -= 1
    return index


def _withhold_from(text: str) -> Optional[int]:
    """Index from which the text must be withheld, or None.

    Escape sequences can swallow any part of a key or separator, in more
    combinations than redaction variants can try (``a \\x1b[1pass\\x1b[0mword=v``
    shows as ``a assword=v``). Fail closed instead: when the line has an
    escape sequence other than a plain SGR, or SGR escapes only (which can
    swallow just ``m``) but a key fragment in its letters-only, ``m``-free
    projection that ends at or after the first escape, everything from the
    start of the whitespace-delimited token holding the first escape is
    withheld. Text before it cannot be affected by a later escape (they
    only swallow what follows), and that token is dropped whole so a secret
    whose pattern needs a character after the escape (``u:pw\\x1b(@h``) is
    not shown either. Hidden characters inside an escape are skipped (see
    :func:`_escapes`). A lone ESC that starts no sequence is an ordinary
    control character.

    A backspace (``\\x08``) can also erase text on a terminal (``pa\\x08assword``
    shows as ``password``), so a line holding one is withheld from the start
    of the token holding the first backspace (or the first escape, whichever
    comes first).
    """
    backspace = text.find("\x08")
    bs_cut = None if backspace < 0 else _token_start(text, backspace)
    matches = _escapes(text)
    if not matches:
        return bs_cut
    first = matches[0][0]
    cut = _token_start(text, first)
    if bs_cut is not None and bs_cut < cut:
        return bs_cut
    if any(_SGR_RE.fullmatch(sequence) is None for _, _, sequence in matches):
        return cut
    letters: List[str] = []
    positions: List[int] = []
    for index, ch in enumerate(text):
        low = ch.lower()
        if "a" <= low <= "z" and low != "m":
            letters.append(low)
            positions.append(index)
    projection = "".join(letters)
    for fragment in _KEY_FRAGMENTS:
        found = projection.rfind(fragment)
        if found >= 0 and positions[found + len(fragment) - 1] >= first:
            return cut
    return bs_cut


def clip_middle(text: str, limit: int) -> str:
    """At most ``limit`` chars: head and tail of ``text`` around CLIP_MARKER.

    Text that fits is returned unchanged. About CLIP_HEAD_SHARE of the room
    goes to the head, the rest to the tail; whitespace next to the marker is
    dropped so cleaning the result again does not change it. When the limit
    leaves no room for both, this falls back to :func:`truncate` (head only).
    """
    if len(text) <= limit:
        return text
    room = limit - len(CLIP_MARKER)
    if room < 2:
        return truncate(text, limit)
    head = max(int(room * CLIP_HEAD_SHARE), 1)
    tail = room - head
    return text[:head].rstrip() + CLIP_MARKER + text[len(text) - tail :].lstrip()


def _clip_redacted(body: str, limit: int) -> str:
    """:func:`clip_middle` of the redacted ``body``, redacted again.

    The second redaction can grow the text (a value cut to ``**`` at the
    clip point becomes ``***``), so the room shrinks until it fits.
    """
    budget = limit
    clipped = redact_text(clip_middle(body, budget))
    while len(clipped) > limit and budget > 0:
        budget = max(budget - (len(clipped) - limit), 0)
        clipped = redact_text(clip_middle(body, budget))
    return clipped if len(clipped) <= limit else truncate(clipped, limit)


def _clean(text: str, limit: int = MAX_VALUE_LEN, keep_tail: bool = False) -> str:
    """Single line, no escapes/control chars, redacted, at most ``limit`` chars.

    Control characters are ambiguous for redaction: removed, they can glue a
    key to the previous word (``a\\x0bpassword=zz`` -> ``apassword=zz``);
    turned into spaces, they can split a key or a value (``pass\\x0bword``,
    ``password=ab\\x0bcd``). So several variants of the line are redacted
    with the length-preserving :func:`mask_text` and a character is hidden
    when ANY variant marks it as secret (fail closed):

    - every hole removed / every hole a space, with escape sequences
      removed, the same two with escape sequences left as text (a lone
      ESC must not swallow the first letter of a key), and the same two
      with only the introducer and parameters of each escape removed and
      its final byte kept as text (``a\\x1b[1password``);
    - for short lines with few holes: each hole run alone as a space (the
      rest removed) and each hole run alone removed (the rest spaces).

    The output drops escapes and control characters and shows each run of
    hidden characters as one ``***``. A final :func:`redact_text` runs over
    the result, and redaction runs before truncation so a cut cannot hide
    part of a secret. Lines where escape sequences could hide a key are
    cut and end with :data:`WITHHELD` (see :func:`_withhold_from`).

    With ``keep_tail`` (log messages) a body longer than ``limit`` keeps its
    head and tail (:func:`clip_middle`, on the already redacted text, then
    redacted again); a withheld line is still only cut at the head.
    """
    cut = _withhold_from(text)
    secret = [False] * len(text)
    shown = _hole_runs(text, strip_ansi=True)
    raw = _hole_runs(text, strip_ansi=False)
    # Identical variants are skipped: a line without holes is redacted once.
    variants = [shown]
    candidates = [raw]
    if any(ch in text for ch in _INTRODUCERS):
        candidates.append(_hole_runs(text, strip_ansi=True, keep_final=True))
    for runs in candidates:
        if all(runs != seen for seen in variants):
            variants.append(runs)
    for runs in variants:
        _mark_secrets(text, runs, lambda run: True, secret)
        if max(runs, default=-1) >= 0:
            _mark_secrets(text, runs, lambda run: False, secret)
    count = max(shown, default=-1) + 1
    if 1 < count <= MAX_HOLE_VARIANTS and len(text) <= MAX_HOLE_VARIANT_LEN:
        for target in range(count):
            _mark_secrets(text, shown, lambda run, t=target: run == t, secret)
            _mark_secrets(text, shown, lambda run, t=target: run != t, secret)
    out: List[str] = []
    in_secret = False
    for index, ch in enumerate(text):
        if cut is not None and index >= cut:
            break
        if shown[index] >= 0:
            continue
        if secret[index]:
            if not in_secret:
                out.append(REDACTED)
            in_secret = True
            continue
        in_secret = False
        out.append(ch)
    body = redact_text(" ".join("".join(out).split()))
    if cut is None:
        if keep_tail:
            return _clip_redacted(body, limit)
        return truncate(body, limit)
    if limit <= len(WITHHELD) + 1:
        return truncate(WITHHELD, limit)
    body = truncate(body, limit - len(WITHHELD) - 1)
    return f"{body} {WITHHELD}" if body else WITHHELD


def clean_line(text: str, limit: int = MAX_VALUE_LEN) -> str:
    """Public entry to the log cleaning path for other untrusted text lines.

    Same guarantees as log messages: one line, no escape or control
    characters, secrets redacted, at most ``limit`` characters.
    """
    return _clean(text, limit)


def _request_ids(text: str) -> Tuple[str, ...]:
    seen = []
    for match in _REQ_ID_RE.finditer(text):
        req_id = match.group(0).lower()
        if req_id not in seen:
            seen.append(req_id)
    return tuple(seen)


def resolve_timezone(value: Any) -> datetime.tzinfo:
    """Validate a ``log_timezone`` value and return its tzinfo.

    Accepts ``UTC``, a fixed offset ``+HH:MM`` / ``-HH:MM`` (hours 00-23,
    minutes 00-59; ``+0700`` without a colon is rejected) or an IANA zone
    name known to :mod:`zoneinfo` (e.g. ``Asia/Jakarta``). Anything else
    raises ValueError; the message never echoes the value. A missing zone
    database gives its own ValueError message.
    """
    if not isinstance(value, str) or _TZ_CHARS_RE.fullmatch(value) is None:
        raise ValueError(_TZ_ERROR)
    if value == "UTC":
        return datetime.timezone.utc
    offset = _TZ_OFFSET_RE.fullmatch(value)
    if offset is not None:
        hours, minutes = int(offset.group("hh")), int(offset.group("mm"))
        if hours > 23 or minutes > 59:
            raise ValueError(_TZ_ERROR)
        sign = -1 if offset.group("sign") == "-" else 1
        return datetime.timezone(sign * datetime.timedelta(hours=hours, minutes=minutes))
    # Path-like names (leading "/", empty or "." components) never reach zoneinfo.
    if _TZ_IANA_RE.fullmatch(value) is None:
        raise ValueError(_TZ_ERROR)
    try:
        return zoneinfo.ZoneInfo(value)
    except (ValueError, KeyError, OSError):
        pass
    try:
        zoneinfo.ZoneInfo("UTC")
    except (ValueError, KeyError, OSError):
        raise ValueError(
            "log_timezone: time zone database not available; "
            "use UTC or an offset +HH:MM, or install tzdata"
        ) from None
    raise ValueError(_TZ_ERROR)


def _parse_tz(tz: Optional[str], default: datetime.tzinfo) -> datetime.tzinfo:
    if not tz:
        return default
    if tz == "Z":
        return datetime.timezone.utc
    sign = -1 if tz[0] == "-" else 1
    digits = tz[1:].replace(":", "")
    offset = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    # timezone() raises ValueError for offsets of 24h or more.
    return datetime.timezone(sign * offset)


def _parse_timestamp(
    date: str, time: str, frac: Optional[str], tz: Optional[str], default: datetime.tzinfo
) -> datetime.datetime:
    """Build an aware UTC datetime; raises ValueError for impossible values.

    A timestamp without a zone is read in ``default``. In a DST zone a wall
    time that is ambiguous (repeated hour) or missing (skipped hour) uses
    ``fold=0``: the offset in force before the transition.
    """
    year, month, day = (int(part) for part in date.split("-"))
    hour, minute, second = (int(part) for part in time.split(":"))
    micro = int((frac or "0")[:6].ljust(6, "0"))
    zone = _parse_tz(tz, default)
    stamp = datetime.datetime(year, month, day, hour, minute, second, micro, tzinfo=zone, fold=0)
    return stamp.astimezone(datetime.timezone.utc)


def _clean_message(text: str) -> str:
    """Clean one log message: :data:`MAX_LOG_MESSAGE_LEN`, head and tail kept."""
    return _clean(text, MAX_LOG_MESSAGE_LEN, keep_tail=True)


def _unrecognized(raw: str, node: str, service: str) -> LogRecord:
    return LogRecord(
        timestamp=None,
        node=node,
        service=service,
        level=EMPTY,
        message=_clean_message(raw),
        request_ids=_request_ids(raw),
    )


def _parse_oslo(
    raw: str, match: "re.Match[str]", node: str, service: str, tz: datetime.tzinfo
) -> LogRecord:
    level = match.group("level").upper()
    level = _LEVEL_ALIASES.get(level, level)
    if level not in LEVELS:
        return _unrecognized(raw, node, service)
    try:
        timestamp = _parse_timestamp(
            match.group("date"),
            match.group("time"),
            match.group("frac"),
            match.group("tz"),
            tz,
        )
    except (ValueError, OverflowError):
        return _unrecognized(raw, node, service)
    rest = match.group("rest") or ""
    ctx = _CTX_RE.match(rest)
    return LogRecord(
        timestamp=timestamp,
        node=node,
        service=service,
        level=level,
        message=_clean_message(rest),
        request_ids=_request_ids(ctx.group("ctx")) if ctx else (),
    )


def _offset_in_range(tz: str) -> bool:
    """True for an explicit ``+HHMM`` / ``+HH:MM`` offset with HH < 24, MM < 60."""
    digits = tz[1:].replace(":", "")
    return int(digits[:2]) < 24 and int(digits[2:]) < 60


def _parse_other(
    raw: str,
    match: "re.Match[str]",
    level: Optional[str],
    message: str,
    node: str,
    service: str,
    tz: datetime.tzinfo,
) -> LogRecord:
    """Record of a libvirt or vlog line (no request IDs) or ``_unrecognized``."""
    zone = match.group("tz")
    if level is None or (zone and zone != "Z" and not _offset_in_range(zone)):
        return _unrecognized(raw, node, service)
    try:
        timestamp = _parse_timestamp(
            match.group("date"), match.group("time"), match.group("frac"), zone, tz
        )
    except (ValueError, OverflowError):
        return _unrecognized(raw, node, service)
    return LogRecord(
        timestamp=timestamp,
        node=node,
        service=service,
        level=level,
        message=_clean_message(message),
        request_ids=(),
    )


def parse_line(
    line: str, node: str, service: str, tz: Optional[datetime.tzinfo] = None
) -> LogRecord:
    """Parse one oslo.log, libvirt or vlog line; unknown lines get level ``-``.

    The format is chosen by the shape of the line only, tried in the order
    oslo.log, libvirt, vlog; a line matching oslo.log is never handed to
    another parser. Timestamps without a zone are read in ``tz`` (default
    UTC, see :func:`resolve_timezone`); explicit offsets win over ``tz``.
    Both are converted to UTC. ``request_ids`` come from the context
    bracket of an oslo.log line, or from anywhere in an unrecognized line;
    libvirt and vlog lines have none.
    """
    raw = line.rstrip("\r\n")
    zone = datetime.timezone.utc if tz is None else tz
    match = _OSLO_RE.fullmatch(raw)
    if match is not None:
        return _parse_oslo(raw, match, node, service, zone)
    match = _LIBVIRT_RE.fullmatch(raw)
    if match is not None:
        level = _LIBVIRT_LEVELS.get(match.group("level").upper())
        return _parse_other(raw, match, level, match.group("rest"), node, service, zone)
    match = _VLOG_RE.fullmatch(raw)
    if match is not None:
        level = _VLOG_LEVELS.get(match.group("level"))
        message = f"{match.group('module')}: {match.group('text')}"
        return _parse_other(raw, match, level, message, node, service, zone)
    return _unrecognized(raw, node, service)


def format_timestamp(stamp: Optional[datetime.datetime]) -> str:
    """``YYYY-MM-DDTHH:MM:SS.mmmZ`` in UTC, or ``-`` for no timestamp."""
    if stamp is None:
        return EMPTY
    utc = stamp.astimezone(datetime.timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def format_record(record: LogRecord) -> str:
    """``timestamp | node | service | level | message`` as one redacted line.

    Fields are cleaned and cut again (node/service/level to MAX_NAME_LEN,
    message to MAX_LOG_MESSAGE_LEN with head and tail kept) so directly
    constructed records are safe too; a message from :func:`parse_line`
    comes back unchanged.
    """
    names = (record.node, record.service, record.level)
    cleaned = [_clean(str(value), MAX_NAME_LEN) or EMPTY for value in names]
    cleaned.append(_clean_message(str(record.message)) or EMPTY)
    return redact_text(" | ".join([format_timestamp(record.timestamp)] + cleaned))


def record_to_dict(record: LogRecord) -> Dict[str, Any]:
    """Structured form for ``--json``; ``timestamp`` is ISO 8601 UTC or None.

    Callers still pass the result through ``render_json`` (redaction).
    """
    return {
        "timestamp": None if record.timestamp is None else format_timestamp(record.timestamp),
        "node": record.node,
        "service": record.service,
        "level": record.level,
        "message": record.message,
        "request_ids": list(record.request_ids),
    }


def matches_req_id(record: LogRecord, req_id: str) -> bool:
    """True when ``req_id`` is one of the record's request IDs (any case)."""
    return req_id.lower() in record.request_ids


def validate_req_id(value: str) -> str:
    """Return ``value`` lower-cased if it is exactly ``req-<uuid>``.

    Rejects anything else (wildcards, regex, whitespace, option-like values)
    with ValueError; the message never echoes the input.
    """
    if not isinstance(value, str) or _REQ_ID_FULL_RE.fullmatch(value) is None:
        raise ValueError("invalid request id; expected req-<uuid> (8-4-4-4-12 hex)")
    return value.lower()


def parse_since(value: str) -> datetime.timedelta:
    """Parse ``<n>(s|m|h|d)`` with n in 1..9999, at most 30 days."""
    match = _SINCE_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("invalid --since; expected <n>(s|m|h|d) with n in 1..9999, e.g. 1h")
    delta = datetime.timedelta(**{_SINCE_UNITS[match.group("unit")]: int(match.group("n"))})
    if delta > MAX_SINCE:
        raise ValueError("invalid --since; maximum is 30d")
    return delta
