"""Shape compute service records into the fields ``ostack info service`` prints.

Accepts raw Nova ``os-services`` keys (``zone``, ``forced_down``) and
openstacksdk attribute names (``availability_zone``, ``is_forced_down``).
Only the selected fields are returned.
"""

from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ostack_agent.api.servers import pick

LIST_COLUMNS = (
    "id",
    "binary",
    "host",
    "zone",
    "status",
    "state",
    "updated_at",
    "disabled_reason",
)

DETAIL_FIELDS = LIST_COLUMNS + ("forced_down",)

# Output field -> source keys, first present non-empty value wins.
_SOURCES: Dict[str, Tuple[str, ...]] = {
    "id": ("id",),
    "binary": ("binary", "name"),
    "host": ("host",),
    "zone": ("zone", "availability_zone"),
    "status": ("status",),
    "state": ("state",),
    "updated_at": ("updated_at",),
    "disabled_reason": ("disabled_reason",),
    "forced_down": ("forced_down", "is_forced_down"),
}


def service_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Selected fields of one compute service (also used for list rows)."""
    return {name: pick(record, _SOURCES[name]) for name in DETAIL_FIELDS}


def service_rows(records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Rows sorted by ``host``, then ``binary``."""
    rows = [service_detail(record) for record in records]
    return sorted(rows, key=lambda row: (str(row["host"] or ""), str(row["binary"] or "")))


def find_by_id(records: Iterable[Mapping[str, Any]], service_id: str) -> Optional[Dict[str, Any]]:
    """The service whose ``id`` equals ``service_id`` exactly, else ``None``."""
    for record in records:
        record_id = record.get("id")
        if record_id is not None and str(record_id) == service_id:
            return service_detail(record)
    return None
