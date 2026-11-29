"""Shape flavor records into the fields ``ostack info flavor`` prints.

Accepts raw Nova keys (``OS-FLV-EXT-DATA:ephemeral``,
``os-flavor-access:is_public``, ``swap`` as ``""`` for no swap) and
openstacksdk attribute names (``ephemeral``, ``is_public``). Extra specs are
shaped separately by :func:`extra_spec_items`: sorted by key, at most
:data:`MAX_EXTRA_SPECS` entries, every value redacted (by key name and by
content), cleaned of control characters and cut at
:data:`MAX_EXTRA_SPEC_VALUE_LEN`.
"""

from typing import Any, Dict, List, Mapping, Optional, Tuple

from ostack_agent.api.servers import pick
from ostack_agent.output import MAX_VALUE_LEN, one_line, truncate
from ostack_agent.redact import redact_obj, redact_text

LIST_COLUMNS = (
    "id",
    "name",
    "vcpus",
    "ram_mb",
    "disk_gb",
    "ephemeral_gb",
    "is_public",
)

DETAIL_FIELDS = LIST_COLUMNS + ("swap", "rxtx_factor", "description")

MAX_EXTRA_SPECS = 30
MAX_EXTRA_SPEC_VALUE_LEN = 200
# Room for the key in one ``extra_spec: <key>=<value>`` line.
MAX_EXTRA_SPEC_KEY_LEN = MAX_VALUE_LEN - MAX_EXTRA_SPEC_VALUE_LEN - 1

# Output field -> source keys, first present non-empty value wins.
_SOURCES: Dict[str, Tuple[str, ...]] = {
    "id": ("id",),
    "name": ("name", "original_name"),
    "vcpus": ("vcpus",),
    "ram_mb": ("ram",),
    "disk_gb": ("disk",),
    "ephemeral_gb": ("OS-FLV-EXT-DATA:ephemeral", "ephemeral"),
    "is_public": ("os-flavor-access:is_public", "is_public"),
    "swap": ("swap",),
    "rxtx_factor": ("rxtx_factor",),
    "description": ("description",),
}


def _field(record: Mapping[str, Any], name: str) -> Any:
    value = pick(record, _SOURCES[name])
    if name == "swap" and value is None and "swap" in record:
        # Nova returns "" when the flavor has no swap.
        return 0
    if name == "is_public" and not isinstance(value, bool):
        return None
    return value


def flavor_summary(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for one row of ``ostack info flavor``."""
    return {name: _field(record, name) for name in LIST_COLUMNS}


def flavor_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for ``ostack info flavor <ID|name>`` (without extra specs)."""
    return {name: _field(record, name) for name in DETAIL_FIELDS}


def inline_extra_specs(record: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Extra specs already in a flavor record (microversion >= 2.61).

    ``None`` when absent or empty: an empty mapping cannot be told apart from
    "not returned" (the SDK defaults it to ``{}``), so the caller fetches them.
    """
    specs = record.get("extra_specs")
    if isinstance(specs, Mapping) and specs:
        return dict(specs)
    return None


def _clean(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else str(value)
    return truncate(redact_text(one_line(text)), limit)


def extra_spec_items(specs: Mapping[str, Any]) -> Tuple[List[Tuple[str, str]], int]:
    """``(key, value)`` pairs sorted by key, capped, plus the omitted count.

    Values are redacted before they are cut, so truncation can never move a
    secret out of reach of the redaction patterns.
    """
    safe = redact_obj({str(key): value for key, value in specs.items()})
    keys = sorted(safe)
    items: List[Tuple[str, str]] = []
    for key in keys[:MAX_EXTRA_SPECS]:
        value = _clean(safe[key], MAX_EXTRA_SPEC_VALUE_LEN)
        items.append((_clean(key, MAX_EXTRA_SPEC_KEY_LEN), value))
    return items, max(len(keys) - MAX_EXTRA_SPECS, 0)


def extra_spec_lines(specs: Mapping[str, Any]) -> List[str]:
    """``extra_spec: <key>=<value>`` lines (plus an "omitted" line)."""
    items, omitted = extra_spec_items(specs)
    if not items:
        return ["extra_specs: -"]
    lines = [redact_text(f"extra_spec: {key}={value}") for key, value in items]
    if omitted:
        lines.append(f"... {omitted} more extra specs omitted")
    return lines


def unavailable_line(error: str) -> str:
    """Text line shown when the extra specs could not be read."""
    return f"extra_specs: (unavailable: {short_error(error)})"


def short_error(error: str) -> str:
    """One short redacted line for an extra specs read error."""
    return _clean(error, MAX_EXTRA_SPEC_VALUE_LEN)
