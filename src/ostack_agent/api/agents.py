"""Shape network agent records into the fields ``ostack info agent`` prints.

Accepts raw Neutron keys (``alive``, ``admin_state_up``,
``heartbeat_timestamp``) and openstacksdk attribute names (``is_alive``,
``is_admin_state_up``, ``last_heartbeat_at``). Only the selected fields are
returned: ``configurations`` (bridge mappings, internal paths) and anything
else never reach the output.
"""

from typing import Any, Dict, Iterable, List, Mapping, Tuple

from ostack_agent.api.servers import pick

LIST_COLUMNS = (
    "id",
    "agent_type",
    "host",
    "availability_zone",
    "alive",
    "admin_state_up",
    "binary",
)

# Neutron filters the agent list by policy and answers 200 with an empty list
# for a caller that may not see agents (e.g. ``reader`` on RHOSP 17.1), so an
# empty list does not prove that there are no agents.
EMPTY_NOTE = (
    "no agents visible; network agents usually need admin, the list may be filtered by policy"
)

DETAIL_FIELDS = LIST_COLUMNS + ("topic", "created_at", "heartbeat_timestamp", "description")

# Output field -> source keys, first present non-empty value wins.
_SOURCES: Dict[str, Tuple[str, ...]] = {
    "id": ("id",),
    "agent_type": ("agent_type",),
    "host": ("host",),
    "availability_zone": ("availability_zone",),
    "alive": ("alive", "is_alive"),
    "admin_state_up": ("admin_state_up", "is_admin_state_up"),
    "binary": ("binary",),
    "topic": ("topic",),
    "created_at": ("created_at",),
    "heartbeat_timestamp": ("heartbeat_timestamp", "last_heartbeat_at"),
    "description": ("description",),
}


def agent_summary(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for one row of ``ostack info agent``."""
    return {name: pick(record, _SOURCES[name]) for name in LIST_COLUMNS}


def agent_detail(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Fields for ``ostack info agent <ID>``."""
    return {name: pick(record, _SOURCES[name]) for name in DETAIL_FIELDS}


def agent_rows(records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """List rows sorted by ``host``, then ``binary``."""
    rows = [agent_summary(record) for record in records]
    return sorted(rows, key=lambda row: (str(row["host"] or ""), str(row["binary"] or "")))
