"""Shape hypervisor records into the compact field sets ``ostack info`` prints.

Accepts raw Nova ``os-hypervisors`` keys (``hypervisor_hostname``,
``memory_mb``, ``service.host``) and openstacksdk attribute names (``name``,
``memory_size``, ``service_details``). Only the selected fields are returned:
``cpu_info``, ``servers`` and anything else never reach the output. Fields
removed by newer microversions (vcpus/memory/disk since 2.88) are ``None``.
"""

from typing import Any, Dict, Iterable, List, Mapping, Tuple

from ostack_agent.api.servers import pick

LIST_COLUMNS = ("id", "name", "state", "status", "type", "host_ip", "running_vms")

DETAIL_FIELDS = (
    "id",
    "name",
    "state",
    "status",
    "type",
    "host_ip",
    "vcpus",
    "vcpus_used",
    "memory_mb",
    "memory_mb_used",
    "local_gb",
    "local_gb_used",
    "running_vms",
    "service_host",
    "disabled_reason",
)

# Output field -> source keys, first present non-empty value wins.
_SOURCES: Dict[str, Tuple[str, ...]] = {
    "id": ("id",),
    "name": ("hypervisor_hostname", "name"),
    "state": ("state",),
    "status": ("status",),
    "type": ("hypervisor_type",),
    "host_ip": ("host_ip",),
    "vcpus": ("vcpus",),
    "vcpus_used": ("vcpus_used",),
    "memory_mb": ("memory_mb", "memory_size"),
    "memory_mb_used": ("memory_mb_used", "memory_used"),
    "local_gb": ("local_gb", "local_disk_size"),
    "local_gb_used": ("local_gb_used", "local_disk_used"),
    "running_vms": ("running_vms",),
}

# Fields read from the nested service mapping.
_SERVICE_FIELDS = {"service_host": "host", "disabled_reason": "disabled_reason"}


def _field(record: Mapping[str, Any], name: str) -> Any:
    if name in _SERVICE_FIELDS:
        service = pick(record, ("service", "service_details"))
        if not isinstance(service, Mapping):
            return None
        return pick(service, (_SERVICE_FIELDS[name],))
    return pick(record, _SOURCES[name])


def hypervisor_summary(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for one row of ``ostack info hypervisor``."""
    return {name: _field(record, name) for name in LIST_COLUMNS}


def hypervisor_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for ``ostack info hypervisor <ID>``."""
    return {name: _field(record, name) for name in DETAIL_FIELDS}


def hypervisor_rows(records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """List rows sorted by ``name``."""
    rows = [hypervisor_summary(record) for record in records]
    return sorted(rows, key=lambda row: str(row["name"] or ""))
