"""Shape quota records into the rows ``ostack info quota`` prints.

Accepts both record shapes for every service:

* raw API: ``{"cores": {"limit": 20, "in_use": 4, "reserved": 0}}``; Neutron
  uses ``used`` and singular names (``network``, ``floatingip``, ...).
* openstacksdk ``to_dict()``: ``{"cores": 20, "usage": {"cores": 4},
  "reservation": {"cores": 0}}``; Neutron uses plural attribute names whose
  values are ``{"limit", "used", "reserved"}`` mappings (or a plain limit).

Only resources on the fixed allowlists below are returned, so anything else
(``injected_file*``, ``metadata_items``, ``fixed_ips``,
``per_volume_gigabytes``, per-volume-type ``gigabytes_<type>``, ``id``,
``location``, ``name``) never reaches the output.
"""

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

COLUMNS = ("service", "resource", "limit", "in_use", "reserved")
JSON_ERROR_FIELD = "error"
UNAVAILABLE = "(unavailable)"
MAX_ERROR_LEN = 200

# Output resource name -> source keys (raw API name first, then SDK name).
_Resources = Tuple[Tuple[str, Tuple[str, ...]], ...]

COMPUTE_RESOURCES: _Resources = (
    ("instances", ("instances",)),
    ("cores", ("cores",)),
    ("ram", ("ram",)),
    ("server_groups", ("server_groups",)),
    ("server_group_members", ("server_group_members",)),
    ("key_pairs", ("key_pairs",)),
)

NETWORK_RESOURCES: _Resources = (
    ("networks", ("network", "networks")),
    ("subnets", ("subnet", "subnets")),
    ("ports", ("port", "ports")),
    ("routers", ("router", "routers")),
    ("floating_ips", ("floatingip", "floating_ips")),
    ("security_groups", ("security_group", "security_groups")),
    ("security_group_rules", ("security_group_rule", "security_group_rules")),
)

VOLUME_RESOURCES: _Resources = (
    ("volumes", ("volumes",)),
    ("gigabytes", ("gigabytes",)),
    ("snapshots", ("snapshots",)),
    ("backups", ("backups",)),
    ("backup_gigabytes", ("backup_gigabytes",)),
)

# Service label (output order) -> allowlisted resources.
SERVICES: Tuple[Tuple[str, _Resources], ...] = (
    ("compute", COMPUTE_RESOURCES),
    ("network", NETWORK_RESOURCES),
    ("volume", VOLUME_RESOURCES),
)

_IN_USE_KEYS = ("in_use", "used")


def _first(mapping: Mapping[str, Any], keys: Sequence[str]) -> Tuple[Optional[str], Any]:
    """First key present with a non-``None`` value (``0`` and ``-1`` count)."""
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return key, value
    return None, None


def _scalar(value: Any) -> Any:
    """Keep plain numbers only; anything else (strings, bools, nested
    structures) is dropped and shown as ``-``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _side_table(record: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    table = record.get(name)
    return table if isinstance(table, Mapping) else {}


def _resource_row(
    service: str, resource: str, keys: Sequence[str], record: Mapping[str, Any]
) -> Dict[str, Any]:
    key, value = _first(record, keys)
    if isinstance(value, Mapping):
        limit = value.get("limit")
        _, in_use = _first(value, _IN_USE_KEYS)
        reserved = value.get("reserved")
    else:
        limit = value
        usage = _side_table(record, "usage")
        reservation = _side_table(record, "reservation")
        lookup = [key] if key is not None else list(keys)
        _, in_use = _first(usage, lookup)
        _, reserved = _first(reservation, lookup)
    return {
        "service": service,
        "resource": resource,
        "limit": _scalar(limit),
        "in_use": _scalar(in_use),
        "reserved": _scalar(reserved),
    }


def quota_rows(
    service: str, resources: _Resources, record: Mapping[str, Any]
) -> List[Dict[str, Any]]:
    """One row per allowlisted resource, in allowlist order."""
    return [_resource_row(service, name, keys, record) for name, keys in resources]


def short_error(message: str) -> str:
    """One line, at most :data:`MAX_ERROR_LEN` characters (input is redacted)."""
    text = " ".join(str(message).split())
    if len(text) > MAX_ERROR_LEN:
        text = text[: MAX_ERROR_LEN - 3] + "..."
    return text


def unavailable_row(service: str, message: str) -> Dict[str, Any]:
    """The single row of a service whose quota could not be read."""
    return {
        "service": service,
        "resource": UNAVAILABLE,
        "limit": None,
        "in_use": None,
        "reserved": None,
        JSON_ERROR_FIELD: short_error(message),
    }


def error_lines(rows: Sequence[Mapping[str, Any]]) -> List[str]:
    """``<service>: <error>`` for each failed service, printed after the table
    so a long message does not widen every table row."""
    return [
        f"{row['service']}: {row[JSON_ERROR_FIELD]}" for row in rows if row.get(JSON_ERROR_FIELD)
    ]
