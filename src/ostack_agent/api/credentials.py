"""Shape the current application credential for ``ostack info credential``.

Pure: no I/O, no clock read unless the default ``now_fn`` is used. Only the
allowlisted fields :data:`FIELDS` (plus ``expires_in_seconds`` in JSON) ever
leave this module; ``secret``, ``roles``, ``description``, ``project_id`` and
``user_id`` of the Keystone record are dropped, and of ``access_rules`` only
the number of rules is kept (never a path, method or service).

``role`` is the class of the token's role names (:func:`role_class`):
exactly one of :data:`ROLE_CLASSES`; a raw role name is never shown.

``expires_at`` is normalized to ISO8601 UTC (``YYYY-MM-DDTHH:MM:SSZ``):
Keystone returns a naive UTC timestamp (``2027-01-15T08:30:00.000000``);
offsets and ``Z`` are accepted too. ``null`` means the credential never
expires (``never``); anything that cannot be parsed is ``unknown`` and the
raw value is never shown.
"""

import datetime
import math
import re
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

__all__ = [
    "FIELDS",
    "JSON_FIELDS",
    "NEVER",
    "ROLE_CLASSES",
    "UNKNOWN",
    "access_rules_count",
    "credential_view",
    "format_remaining",
    "parse_expires_at",
    "role_class",
    "utc_now",
]

#: Text output fields, in order (the first four are unchanged since M5.4).
FIELDS = ("id", "name", "expires_at", "expires_in", "role", "access_rules")
#: JSON keys, in order (``expires_in_seconds`` is JSON only).
JSON_FIELDS = (
    "id",
    "name",
    "expires_at",
    "expires_in",
    "expires_in_seconds",
    "role",
    "access_rules",
)

ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"
ROLE_READER = "reader"
ROLE_UNKNOWN = "unknown"
#: Every value of ``role``.
ROLE_CLASSES = (ROLE_ADMIN, ROLE_MEMBER, ROLE_READER, ROLE_UNKNOWN)
#: Role names counted as ``member`` (``_member_`` is the legacy name).
_MEMBER_NAMES = frozenset(("member", "_member_"))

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


def role_class(names: Iterable[Any]) -> str:
    """The class of a token's role names: one of :data:`ROLE_CLASSES`.

    ``admin`` when ``admin`` is present; else ``member`` when ``member`` or
    ``_member_`` is; else ``reader`` when ``reader`` is; else ``unknown``
    (also for no names). Names are compared exactly (case-sensitive, as
    already stripped by ``ReadOnlyCloud.current_role_names``); values that
    are not strings are ignored.
    """
    found = {name for name in names if isinstance(name, str)}
    if ROLE_ADMIN in found:
        return ROLE_ADMIN
    if found & _MEMBER_NAMES:
        return ROLE_MEMBER
    if ROLE_READER in found:
        return ROLE_READER
    return ROLE_UNKNOWN


def access_rules_count(record: Mapping[str, Any]) -> Optional[int]:
    """Number of access rules of the record; never their content.

    A list gives its length, a missing key or ``None`` gives ``0`` (no
    rules); any other type gives ``None`` (shown as ``-``, never guessed).
    """
    rules = record.get("access_rules")
    if rules is None:
        return 0
    if isinstance(rules, list):
        return len(rules)
    return None


def credential_view(
    record: Mapping[str, Any],
    now_fn: NowFn = utc_now,
    role_names: Iterable[Any] = (),
) -> Dict[str, Any]:
    """Allowlisted fields of one application credential record.

    Keys are :data:`JSON_FIELDS` in order; text output shows :data:`FIELDS`.
    ``expires_in_seconds`` is negative once expired and ``None`` for
    ``never``/``unknown``. ``role`` is :func:`role_class` of ``role_names``
    (the token's role names), ``access_rules`` is :func:`access_rules_count`.
    """
    expires_at, expires_in, seconds = _expiry(record.get("expires_at"), now_fn)
    return {
        "id": _text(record.get("id")),
        "name": _text(record.get("name")),
        "expires_at": expires_at,
        "expires_in": expires_in,
        "expires_in_seconds": seconds,
        "role": role_class(role_names),
        "access_rules": access_rules_count(record),
    }
