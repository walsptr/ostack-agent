"""Shape server records into the compact field sets ``ostack info`` prints.

Accepts both raw Nova API keys (``OS-EXT-SRV-ATTR:host``, ``created``,
``tenant_id``) and openstacksdk attribute names (``compute_host``,
``created_at``, ``project_id``). Only the selected fields are returned, so
anything else in the record (``adminPass``, metadata, user_data) never
reaches the output.
"""

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

LIST_COLUMNS = ("id", "name", "status", "host", "flavor", "created")

DETAIL_FIELDS = (
    "id",
    "name",
    "status",
    "task_state",
    "vm_state",
    "power_state",
    "host",
    "hypervisor_hostname",
    "flavor",
    "image",
    "addresses",
    "fault",
    "created",
    "updated",
    "project_id",
)

# Output field -> source keys, first present non-empty value wins.
_SOURCES: Dict[str, Tuple[str, ...]] = {
    "id": ("id",),
    "name": ("name",),
    "status": ("status",),
    "task_state": ("OS-EXT-STS:task_state", "task_state"),
    "vm_state": ("OS-EXT-STS:vm_state", "vm_state"),
    "power_state": ("OS-EXT-STS:power_state", "power_state"),
    "host": ("OS-EXT-SRV-ATTR:host", "compute_host"),
    "hypervisor_hostname": ("OS-EXT-SRV-ATTR:hypervisor_hostname", "hypervisor_hostname"),
    "flavor": ("flavor",),
    "image": ("image",),
    "addresses": ("addresses",),
    "fault": ("fault",),
    "created": ("created", "created_at"),
    "updated": ("updated", "updated_at"),
    "project_id": ("tenant_id", "project_id"),
}

# nova.compute.power_state
_POWER_STATES = {
    0: "NOSTATE",
    1: "RUNNING",
    3: "PAUSED",
    4: "SHUTDOWN",
    6: "CRASHED",
    7: "SUSPENDED",
}


def _pick(record: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        value = record.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _ref_name(value: Any) -> Optional[str]:
    """Flavor/image: a dict (``original_name``/``name``/``id``) or a bare ID."""
    if isinstance(value, Mapping):
        for key in ("original_name", "name", "id"):
            if value.get(key):
                return str(value[key])
        return None
    if value in (None, ""):
        return None
    return str(value)


def _image(value: Any) -> Optional[str]:
    name = _ref_name(value)
    # Nova returns image "" for boot-from-volume servers.
    return name if name else "(boot from volume)"


def _power_state(value: Any) -> Any:
    if isinstance(value, int) and not isinstance(value, bool):
        return _POWER_STATES.get(value, str(value))
    return value


def _addresses(value: Any) -> Optional[str]:
    """``{"net": [{"addr": ...}, ...]}`` -> ``net=a,b; net2=c``."""
    if not isinstance(value, Mapping):
        return None
    parts: List[str] = []
    for network in sorted(value, key=str):
        entries = value[network]
        addrs: List[str] = []
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, Mapping) and entry.get("addr"):
                    addrs.append(str(entry["addr"]))
        parts.append("{}={}".format(network, ",".join(addrs)))
    return "; ".join(parts) or None


def _fault(value: Any) -> Optional[Dict[str, Any]]:
    """Keep only ``code`` and ``message`` (never the traceback ``details``)."""
    if not isinstance(value, Mapping):
        return None
    fault = {key: value[key] for key in ("code", "message") if value.get(key) is not None}
    return fault or None


def _field(record: Mapping[str, Any], name: str) -> Any:
    value = _pick(record, _SOURCES[name])
    if name == "flavor":
        return _ref_name(value)
    if name == "image":
        return _image(value)
    if name == "power_state":
        return _power_state(value)
    if name == "addresses":
        return _addresses(value)
    if name == "fault":
        return _fault(value)
    return value


def server_summary(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for one row of ``ostack info server``."""
    return {name: _field(record, name) for name in LIST_COLUMNS}


def server_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for ``ostack info server <ID>``."""
    return {name: _field(record, name) for name in DETAIL_FIELDS}
