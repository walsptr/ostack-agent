"""One normalized log record format for all platforms.

Normalized line: ``timestamp | node | service | level | message`` with the
timestamp as ISO 8601 UTC (``YYYY-MM-DDTHH:MM:SS.mmmZ``) or ``-``.

This module only parses text it is given (pure functions: no I/O, no process
spawning). Currently it understands the default oslo.log format used by
RHOSP 17.1 services::

    2026-01-15 10:00:01.101 7 INFO nova.compute.manager [req-<uuid> user project - - -] msg

Lines that do not match are never dropped: they come back with
``timestamp=None`` and level ``-`` so no evidence is lost.

All regexes are anchored or use disjoint character classes so matching is
linear in the line length (log lines are untrusted input).
"""

import datetime
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple

from ostack_agent.output import EMPTY, MAX_VALUE_LEN, truncate
from ostack_agent.redact import REDACTED, mask_text, redact_text

LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL", "TRACE"})
_LEVEL_ALIASES = {"WARN": "WARNING"}

MAX_NAME_LEN = 64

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

# ``logger [context]`` at the start of the rest of an oslo.log line.
_CTX_RE = re.compile(r"[^\s\[\]]+[ \t]+\[(?P<ctx>[^\[\]\n]*)\]")

# ANSI / terminal escape sequences (CSI, OSC, and two-byte escapes).
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # CSI ... final byte
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # OSC ... BEL or ST
    r"|\x1b[@-_]"  # other two-byte escapes
)

_SINCE_RE = re.compile(r"(?P<n>[1-9][0-9]{0,3})(?P<unit>[smhd])")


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

# Lines with at most this many hole runs and characters also get one
# redaction variant per hole run (see _clean); longer or noisier lines only
# get the base variants so cleaning stays linear.
MAX_HOLE_VARIANTS = 16
MAX_HOLE_VARIANT_LEN = 4096


def _hole_runs(text: str, strip_ansi: bool) -> List[int]:
    """Run id per character: -1 for a kept character, else the id of its
    run of consecutive removed characters (escape sequences when
    ``strip_ansi``, and every non-printable character other than space,
    tab and newline: Unicode Cc, Cf, Zl, Zp, and Zs other than the plain
    space, e.g. NUL, BEL, \\x0b, \\x0c, a lone \\r, \\x85, NBSP,
    U+2028/U+2029, U+3000)."""
    hole = [not (ch in _SEPARATORS or ch.isprintable()) for ch in text]
    if strip_ansi:
        for match in _ANSI_RE.finditer(text):
            hole[match.start() : match.end()] = [True] * (match.end() - match.start())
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


def _clean(text: str, limit: int = MAX_VALUE_LEN) -> str:
    """Single line, no escapes/control chars, redacted, at most ``limit`` chars.

    Control characters are ambiguous for redaction: removed, they can glue a
    key to the previous word (``a\\x0bpassword=zz`` -> ``apassword=zz``);
    turned into spaces, they can split a key or a value (``pass\\x0bword``,
    ``password=ab\\x0bcd``). So several variants of the line are redacted
    with the length-preserving :func:`mask_text` and a character is hidden
    when ANY variant marks it as secret (fail closed):

    - every hole removed / every hole a space, with escape sequences
      removed, and the same two with escape sequences left as text (a lone
      ESC must not swallow the first letter of a key);
    - for short lines with few holes: each hole run alone as a space (the
      rest removed) and each hole run alone removed (the rest spaces).

    The output drops escapes and control characters and shows each run of
    hidden characters as one ``***``. A final :func:`redact_text` runs over
    the result, and redaction runs before truncation so a cut cannot hide
    part of a secret.
    """
    secret = [False] * len(text)
    shown = _hole_runs(text, strip_ansi=True)
    raw = _hole_runs(text, strip_ansi=False)
    # Identical variants are skipped: a line without holes is redacted once.
    for runs in (shown,) if raw == shown else (shown, raw):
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
        if shown[index] >= 0:
            continue
        if secret[index]:
            if not in_secret:
                out.append(REDACTED)
            in_secret = True
            continue
        in_secret = False
        out.append(ch)
    return truncate(redact_text(" ".join("".join(out).split())), limit)


def _request_ids(text: str) -> Tuple[str, ...]:
    seen = []
    for match in _REQ_ID_RE.finditer(text):
        req_id = match.group(0).lower()
        if req_id not in seen:
            seen.append(req_id)
    return tuple(seen)


def _parse_tz(tz: Optional[str]) -> datetime.timezone:
    if not tz or tz == "Z":
        return datetime.timezone.utc
    sign = -1 if tz[0] == "-" else 1
    digits = tz[1:].replace(":", "")
    offset = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    # timezone() raises ValueError for offsets of 24h or more.
    return datetime.timezone(sign * offset)


def _parse_timestamp(
    date: str, time: str, frac: Optional[str], tz: Optional[str]
) -> datetime.datetime:
    """Build an aware UTC datetime; raises ValueError for impossible values."""
    year, month, day = (int(part) for part in date.split("-"))
    hour, minute, second = (int(part) for part in time.split(":"))
    micro = int((frac or "0")[:6].ljust(6, "0"))
    stamp = datetime.datetime(year, month, day, hour, minute, second, micro, tzinfo=_parse_tz(tz))
    return stamp.astimezone(datetime.timezone.utc)


def _unrecognized(raw: str, node: str, service: str) -> LogRecord:
    return LogRecord(
        timestamp=None,
        node=node,
        service=service,
        level=EMPTY,
        message=_clean(raw),
        request_ids=_request_ids(raw),
    )


def parse_line(line: str, node: str, service: str) -> LogRecord:
    """Parse one oslo.log line; unknown lines are kept with level ``-``.

    Timestamps without a zone are taken as UTC; explicit offsets are
    converted to UTC. ``request_ids`` come from the context bracket of an
    oslo.log line, or from anywhere in an unrecognized line.
    """
    raw = line.rstrip("\r\n")
    match = _OSLO_RE.fullmatch(raw)
    if match is None:
        return _unrecognized(raw, node, service)
    level = match.group("level").upper()
    level = _LEVEL_ALIASES.get(level, level)
    if level not in LEVELS:
        return _unrecognized(raw, node, service)
    try:
        timestamp = _parse_timestamp(
            match.group("date"), match.group("time"), match.group("frac"), match.group("tz")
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
        message=_clean(rest),
        request_ids=_request_ids(ctx.group("ctx")) if ctx else (),
    )


def format_timestamp(stamp: Optional[datetime.datetime]) -> str:
    """``YYYY-MM-DDTHH:MM:SS.mmmZ`` in UTC, or ``-`` for no timestamp."""
    if stamp is None:
        return EMPTY
    utc = stamp.astimezone(datetime.timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"


def format_record(record: LogRecord) -> str:
    """``timestamp | node | service | level | message`` as one redacted line.

    Fields are cleaned and cut again (node/service/level to MAX_NAME_LEN,
    message to MAX_VALUE_LEN) so directly constructed records are safe too.
    """
    fields = (
        (record.node, MAX_NAME_LEN),
        (record.service, MAX_NAME_LEN),
        (record.level, MAX_NAME_LEN),
        (record.message, MAX_VALUE_LEN),
    )
    cleaned = [_clean(str(value), limit) or EMPTY for value, limit in fields]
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
