"""Shape port records into the fields ``ostack info port`` prints.

Accepts raw Neutron keys (``binding:host_id``, ``binding:vif_type``,
``security_groups``, ``admin_state_up``) and openstacksdk attribute names
(``binding_host_id``, ``binding_vif_type``, ``security_group_ids``,
``is_admin_state_up``). Only the selected fields are returned:
``binding:profile``, ``binding:vif_details`` and anything else never reach
the output.
"""

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ostack_agent.api.servers import pick

LIST_COLUMNS = (
    "id",
    "name",
    "status",
    "network_id",
    "device_owner",
    "device_id",
    "binding_host_id",
)
# `ostack info port --all-projects`: the owning project of every row.
ALL_PROJECTS_COLUMNS = LIST_COLUMNS + ("project_id",)

DETAIL_FIELDS = LIST_COLUMNS + (
    "mac_address",
    "fixed_ips",
    "admin_state_up",
    "binding_vif_type",
    "binding_vnic_type",
    "security_group_ids",
    "updated_at",
)

# Output field -> source keys, first present non-empty value wins.
_SOURCES: Dict[str, Tuple[str, ...]] = {
    "id": ("id",),
    "name": ("name",),
    "status": ("status",),
    "network_id": ("network_id",),
    "device_owner": ("device_owner",),
    "device_id": ("device_id",),
    "binding_host_id": ("binding:host_id", "binding_host_id"),
    "mac_address": ("mac_address",),
    "fixed_ips": ("fixed_ips",),
    "admin_state_up": ("admin_state_up", "is_admin_state_up"),
    "binding_vif_type": ("binding:vif_type", "binding_vif_type"),
    "binding_vnic_type": ("binding:vnic_type", "binding_vnic_type"),
    "security_group_ids": ("security_groups", "security_group_ids"),
    "updated_at": ("updated_at",),
    "project_id": ("project_id", "tenant_id"),
}


def _fixed_ips(value: Any) -> Optional[str]:
    """``[{"subnet_id": s, "ip_address": ip}, ...]`` -> ``s=ip,s2=ip2``."""
    if not isinstance(value, list):
        return None
    parts: List[str] = []
    for entry in value:
        if not isinstance(entry, Mapping) or not entry.get("ip_address"):
            continue
        address = str(entry["ip_address"])
        subnet = entry.get("subnet_id")
        parts.append(f"{subnet}={address}" if subnet else address)
    return ",".join(parts) or None


def _security_groups(value: Any) -> Optional[List[str]]:
    if not isinstance(value, list):
        return None
    return [str(item) for item in value if item not in (None, "")] or None


def _field(record: Mapping[str, Any], name: str) -> Any:
    value = pick(record, _SOURCES[name])
    if name == "fixed_ips":
        return _fixed_ips(value)
    if name == "security_group_ids":
        return _security_groups(value)
    return value


def port_summary(
    record: Mapping[str, Any], columns: Sequence[str] = LIST_COLUMNS
) -> Dict[str, Any]:
    """Fields for one row of ``ostack info port`` (``columns``: list or
    :data:`ALL_PROJECTS_COLUMNS`)."""
    return {name: _field(record, name) for name in columns}


def port_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for ``ostack info port <ID|name>``."""
    return {name: _field(record, name) for name in DETAIL_FIELDS}
