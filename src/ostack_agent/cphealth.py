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
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

# Bundles every RHOSP 17.1 control plane runs; a missing one is listed.
REQUIRED_BUNDLES = (
    "galera-bundle",
    "rabbitmq-bundle",
    "haproxy-bundle",
)
# Bundles that depend on the deployment (redis is optional in 17.1, OVN DBs
# may run outside pacemaker): reported and judged when present, never missing.
OPTIONAL_BUNDLES = (
    "redis-bundle",
    "ovn-dbs-bundle",
)
# Key bundles are reported first, in this order.
KEY_BUNDLES = REQUIRED_BUNDLES + OPTIONAL_BUNDLES
# Clones whose ``Stopped: [ ... ]`` list is expected on cluster (controller)
# nodes: Instance HA runs compute-unfence-trigger only on the compute remote
# nodes. Exact names only; a stop on any other node is still reported.
CONTROLLER_EXCLUDED_CLONES = ("compute-unfence-trigger-clone",)
MAX_OTHER_BUNDLES = 10
MAX_BUNDLE_ISSUES = 10
MAX_FAILED_ACTIONS = 10
MAX_FAILED_ACTION_LEN = 200
MAX_FAILED_FENCING = 10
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
# Sections whose unhealthy top-level instance lines are stopped resources.
RESOURCE_SECTIONS = frozenset({"Full List of Resources:", "Inactive Resources:"})
FAILED_ACTIONS_SECTION = "Failed Resource Actions:"
FAILED_FENCING_SECTION = "Failed Fencing Actions:"
PENDING_FENCING_SECTION = "Pending Fencing Actions:"
PENDING_PREFIX = "pending: "
ACTION_SECTIONS = frozenset(
    {FAILED_ACTIONS_SECTION, FAILED_FENCING_SECTION, PENDING_FENCING_SECTION}
)
# Shown instead of a node name that is not valid (once per node category).
UNKNOWN_NODE = "node-?"
# Shown instead of a clone name that is not a valid resource name, or for
# a clone list line outside any recognized clone.
UNKNOWN_CLONE = "clone-?"
# Words in a clone header tag that make the whole clone unhealthy.
CLONE_UNHEALTHY_TAGS = frozenset({"blocked", "unmanaged", "failed", "disabled", "maintenance"})

_NODE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_RESOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}")
# Remote node name, or guest node ``<resource>@<host>`` (bundle replicas).
_GUEST_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(?:@[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?")
_CONTAINER_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
# Accepts every name already checked by a stricter pattern plus UNKNOWN_NODE.
_ANY_NODE = re.compile(r".+")

_PREFIX = r"(?:\* )?"
_DC_RE = re.compile(_PREFIX + r"Current DC: (?P<dc>\S+)(?P<rest>.*)")
_NODE_LIST_RE = re.compile(
    _PREFIX + r"(?P<kind>(?:Remote|Guest)?(?:Online|OFFLINE)|Standby): \[ (?P<names>[^\[\]]*)\]"
)
_NODE_STATE_RE = re.compile(
    _PREFIX + r"(?P<kind>Remote|Guest)?Node (?P<name>[^\s:]+): (?P<state>.+)"
)
# ``Clone Set: <clone> [<resource>]`` with optional tags such as
# ``(promotable)``, ``(promotable, unmanaged)`` or ``(1 of 2 disabled)``.
_CLONE_RE = re.compile(
    _PREFIX + r"Clone Set: (?P<name>[^\s\[\]:]+)(?: \[[^\[\]]*\])?"
    r"(?P<tags>(?: \([A-Za-z0-9, -]{0,64}\)){0,4}):"
)
_CLONE_HEADER_START = ("Clone Set:", "* Clone Set:")
_CLONE_TAG_RE = re.compile(r"\(([^()]*)\)")
# Clone instance list: ``Started: [ n1 n2 ]``, ``Stopped (disabled): [ ... ]``.
_CLONE_LIST_RE = re.compile(
    r"\* (?P<state>[A-Za-z]{1,32})(?P<tag> \([a-z ]{1,32}\))?: \[ (?P<names>[^\[\]]*)\]"
)
# Same shape without length bounds: a list line too long for the strict
# pattern is reported as unrecognized instead of being dropped.
_LIST_LIKE_RE = re.compile(r"\* [A-Za-z]+(?: \([^()]*\))?: \[ [^\[\]]*\]")
_BUNDLE_RE = re.compile(_PREFIX + r"Container bundle(?: set)?: (?P<name>[^\s\[\]:]+)(?: \[.*)?")
_INSTANCE_RE = re.compile(r"\* (?P<name>[^\s()]+) \((?P<agent>[^()\s]*)\): (?P<status>.+)")
_SECTION_RE = re.compile(r"[A-Z][A-Za-z ]*:")
_EXITED_RE = re.compile(r"Exited \((?P<code>-?[0-9]{1,5})\)")
# Container of one pacemaker bundle replica: ``galera-bundle-0`` or
# ``rabbitmq-bundle-podman-1``. Only applied to names already accepted by
# ``_CONTAINER_RE`` (at most 128 characters).
_BUNDLE_REPLICA_RE = re.compile(
    r"(?P<bundle>[a-z0-9][a-z0-9-]*-bundle)-(?:podman-)?(?P<index>[0-9]{1,3})"
)
# Container states a leftover bundle replica may be in (``Exited (0)`` is
# matched separately).
LEFTOVER_STATES = ("Created",)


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
    (maintenance, pending, ...). Remote and guest nodes are only listed
    when offline. A node name that is not valid is shown as ``node-?``
    (once per category) in ``offline``, ``standby`` and ``other``; in
    ``online`` it is dropped. ``stopped_resources`` lists unhealthy top-level
    (non-bundle) resources and clone instances as ``"<name> <status>"``, and
    clones with stopped instances as ``"<clone> stopped on N node(s)"``.
    The ``Stopped: [ ... ]`` list of a clone in
    ``CONTROLLER_EXCLUDED_CLONES`` is left out only when it names at least
    one node and every name is a full cluster node in the ``Online`` list
    (not a remote/guest node, not offline, standby or in another state).
    Only ``REQUIRED_BUNDLES`` can be in ``missing_bundles``.
    ``failed_fencing`` lists failed fencing actions and pending ones
    (prefixed ``pending: ``). In the action sections a line that does not
    start with ``* `` continues the previous item; before the first item it
    adds one ``unrecognized`` item.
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
    failed_fencing: Capped = Capped()
    truncated: bool = False


@dataclass(frozen=True)
class ContainerStatus:
    """Summary of ``podman ps --all`` on one node.

    ``other`` lists containers neither ``Up`` nor ``Exited (N)`` as
    ``"<name> <status>"`` (Created, Paused, Stopping, Restarting ...).
    ``starting`` lists containers that are ``Up`` but whose health check is
    still ``(starting)``; they are counted in ``running`` too.
    ``bundle_leftover`` lists (names only) bundle replica containers (see
    :func:`bundle_replica`) that are ``Created`` or ``Exited (0)``: pacemaker
    runs one replica of a bundle per node, other replica containers on that
    node are leftovers. Whether they are harmless is decided against the
    pacemaker view by :func:`leftovers_explained`.
    ``truncated`` is set by the caller when the output was cut before parsing.
    """

    total: int = 0
    running: int = 0
    unhealthy: Capped = Capped()
    exited_nonzero: Capped = Capped()
    other: Capped = Capped()
    starting: Capped = Capped()
    bundle_leftover: Capped = Capped()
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


def _add_unique(target: List[str], name: str, pattern: "re.Pattern[str]" = _NODE_NAME_RE) -> None:
    if pattern.fullmatch(name) is not None and name not in target:
        target.append(name)


def _add_node(target: List[str], name: str, pattern: "re.Pattern[str]" = _NODE_NAME_RE) -> None:
    """Like :func:`_add_unique`, but an invalid name becomes ``node-?``.

    Used for unhealthy node categories, so a name we cannot show still
    makes the cluster look unhealthy (the original text is never kept).
    """
    _add_unique(target, name if pattern.fullmatch(name) is not None else UNKNOWN_NODE, _ANY_NODE)


def _action_text(text: str) -> str:
    if len(text) > MAX_FAILED_ACTION_LEN:
        text = text[: MAX_FAILED_ACTION_LEN - 3] + "..."
    return text


def _clone_list_item(clone: str, state: str, tag: str, names: str) -> Optional[str]:
    """Stopped-resource item for a clone instance list, None if healthy.

    ``state`` and ``tag`` are bounded by ``_CLONE_LIST_RE``; the label is
    still shortened so an item can never grow with the input.
    """
    if state in HEALTHY_STATES and not tag:
        return None
    count = sum(1 for name in names.split() if _NODE_NAME_RE.fullmatch(name))
    label = _shorten(("stopped" if state == "Stopped" else state) + tag)
    return f"{clone} {label} on {count} node(s)"


def _clone_header_issue(clone: str, tags: str) -> Optional[str]:
    """Stopped-resource item when a clone header tag marks it unhealthy."""
    for tag in _CLONE_TAG_RE.findall(tags):
        words = tag.replace(",", " ").lower().split()
        if any(word in CLONE_UNHEALTHY_TAGS for word in words):
            return f"{clone} {_shorten(tag)}"
    return None


def _drop_controller_stops(
    stopped: List[str], deferred: Sequence[Tuple[int, Tuple[str, ...]]], members: Set[str]
) -> List[str]:
    """``stopped`` without the deferred items whose nodes are all ``members``.

    ``members`` holds valid names of full cluster nodes that are online
    only. An empty list or any other name keeps the item (fail closed).
    """
    drop = {index for index, names in deferred if names and all(n in members for n in names)}
    return [item for index, item in enumerate(stopped) if index not in drop]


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
    fencing: List[str] = []
    clone: Optional[str] = None
    # Names seen as remote/guest nodes or in a non-online node state.
    not_members: Set[str] = set()
    # (index in ``stopped``, node names) of excluded clones' Stopped lists,
    # decided after the whole output is read (line order does not matter).
    deferred: List[Tuple[int, Tuple[str, ...]]] = []
    section = ""
    # Items seen in the current Failed/Pending action section, so a line
    # that does not start with "* " is a continuation of the last item.
    section_items = 0

    for line in usable:
        if line.strip("* ") == MAINTENANCE_BANNER:
            maintenance = True
            continue
        if _SECTION_RE.fullmatch(line):
            section = line
            section_items = 0
            current = None
            clone = None
            continue
        if section in ACTION_SECTIONS:
            if line.startswith("* "):
                text = line[2:]
            elif section_items:
                # Continuation of the previous item (pacemaker 2.0 puts
                # ``last-rc-change=...`` on its own line): nothing to add.
                continue
            else:
                # Text before the first item: fail closed, one item.
                text = UNRECOGNIZED
            section_items += 1
            if section == FAILED_ACTIONS_SECTION:
                failed.append(_action_text(text))
            else:
                prefix = PENDING_PREFIX if section == PENDING_FENCING_SECTION else ""
                fencing.append(_action_text(prefix + text))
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
            kind = match.group("kind")
            if kind != "Online":
                not_members.update(match.group("names").split())
            if kind in ("RemoteOnline", "GuestOnline"):
                # Healthy remote/guest nodes are not cluster members.
                continue
            target = {"Online": "online", "Standby": "standby"}.get(kind, "offline")
            pattern = _NODE_NAME_RE if kind in ("Online", "OFFLINE", "Standby") else _GUEST_NAME_RE
            # Online is checked against the configured controller count, so
            # an invalid name there may be dropped; elsewhere it is kept.
            add = _add_unique if target == "online" else _add_node
            for name in match.group("names").split():
                add(nodes[target], name, pattern)
            continue
        match = _NODE_STATE_RE.fullmatch(line)
        if match:
            name = match.group("name")
            state = match.group("state").lower()
            # Remote/guest nodes are not cluster members: never "online",
            # and their names may be ``<resource>@<host>``.
            remote = match.group("kind") is not None or state.startswith(("remote", "guest"))
            if remote or state != "online":
                not_members.add(name)
            pattern = _GUEST_NAME_RE if remote else _NODE_NAME_RE
            if "standby" in state:
                _add_node(nodes["standby"], name, pattern)
            elif "offline" in state or "unclean" in state:
                _add_node(nodes["offline"], name, pattern)
            elif state in ("online", "remoteonline", "guestonline"):
                if not remote:
                    _add_unique(nodes["online"], name)
            elif pattern.fullmatch(name) is not None:
                other_nodes.append(f"{name} {_shorten(match.group('state'))}")
            elif UNKNOWN_NODE not in other_nodes:
                other_nodes.append(UNKNOWN_NODE)
            continue
        if line.startswith(_CLONE_HEADER_START):
            current = None
            match = _CLONE_RE.fullmatch(line)
            if match is None:
                # Unknown header shape: keep the clone context (so its
                # lists are still read) and never let it look healthy.
                clone = UNKNOWN_CLONE
                stopped.append(f"{UNKNOWN_CLONE} {UNRECOGNIZED}")
                continue
            name = match.group("name")
            clone = name if _RESOURCE_RE.fullmatch(name) else UNKNOWN_CLONE
            issue = _clone_header_issue(clone, match.group("tags"))
            if issue is not None:
                stopped.append(issue)
            continue
        if clone is not None or section in RESOURCE_SECTIONS:
            match = _CLONE_LIST_RE.fullmatch(line)
            if match:
                # A list outside any clone still fails closed as ``clone-?``.
                item = _clone_list_item(
                    clone or UNKNOWN_CLONE,
                    match.group("state"),
                    match.group("tag") or "",
                    match.group("names"),
                )
                if item is not None:
                    if (
                        clone in CONTROLLER_EXCLUDED_CLONES
                        and match.group("state") == "Stopped"
                        and match.group("tag") is None
                    ):
                        deferred.append((len(stopped), tuple(match.group("names").split())))
                    stopped.append(item)
                continue
            if _LIST_LIKE_RE.fullmatch(line):
                stopped.append(f"{clone or UNKNOWN_CLONE} {UNRECOGNIZED}")
                continue
        match = _BUNDLE_RE.fullmatch(line)
        if match:
            name = match.group("name")
            current = None
            clone = None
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
            in_resources = section in RESOURCE_SECTIONS or clone is not None
            if in_resources and not is_healthy(status):
                stopped.append(f"{instance} {_shorten(status)}")
        elif current is not None:
            # A replica line in a shape we do not understand still counts as
            # an (unhealthy) instance, so the bundle cannot look healthy.
            replica = _replica_name(line, current.name)
            if replica is not None:
                current.add(replica, UNRECOGNIZED)
                continue
        current = None

    stopped = _drop_controller_stops(stopped, deferred, set(nodes["online"]) - not_members)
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
        missing_bundles=tuple(name for name in REQUIRED_BUNDLES if name not in by_name),
        stopped_resources=_cap(stopped, MAX_STOPPED_RESOURCES),
        failed_actions=_cap(failed, MAX_FAILED_ACTIONS),
        failed_fencing=_cap(fencing, MAX_FAILED_FENCING),
    )


def bundle_replica(name: str) -> Optional[Tuple[str, int]]:
    """``(bundle, index)`` if ``name`` is a bundle replica container, else None.

    ``rabbitmq-bundle-podman-1`` -> ``("rabbitmq-bundle", 1)``,
    ``galera-bundle-0`` -> ``("galera-bundle", 0)``.
    """
    if not isinstance(name, str) or _CONTAINER_RE.fullmatch(name) is None:
        return None
    match = _BUNDLE_REPLICA_RE.fullmatch(name)
    if match is None:
        return None
    return match.group("bundle"), int(match.group("index"))


def _is_leftover_state(status: str) -> bool:
    """``Created`` or ``Exited (0) ...`` (exit code exactly ``0``)."""
    if status in LEFTOVER_STATES:
        return True
    match = _EXITED_RE.match(status)
    return match is not None and match.group("code") == "0"


def leftovers_explained(status: ContainerStatus, pcmk: Optional[PacemakerStatus]) -> bool:
    """True if every leftover bundle replica of ``status`` is harmless.

    Fail closed: with any leftover, pacemaker must have been parsed
    completely (not truncated) and no leftover may be hidden by the cap.
    Each leftover replica must then either belong to a bundle pacemaker
    reports fully healthy with that replica index in range
    (``index < total``), or to an optional bundle that is absent from the
    pacemaker output (not configured on this cluster) while no bundle was
    left out of the view. Pacemaker node names are not matched against the
    ssh node (they may differ), so where the replica runs is not checked.
    """
    leftover = status.bundle_leftover
    if not leftover.items and not leftover.omitted:
        return True
    if pcmk is None or not pcmk.parsed or pcmk.truncated or leftover.omitted:
        return False
    by_name = {b.name: b for b in pcmk.bundles}
    for name in leftover.items:
        replica = bundle_replica(name)
        if replica is None:
            return False
        bundle, index = replica
        summary = by_name.get(bundle)
        if summary is None:
            if bundle not in OPTIONAL_BUNDLES or pcmk.bundles_omitted:
                return False
            continue
        if not (0 < summary.total == summary.healthy and index < summary.total):
            return False
    return True


def parse_podman_ps(lines: Iterable[str]) -> ContainerStatus:
    """Summarize cleaned ``podman ps --all --format '{{.Names}}|{{.Status}}'`` lines."""
    total = running = malformed = 0
    unhealthy: List[str] = []
    exited: List[str] = []
    other: List[str] = []
    starting: List[str] = []
    leftover: List[str] = []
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
            elif "(starting)" in status:
                starting.append(name)
            continue
        if _is_leftover_state(status) and bundle_replica(name) is not None:
            leftover.append(name)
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
        starting=_cap(starting, MAX_CONTAINER_NAMES),
        bundle_leftover=_cap(leftover, MAX_CONTAINER_NAMES),
        malformed=malformed,
    )
