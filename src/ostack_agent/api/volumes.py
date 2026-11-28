"""Shape volume records into the fields ``ostack info volume`` prints.

Accepts raw Cinder keys (``os-vol-host-attr:host``,
``os-vol-tenant-attr:tenant_id``, ``os-vol-mig-status-attr:migstat``,
``bootable`` as the string ``"true"``/``"false"``) and openstacksdk attribute
names (``host``, ``project_id``, ``migration_status``, ``is_bootable``,
``is_encrypted``, ``is_multiattach``). Only the selected fields are returned:
``metadata``, ``volume_image_metadata``, ``encryption_key_id``,
``connection_info``, the migration ``name_id`` and the raw attachment records
(``host_name``, ``attachment_id``) never reach the output.
"""

from typing import Any, Dict, List, Mapping, Optional, Tuple

from ostack_agent.api.servers import pick

LIST_COLUMNS = (
    "id",
    "name",
    "status",
    "size",
    "volume_type",
    "attached_to",
    "host",
)

DETAIL_FIELDS = LIST_COLUMNS + (
    "availability_zone",
    "bootable",
    "multiattach",
    "encrypted",
    "attachments",
    "migration_status",
    "replication_status",
    "project_id",
    "created_at",
    "updated_at",
)

# Output field -> source keys, first present non-empty value wins.
_SOURCES: Dict[str, Tuple[str, ...]] = {
    "id": ("id",),
    "name": ("name",),
    "status": ("status",),
    "size": ("size",),
    "volume_type": ("volume_type",),
    "attached_to": ("attachments",),
    "host": ("os-vol-host-attr:host", "host"),
    "availability_zone": ("availability_zone",),
    "bootable": ("bootable", "is_bootable"),
    "multiattach": ("multiattach", "is_multiattach"),
    "encrypted": ("encrypted", "is_encrypted"),
    "attachments": ("attachments",),
    "migration_status": ("os-vol-mig-status-attr:migstat", "migration_status"),
    "replication_status": ("replication_status",),
    "project_id": ("os-vol-tenant-attr:tenant_id", "project_id"),
    "created_at": ("created_at",),
    "updated_at": ("updated_at",),
}

_BOOL_FIELDS = frozenset(("bootable", "multiattach", "encrypted"))


def _bool(value: Any) -> Optional[bool]:
    """Cinder returns ``bootable`` as ``"true"``/``"false"``; the SDK as bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    return None


def _attachment_entries(value: Any) -> List[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, Mapping) and entry.get("server_id")]


def _attached_to(value: Any) -> Optional[str]:
    """Server IDs of the attachments, comma separated."""
    ids = [str(entry["server_id"]) for entry in _attachment_entries(value)]
    return ",".join(ids) or None


def _attachments(value: Any) -> Optional[str]:
    """``[{"server_id": s, "device": d, ...}, ...]`` -> ``s:d,s2:d2``."""
    parts: List[str] = []
    for entry in _attachment_entries(value):
        server_id = str(entry["server_id"])
        device = entry.get("device")
        parts.append(f"{server_id}:{device}" if device else server_id)
    return ",".join(parts) or None


def _field(record: Mapping[str, Any], name: str) -> Any:
    value = pick(record, _SOURCES[name])
    if name == "attached_to":
        return _attached_to(value)
    if name == "attachments":
        return _attachments(value)
    if name in _BOOL_FIELDS:
        return _bool(value)
    return value


def volume_summary(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for one row of ``ostack info volume``."""
    return {name: _field(record, name) for name in LIST_COLUMNS}


def volume_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for ``ostack info volume <ID|name>``."""
    return {name: _field(record, name) for name in DETAIL_FIELDS}
