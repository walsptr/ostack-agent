"""Shape server records into the compact field sets ``ostack info`` prints.

Accepts both raw Nova API keys (``OS-EXT-SRV-ATTR:host``, ``created``,
``tenant_id``) and openstacksdk attribute names (``compute_host``,
``created_at``, ``project_id``). Only the selected fields are returned, so
anything else in the record (``adminPass``, metadata, user_data) never
reaches the output.

The detail view also lists the attached volume IDs and the security group
names. Flavor and volume names are looked up by the caller (``ostack info
server <ID>`` only) and inserted with the pure :func:`with_names`.
"""

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ostack_agent.api.names import label
from ostack_agent.output import one_line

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
    "volumes",
    "addresses",
    "security_groups",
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
    "volumes": ("os-extended-volumes:volumes_attached", "attached_volumes"),
    "addresses": ("addresses",),
    "security_groups": ("security_groups",),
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


def pick(record: Mapping[str, Any], keys: Sequence[str]) -> Any:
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


def _volume_ids(value: Any) -> List[str]:
    """``[{"id": ...}, ...]`` -> unique volume IDs in server order."""
    ids: List[str] = []
    if isinstance(value, list):
        for entry in value:
            volume_id = entry.get("id") if isinstance(entry, Mapping) else None
            if volume_id not in (None, "") and str(volume_id) not in ids:
                ids.append(str(volume_id))
    return ids


def _security_groups(value: Any) -> List[str]:
    """``[{"name": ...}, ...]`` -> unique names, sorted (one line each)."""
    names = set()
    if isinstance(value, list):
        for entry in value:
            name = entry.get("name") if isinstance(entry, Mapping) else entry
            text = one_line(str(name)) if name not in (None, "") else ""
            if text:
                names.add(text)
    return sorted(names)


def _field(record: Mapping[str, Any], name: str) -> Any:
    value = pick(record, _SOURCES[name])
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
    if name == "volumes":
        return _volume_ids(value)
    if name == "security_groups":
        return _security_groups(value)
    return value


def flavor_lookup_id(record: Mapping[str, Any]) -> Optional[str]:
    """Flavor ID to look up, or ``None`` when the record already names it.

    Microversion >= 2.47 embeds the flavor (``original_name``); older ones
    give only ``{"id": X}`` (or a bare ID), which needs one lookup.
    """
    value = record.get("flavor")
    if isinstance(value, Mapping):
        if value.get("original_name") or value.get("name"):
            return None
        value = value.get("id")
    if value in (None, ""):
        return None
    return str(value)


def server_summary(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for one row of ``ostack info server``."""
    return {name: _field(record, name) for name in LIST_COLUMNS}


def server_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for ``ostack info server <ID>``."""
    return {name: _field(record, name) for name in DETAIL_FIELDS}


def with_names(
    detail: Mapping[str, Any],
    flavor_names: Mapping[str, str],
    volume_names: Mapping[str, str],
) -> Dict[str, Any]:
    """A copy of ``detail`` with ``name (id)`` for the resolved IDs.

    ``flavor_names`` holds only the ID from :func:`flavor_lookup_id`;
    unresolved IDs stay plain IDs.
    """
    out = dict(detail)
    flavor = out.get("flavor")
    if isinstance(flavor, str) and flavor in flavor_names:
        out["flavor"] = label(flavor_names[flavor], flavor)
    out["volumes"] = [label(volume_names.get(v), v) for v in out.get("volumes") or []]
    return out
