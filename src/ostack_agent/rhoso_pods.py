"""RHOSO 18 control plane pods as log sources (pure functions, no I/O).

:data:`LOG_SOURCES` maps a service name (the same names as
``platform.rhosp.SERVICES``) to the label selector of its pods and the
candidate container names whose stdout carries the service log, in order
of preference. Only control plane services that run as pods in the
``openstack`` namespace are listed; ``nova-compute`` and other EDPM data
plane services are read over ssh (separate task).

The selectors and container names follow the upstream openstack-operator
service operators and are **not verified in a lab**; the test fixtures under
``tests/fixtures/rhoso/`` are fictional, not verified in a lab either.

:func:`parse_pods` reads ``oc get pods -o json`` output. A pod spec carries
literal ``env`` values, args, volumes and annotations, so only an allowlist
of fields is ever read: ``metadata.name``, ``status.phase``,
``spec.containers[].name`` and ``status.containerStatuses[].{name, ready,
restartCount}``. Names that are not valid Kubernetes object names become a
placeholder that never reaches an ``oc`` argv. The parser never raises on
untrusted input: broken JSON, input that is too large or too deeply nested,
over-long integers or an unknown shape give ``parsed=False``.
"""

import json
import types
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from ostack_agent.output import EMPTY
from ostack_agent.rhoso_status import MAX_INPUT_CHARS, MAX_ITEMS, valid_name


class LogSource(NamedTuple):
    """Label selector of a service's pods and its candidate log containers."""

    selector: str
    containers: Tuple[str, ...]


# Not verified in a lab (see docs/DECISIONS.md). Candidate order matters:
# the first candidate present in a pod is the one whose log is read. The
# ``*-log`` sidecars tail the service log file, so they come first.
LOG_SOURCES: Mapping[str, LogSource] = types.MappingProxyType(
    {
        "nova-api": LogSource("service=nova-api", ("nova-api-log", "nova-api-api")),
        "nova-scheduler": LogSource("service=nova-scheduler", ("nova-scheduler-scheduler",)),
        "nova-conductor": LogSource(
            "service=nova-conductor",
            (
                "nova-cell0-conductor-conductor",
                "nova-cell1-conductor-conductor",
                "nova-conductor",
            ),
        ),
        "placement-api": LogSource("service=placement", ("placement-log", "placement-api")),
        "neutron-server": LogSource("service=neutron", ("neutron-api",)),
        "cinder-api": LogSource("component=cinder-api", ("cinder-api-log", "cinder-api")),
        "cinder-scheduler": LogSource("component=cinder-scheduler", ("cinder-scheduler",)),
        "glance-api": LogSource("service=glance", ("glance-log", "glance-api")),
        "keystone": LogSource("service=keystone", ("keystone-api",)),
    }
)

# Every container name any service may read; ``oc logs --container`` only
# ever takes one of these.
LOG_CONTAINERS = frozenset(c for source in LOG_SOURCES.values() for c in source.containers)

MAX_CONTAINERS = 16
MAX_LOG_PODS = 16  # pods whose log one fetch reads
MAX_INT_DIGITS = 18
MAX_LABEL_LEN = 63
POD_PLACEHOLDER = "pod-?"
CONTAINER_PLACEHOLDER = "container-?"
PHASES = frozenset({"Pending", "Running", "Succeeded", "Failed", "Unknown"})
_LIST_KINDS = frozenset({"PodList", "List"})


@dataclass(frozen=True)
class ContainerStatus:
    """``status.containerStatuses[]`` entry (allowlisted fields only)."""

    name: str
    ready: Optional[bool] = None
    restart_count: Optional[int] = None


@dataclass(frozen=True)
class Pod:
    """One pod: name, phase, spec container names and container statuses."""

    name: str
    phase: str
    containers: Tuple[str, ...] = ()
    statuses: Tuple[ContainerStatus, ...] = ()


@dataclass(frozen=True)
class PodReport:
    """Result of :func:`parse_pods`."""

    service: str
    parsed: bool
    pods: Tuple[Pod, ...] = ()
    items_omitted: int = 0


@dataclass(frozen=True)
class LogTargets:
    """Result of :func:`log_targets`: ``(pod, container)`` pairs to read.

    ``skipped`` counts pods that are not read (no candidate container,
    invalid name or a duplicate name); ``omitted`` counts usable pods beyond
    :data:`MAX_LOG_PODS`.
    """

    targets: Tuple[Tuple[str, str], ...] = ()
    skipped: int = 0
    omitted: int = 0


def log_source(service: str) -> LogSource:
    """The :class:`LogSource` of ``service`` (``ValueError`` without echo)."""
    if not isinstance(service, str) or service not in LOG_SOURCES:
        raise ValueError("unknown rhoso service; expected one of: " + ", ".join(LOG_SOURCES))
    return LOG_SOURCES[service]


def valid_container_name(name: Any) -> bool:
    """DNS-1123 label: ``[a-z0-9-]``, alphanumeric at both ends, at most 63 chars."""
    return (
        isinstance(name, str)
        and len(name) <= MAX_LABEL_LEN
        and "." not in name
        and valid_name(name)
    )


def _parse_int(text: str) -> int:
    """``json`` integer hook: refuse over-long digit strings before ``int()``."""
    if len(text) > MAX_INT_DIGITS + 1:
        raise ValueError("integer too long")
    return int(text)


def _count(value: Any) -> Optional[int]:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _pod_name(metadata: Any) -> str:
    name = metadata.get("name") if isinstance(metadata, dict) else None
    return name if isinstance(name, str) and valid_name(name) else POD_PLACEHOLDER


def _container_name(entry: Dict[str, Any]) -> str:
    name = entry.get("name")
    return name if valid_container_name(name) else CONTAINER_PLACEHOLDER


def _dicts(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)][:MAX_CONTAINERS]


def _pod(obj: Dict[str, Any]) -> Pod:
    spec = obj.get("spec")
    status = obj.get("status")
    spec = spec if isinstance(spec, dict) else {}
    status = status if isinstance(status, dict) else {}
    phase = status.get("phase")
    statuses = tuple(
        ContainerStatus(
            name=_container_name(entry),
            ready=entry["ready"] if isinstance(entry.get("ready"), bool) else None,
            restart_count=_count(entry.get("restartCount")),
        )
        for entry in _dicts(status.get("containerStatuses"))
    )
    return Pod(
        name=_pod_name(obj.get("metadata")),
        phase=phase if isinstance(phase, str) and phase in PHASES else EMPTY,
        containers=tuple(_container_name(entry) for entry in _dicts(spec.get("containers"))),
        statuses=statuses,
    )


def _items(doc: Any) -> Optional[List[Dict[str, Any]]]:
    """The pod objects of a ``PodList``/``List``, or ``None`` for another shape."""
    if not isinstance(doc, dict) or doc.get("kind") not in _LIST_KINDS:
        return None
    items = doc.get("items")
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict) or item.get("kind", "Pod") != "Pod":
            return None
    return items


def parse_pods(text: str, service: str) -> PodReport:
    """Parse ``oc get pods -o json`` output into a :class:`PodReport`.

    ``service`` must be a key of :data:`LOG_SOURCES` (``ValueError``
    otherwise; the message never repeats the given value). Never raises on
    ``text``. At most :data:`MAX_ITEMS` pods are kept (``items_omitted``).
    """
    log_source(service)
    if not isinstance(text, str) or len(text) > MAX_INPUT_CHARS:
        return PodReport(service=service, parsed=False)
    try:
        doc = json.loads(text, parse_int=_parse_int)
    except (ValueError, RecursionError):
        return PodReport(service=service, parsed=False)
    items = _items(doc)
    if items is None:
        return PodReport(service=service, parsed=False)
    return PodReport(
        service=service,
        parsed=True,
        pods=tuple(_pod(item) for item in items[:MAX_ITEMS]),
        items_omitted=max(len(items) - MAX_ITEMS, 0),
    )


def log_targets(pods: Sequence[Pod], service: str) -> LogTargets:
    """``(pod, container)`` pairs to read for ``service``, sorted by pod name.

    A pod is used only when its name is valid and its spec lists one of the
    service's candidate containers (the first candidate in
    :data:`LOG_SOURCES` order wins). Every other pod is counted in
    ``skipped``, and so is every repeated pod name (each pod is read once;
    the first pair in sort order wins, whatever the input order). At most
    :data:`MAX_LOG_PODS` pods are returned; the rest are counted in
    ``omitted``.
    """
    candidates = log_source(service).containers
    found = []
    skipped = 0
    for pod in pods:
        names = pod.containers if isinstance(pod, Pod) else ()
        container = next((c for c in candidates if c in names), None)
        if not isinstance(pod, Pod) or not valid_name(pod.name) or container is None:
            skipped += 1
            continue
        found.append((pod.name, container))
    targets: List[Tuple[str, str]] = []
    for pair in sorted(found):
        if targets and targets[-1][0] == pair[0]:
            skipped += 1
            continue
        targets.append(pair)
    return LogTargets(
        targets=tuple(targets[:MAX_LOG_PODS]),
        skipped=skipped,
        omitted=max(len(targets) - MAX_LOG_PODS, 0),
    )
