"""Shape the current application credential for ``ostack info credential``.

Pure: no I/O, no clock read unless the default ``now_fn`` is used. Only the
allowlisted fields :data:`FIELDS` (plus ``expires_in_seconds`` in JSON) ever
leave this module; ``secret``, ``roles``, ``access_rules``, ``description``,
``project_id`` and ``user_id`` of the Keystone record are dropped.

``expires_at`` is normalized to ISO8601 UTC (``YYYY-MM-DDTHH:MM:SSZ``):
Keystone returns a naive UTC timestamp (``2027-01-15T08:30:00.000000``);
offsets and ``Z`` are accepted too. ``null`` means the credential never
expires (``never``); anything that cannot be parsed is ``unknown`` and the
raw value is never shown.
"""

import datetime
import math
import re
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

__all__ = [
    "FIELDS",
    "JSON_FIELDS",
    "NEVER",
    "UNKNOWN",
    "credential_view",
    "format_remaining",
    "parse_expires_at",
    "utc_now",
]

FIELDS = ("id", "name", "expires_at", "expires_in")
JSON_FIELDS = FIELDS + ("expires_in_seconds",)

NEVER = "never"
UNKNOWN = "unknown"
EXPIRED = "expired"
NO_REMAINING = "-"

# Longest accepted timestamp text; longer values are not parsed at all.
_MAX_TIMESTAMP_LEN = 40
# Longest id/name kept (Keystone limits both to 255 characters).
_MAX_TEXT_LEN = 255

_TIMESTAMP = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.(\d{1,9}))?"
    r"(Z|[+-]\d{2}:?\d{2})?",
    re.ASCII | re.IGNORECASE,
)

NowFn = Callable[[], datetime.datetime]


def utc_now() -> datetime.datetime:
    """Current time, timezone-aware UTC (the default clock)."""
    return datetime.datetime.now(datetime.timezone.utc)


def _offset(text: Optional[str]) -> datetime.timezone:
    if text is None or text.upper() == "Z":
        return datetime.timezone.utc
    sign = -1 if text[0] == "-" else 1
    digits = text[1:].replace(":", "")
    delta = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return datetime.timezone(sign * delta)


def parse_expires_at(value: Any) -> Optional[datetime.datetime]:
    """Aware UTC datetime of a Keystone ``expires_at`` string, else ``None``.

    Naive timestamps are UTC (Keystone stores UTC). Fractions of a second
    are dropped. Non-strings (numbers, lists, booleans) are not parsed.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > _MAX_TIMESTAMP_LEN:
        return None
    match = _TIMESTAMP.fullmatch(text)
    if match is None:
        return None
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    try:
        tz = _offset(match.group(8))
        parsed = datetime.datetime(year, month, day, hour, minute, second, tzinfo=tz)
        return parsed.astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError):
        return None


def format_remaining(seconds: int) -> str:
    """Short remaining time: ``3d 4h``, ``5h 10m``, ``42m``, ``30s`` or ``expired``."""
    if seconds <= 0:
        return EXPIRED
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def _as_utc(now: datetime.datetime) -> datetime.datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def _expiry(value: Any, now_fn: NowFn) -> Tuple[str, str, Optional[int]]:
    if value is None:
        return NEVER, NO_REMAINING, None
    expires = parse_expires_at(value)
    if expires is None:
        return UNKNOWN, NO_REMAINING, None
    seconds = math.floor((expires - _as_utc(now_fn())).total_seconds())
    return expires.strftime("%Y-%m-%dT%H:%M:%SZ"), format_remaining(seconds), seconds


def _text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:_MAX_TEXT_LEN] or None


def credential_view(record: Mapping[str, Any], now_fn: NowFn = utc_now) -> Dict[str, Any]:
    """Allowlisted fields of one application credential record.

    Keys are :data:`JSON_FIELDS` in order; text output shows :data:`FIELDS`.
    ``expires_in_seconds`` is negative once expired and ``None`` for
    ``never``/``unknown``.
    """
    expires_at, expires_in, seconds = _expiry(record.get("expires_at"), now_fn)
    return {
        "id": _text(record.get("id")),
        "name": _text(record.get("name")),
        "expires_at": expires_at,
        "expires_in": expires_in,
        "expires_in_seconds": seconds,
    }
