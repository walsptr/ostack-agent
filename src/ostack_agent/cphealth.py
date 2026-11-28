"""Control plane health parsers (pure functions, no I/O).

Two outputs are understood, both produced by the node wrapper (protocol v2):

* ``crm_mon --one-shot --inactive`` (``cp pacemaker``) -> :class:`PacemakerStatus`
* ``podman ps --all --format '{{.Names}}|{{.Status}}'`` (``cp containers``)
  -> :class:`ContainerStatus`

The parsers only accept lines that were **already** cleaned and redacted by
:func:`ostack_agent.normalize.clean_line` (one line, no escape or control
characters, secrets masked, length capped). As a second line of defence a
line that is not a printable ``str`` is ignored. Every name that reaches a
result must match a strict pattern, and every list is capped, so the result
stays short and safe to feed to an LLM.

All regexes are anchored and use disjoint character classes so matching is
linear in the line length.
"""

import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

# Bundles always reported (in this order); missing ones are listed.
KEY_BUNDLES = (
    "galera-bundle",
    "rabbitmq-bundle",
    "redis-bundle",
    "haproxy-bundle",
    "ovn-dbs-bundle",
)
MAX_OTHER_BUNDLES = 10
MAX_BUNDLE_ISSUES = 10
MAX_FAILED_ACTIONS = 10
MAX_FAILED_ACTION_LEN = 200
MAX_NODE_NAMES = 32
MAX_CONTAINER_NAMES = 20
MAX_STATUS_LEN = 60

# Instance states that count as healthy (pacemaker 2.1 names). The older
# Master/Slave names are deliberately not here: on RHOSP 17.1 they would be
# unexpected, so they are reported (fail safe).
HEALTHY_STATES = frozenset({"Started", "Promoted", "Unpromoted"})
# Any of these in a status makes the instance unhealthy whatever its state.
UNHEALTHY_MARKERS = ("(blocked)", "(unmanaged)", "(failed)", "(disabled)", "FAILED")
MAX_OTHER_NODES = 32
MAX_STOPPED_RESOURCES = 20
MAINTENANCE_BANNER = "Resource management is DISABLED"
# Status recorded for a bundle replica line that does not parse.
UNRECOGNIZED = "unrecognized"

_NODE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_RESOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}")
_CONTAINER_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")

_PREFIX = r"(?:\* )?"
_DC_RE = re.compile(_PREFIX + r"Current DC: (?P<dc>\S+)(?P<rest>.*)")
_NODE_LIST_RE = re.compile(_PREFIX + r"(?P<kind>Online|OFFLINE|Standby): \[ (?P<names>[^\[\]]*)\]")
_NODE_STATE_RE = re.compile(_PREFIX + r"Node (?P<name>[^\s:]+): (?P<state>.+)")
_BUNDLE_RE = re.compile(_PREFIX + r"Container bundle(?: set)?: (?P<name>[^\s\[\]:]+)(?: \[.*)?")
_INSTANCE_RE = re.compile(r"\* (?P<name>[^\s()]+) \((?P<agent>[^()\s]*)\): (?P<status>.+)")
_SECTION_RE = re.compile(r"[A-Z][A-Za-z ]*:")
_EXITED_RE = re.compile(r"Exited \((?P<code>-?[0-9]{1,5})\)")


@dataclass(frozen=True)
class Capped:
    """At most N items of a list plus how many were left out."""

    items: Tuple[str, ...] = ()
    omitted: int = 0


@dataclass(frozen=True)
class BundleSummary:
    """One pacemaker bundle: instance counts and the unhealthy instances.

    ``unhealthy`` items are ``"<instance> <status>"`` (status shortened).
    """

    name: str
    total: int = 0
    healthy: int = 0
    unhealthy: Capped = Capped()


@dataclass(frozen=True)
class PacemakerStatus:
    """Cluster-wide view from ``crm_mon``; ``parsed=False`` if unrecognized.

    ``quorum`` is ``None`` when the output did not say. ``maintenance_mode``
    is set by the ``*** Resource management is DISABLED ***`` banner.
    ``other`` lists nodes in any other state as ``"<node> <state>"``
    (maintenance, pending, ...). ``stopped_resources`` lists unhealthy
    top-level (non-bundle) resources as ``"<name> <status>"``.
    Non-key bundles beyond the cap are counted in ``bundles_omitted``
    (unhealthy ones are kept first; ``bundles_omitted_unhealthy`` counts
    unhealthy bundles that still did not fit). ``truncated`` is set by the
    caller when the output was cut before parsing (never set by the parser).
    """

    parsed: bool = False
    quorum: Optional[bool] = None
    dc: Optional[str] = None
    maintenance_mode: bool = False
    online: Capped = Capped()
    offline: Capped = Capped()
    standby: Capped = Capped()
    other: Capped = Capped()
    bundles: Tuple[BundleSummary, ...] = ()
    bundles_omitted: int = 0
    bundles_omitted_unhealthy: int = 0
    missing_bundles: Tuple[str, ...] = ()
    stopped_resources: Capped = Capped()
    failed_actions: Capped = Capped()
    truncated: bool = False


@dataclass(frozen=True)
class ContainerStatus:
    """Summary of ``podman ps --all`` on one node.

    ``other`` lists containers neither ``Up`` nor ``Exited (N)`` as
    ``"<name> <status>"`` (Created, Paused, Stopping, Restarting ...).
    ``truncated`` is set by the caller when the output was cut before parsing.
    """

    total: int = 0
    running: int = 0
    unhealthy: Capped = Capped()
    exited_nonzero: Capped = Capped()
    other: Capped = Capped()
    malformed: int = 0
    truncated: bool = False


def _cap(items: Sequence[str], limit: int) -> Capped:
    return Capped(tuple(items[:limit]), max(len(items) - limit, 0))


def _usable(lines: Iterable[str]) -> List[str]:
    """Defensive: keep only printable, non-empty ``str`` lines."""
    return [line for line in lines if isinstance(line, str) and line and line.isprintable()]


def _shorten(text: str, limit: int = MAX_STATUS_LEN) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def is_healthy(status: str) -> bool:
    """True if a resource status is a healthy state with no problem marker."""
    words = status.split()
    if not words or words[0] not in HEALTHY_STATES:
        return False
    return not any(marker in status for marker in UNHEALTHY_MARKERS)


def _add_unique(target: List[str], name: str) -> None:
    if _NODE_NAME_RE.fullmatch(name) is not None and name not in target:
        target.append(name)


class _Bundle:
    def __init__(self, name: str) -> None:
        self.name = name
        self.total = 0
        self.healthy = 0
        self.issues: List[str] = []

    def add(self, instance: str, status: str) -> None:
        self.total += 1
        if is_healthy(status):
            self.healthy += 1
            return
        self.issues.append(f"{instance} {_shorten(status)}")

    def summary(self) -> BundleSummary:
        return BundleSummary(
            name=self.name,
            total=self.total,
            healthy=self.healthy,
            unhealthy=_cap(self.issues, MAX_BUNDLE_ISSUES),
        )


def _replica_name(line: str, bundle: str) -> Optional[str]:
    """Instance name if ``line`` names a replica of ``bundle``, else None.

    A first token that is not a valid resource name is shown as
    ``<bundle>-?`` so no unexpected text reaches the result.
    """
    words = (line[2:] if line.startswith("* ") else line).split()
    if not words or not words[0].startswith(bundle + "-"):
        return None
    token = words[0]
    return token if _RESOURCE_RE.fullmatch(token) else f"{bundle}-?"


def _quorum(rest: str) -> Optional[bool]:
    if "partition WITHOUT quorum" in rest:
        return False
    if "partition with quorum" in rest:
        return True
    return None


def parse_crm_mon(lines: Iterable[str]) -> PacemakerStatus:
    """Summarize cleaned ``crm_mon --one-shot --inactive`` lines."""
    usable = _usable(lines)
    if not any(line in ("Cluster Summary:", "Node List:") for line in usable):
        return PacemakerStatus(parsed=False)

    quorum: Optional[bool] = None
    dc: Optional[str] = None
    nodes: Dict[str, List[str]] = {"online": [], "offline": [], "standby": []}
    other_nodes: List[str] = []
    stopped: List[str] = []
    maintenance = False
    bundles: List[_Bundle] = []
    current: Optional[_Bundle] = None
    failed: List[str] = []
    section = ""

    for line in usable:
        if line.strip("* ") == MAINTENANCE_BANNER:
            maintenance = True
            continue
        if _SECTION_RE.fullmatch(line):
            section = line
            current = None
            continue
        if section == "Failed Resource Actions:":
            if line.startswith("* "):
                text = line[2:]
                if len(text) > MAX_FAILED_ACTION_LEN:
                    text = text[: MAX_FAILED_ACTION_LEN - 3] + "..."
                failed.append(text)
            continue

        match = _DC_RE.fullmatch(line)
        if match:
            name = match.group("dc")
            if _NODE_NAME_RE.fullmatch(name) and name != "NONE":
                dc = name
            quorum = _quorum(match.group("rest"))
            continue
        match = _NODE_LIST_RE.fullmatch(line)
        if match:
            kind = {"Online": "online", "OFFLINE": "offline", "Standby": "standby"}
            for name in match.group("names").split():
                _add_unique(nodes[kind[match.group("kind")]], name)
            continue
        match = _NODE_STATE_RE.fullmatch(line)
        if match:
            name = match.group("name")
            state = match.group("state").lower()
            if "standby" in state:
                _add_unique(nodes["standby"], name)
            elif "offline" in state or "unclean" in state:
                _add_unique(nodes["offline"], name)
            elif state == "online":
                _add_unique(nodes["online"], name)
            elif _NODE_NAME_RE.fullmatch(name) is not None:
                other_nodes.append(f"{name} {_shorten(match.group('state'))}")
            continue
        match = _BUNDLE_RE.fullmatch(line)
        if match:
            name = match.group("name")
            current = None
            if _RESOURCE_RE.fullmatch(name) and all(b.name != name for b in bundles):
                current = _Bundle(name)
                bundles.append(current)
            continue
        match = _INSTANCE_RE.fullmatch(line)
        if match and _RESOURCE_RE.fullmatch(match.group("name")):
            instance, status = match.group("name"), match.group("status")
            # Instances are named after their bundle (galera-bundle-0,
            # haproxy-bundle-podman-0); anything else ends the bundle.
            if current is not None and instance.startswith(current.name + "-"):
                current.add(instance, status)
                continue
            if section == "Full List of Resources:" and not is_healthy(status):
                stopped.append(f"{instance} {_shorten(status)}")
        elif current is not None:
            # A replica line in a shape we do not understand still counts as
            # an (unhealthy) instance, so the bundle cannot look healthy.
            replica = _replica_name(line, current.name)
            if replica is not None:
                current.add(replica, UNRECOGNIZED)
                continue
        current = None

    by_name = {b.name: b for b in bundles}
    key = [by_name[name].summary() for name in KEY_BUNDLES if name in by_name]
    # Unhealthy bundles first (stable sort) so the cap drops healthy ones.
    others = sorted(
        (b.summary() for b in bundles if b.name not in KEY_BUNDLES),
        key=lambda b: b.healthy == b.total,
    )
    hidden = others[MAX_OTHER_BUNDLES:]
    return PacemakerStatus(
        parsed=True,
        quorum=quorum,
        dc=dc,
        maintenance_mode=maintenance,
        online=_cap(nodes["online"], MAX_NODE_NAMES),
        offline=_cap(nodes["offline"], MAX_NODE_NAMES),
        standby=_cap(nodes["standby"], MAX_NODE_NAMES),
        other=_cap(other_nodes, MAX_OTHER_NODES),
        bundles=tuple(key + others[:MAX_OTHER_BUNDLES]),
        bundles_omitted=len(hidden),
        bundles_omitted_unhealthy=sum(1 for b in hidden if b.healthy != b.total),
        missing_bundles=tuple(name for name in KEY_BUNDLES if name not in by_name),
        stopped_resources=_cap(stopped, MAX_STOPPED_RESOURCES),
        failed_actions=_cap(failed, MAX_FAILED_ACTIONS),
    )


def parse_podman_ps(lines: Iterable[str]) -> ContainerStatus:
    """Summarize cleaned ``podman ps --all --format '{{.Names}}|{{.Status}}'`` lines."""
    total = running = malformed = 0
    unhealthy: List[str] = []
    exited: List[str] = []
    other: List[str] = []
    for line in lines:
        if isinstance(line, str) and line == "":
            continue
        if not isinstance(line, str) or not line.isprintable() or "|" not in line:
            malformed += 1
            continue
        name, status = line.split("|", 1)
        if _CONTAINER_RE.fullmatch(name) is None:
            malformed += 1
            continue
        total += 1
        if status.startswith("Up"):
            running += 1
            if "(unhealthy)" in status:
                unhealthy.append(name)
            continue
        match = _EXITED_RE.match(status)
        if match is None:
            other.append(f"{name} {_shorten(status)}".rstrip())
        elif int(match.group("code")) != 0:
            exited.append(name)
    return ContainerStatus(
        total=total,
        running=running,
        unhealthy=_cap(unhealthy, MAX_CONTAINER_NAMES),
        exited_nonzero=_cap(exited, MAX_CONTAINER_NAMES),
        other=_cap(other, MAX_CONTAINER_NAMES),
        malformed=malformed,
    )
