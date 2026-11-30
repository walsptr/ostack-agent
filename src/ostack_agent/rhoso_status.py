"""RHOSO 18 custom resource status parser (pure functions, no I/O).

Parses the stdout of ``oc get <kind> -o json`` for two kinds:

* ``openstackcontrolplane`` (``core.openstack.org``)
* ``openstackdataplanenodeset`` (``dataplane.openstack.org``)

The input is either one object or a ``{"kind": "...List", "items": [...]}``.
Only a small set of fields is ever read (``metadata.name``,
``metadata.generation``, ``status.conditions[*].{type,status,reason,message,
severity}``, ``status.observedGeneration``, ``status.deployedVersion`` and,
for node sets, ``status.deployed``); ``spec``, annotations, ``managedFields``
and everything else never reach the result. Every string in the result is
cleaned and redacted (:func:`ostack_agent.normalize.clean_line`) and capped.

The parser never raises on untrusted input: broken JSON, input that is too
large or too deeply nested, or an unknown shape gives ``parsed=False``.
:func:`verdict` is fail closed: ``OK`` only when every CR is visibly Ready.

The test fixtures under ``tests/fixtures/rhoso/`` are fictional, not
verified in a lab: field names follow the upstream openstack-operator and
dataplane-operator CRDs.
"""

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ostack_agent.normalize import clean_line
from ostack_agent.output import EMPTY

CONTROLPLANE_KIND = "openstackcontrolplane"
NODESET_KIND = "openstackdataplanenodeset"
KINDS: Dict[str, str] = {
    CONTROLPLANE_KIND: "OpenStackControlPlane",
    NODESET_KIND: "OpenStackDataPlaneNodeSet",
}

MAX_INPUT_CHARS = 4 * 1024 * 1024
MAX_ITEMS = 32
MAX_CONDITIONS = 20
MAX_NAME_LEN = 253
MAX_VERSION_LEN = 64
MAX_TYPE_LEN = 64
MAX_STATUS_LEN = 16
MAX_REASON_LEN = 64
MAX_MESSAGE_LEN = 300
MAX_SEVERITY_LEN = 16

NAME_PLACEHOLDER = "cr-?"
READY = "Ready"
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-.")
_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyz0123456789")


@dataclass(frozen=True)
class Condition:
    """One status condition whose ``status`` is not ``"True"``."""

    type: str
    status: str
    reason: str = EMPTY
    message: str = EMPTY
    severity: str = EMPTY

    def line(self) -> str:
        """``type | status | reason | message`` (severity in brackets when set)."""
        status = self.status if self.severity == EMPTY else f"{self.status} [{self.severity}]"
        return f"{self.type} | {status} | {self.reason} | {self.message}"


@dataclass(frozen=True)
class CrStatus:
    """Status summary of one custom resource."""

    name: str
    ready: Optional[bool]
    stale: bool
    deployed_version: Optional[str] = None
    deployed: Optional[bool] = None
    conditions_not_true: Tuple[Condition, ...] = ()
    conditions_omitted: int = 0


@dataclass(frozen=True)
class CrReport:
    """Result of :func:`parse_cr_status`."""

    kind: str
    parsed: bool
    items: Tuple[CrStatus, ...] = ()
    items_omitted: int = 0


def _valid_name(name: str) -> bool:
    """DNS-1123 subdomain: lower-case labels of ``[a-z0-9-]``, at most 253 chars."""
    if not name or len(name) > MAX_NAME_LEN or not set(name) <= _NAME_CHARS:
        return False
    for label in name.split("."):
        if not label or len(label) > 63 or label[0] not in _ALNUM or label[-1] not in _ALNUM:
            return False
    return True


def _name(metadata: Any) -> str:
    name = metadata.get("name") if isinstance(metadata, dict) else None
    if isinstance(name, str) and _valid_name(name):
        return name
    return NAME_PLACEHOLDER


def _int(value: Any) -> Optional[int]:
    """A non-negative int (``bool`` is not an int here)."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return EMPTY
    return clean_line(value, limit) or EMPTY


def _ready(conditions: List[Dict[str, Any]]) -> Optional[bool]:
    """``Ready`` condition: any ``False`` wins, then anything not ``True``."""
    values = [c.get("status") for c in conditions if c.get("type") == READY]
    if not values:
        return None
    if "False" in values:
        return False
    if all(value == "True" for value in values):
        return True
    return None


def _conditions(raw: Any) -> Tuple[Optional[bool], Tuple[Condition, ...], int]:
    """``(ready, conditions not True (Ready first), omitted count)``."""
    if not isinstance(raw, list):
        return None, (), 0
    conditions = [c for c in raw if isinstance(c, dict)]
    ready = _ready(conditions)
    ordered = [c for c in conditions if c.get("type") == READY]
    ordered += [c for c in conditions if c.get("type") != READY]
    not_true = [c for c in ordered if c.get("status") != "True"]
    shown = tuple(
        Condition(
            type=_text(c.get("type"), MAX_TYPE_LEN),
            status=_text(c.get("status"), MAX_STATUS_LEN),
            reason=_text(c.get("reason"), MAX_REASON_LEN),
            message=_text(c.get("message"), MAX_MESSAGE_LEN),
            severity=_text(c.get("severity"), MAX_SEVERITY_LEN),
        )
        for c in not_true[:MAX_CONDITIONS]
    )
    return ready, shown, max(len(not_true) - MAX_CONDITIONS, 0)


def _cr(obj: Dict[str, Any], kind: str) -> CrStatus:
    metadata = obj.get("metadata")
    status = obj.get("status")
    if not isinstance(status, dict):
        status = {}
    generation = _int(metadata.get("generation")) if isinstance(metadata, dict) else None
    observed = _int(status.get("observedGeneration"))
    stale = generation is None or observed is None or observed < generation
    ready, conditions, omitted = _conditions(status.get("conditions"))
    version = status.get("deployedVersion")
    deployed_version = _text(version, MAX_VERSION_LEN) if isinstance(version, str) else None
    deployed = None
    if kind == NODESET_KIND and isinstance(status.get("deployed"), bool):
        deployed = status["deployed"]
    return CrStatus(
        name=_name(metadata),
        ready=ready,
        stale=stale,
        deployed_version=deployed_version,
        deployed=deployed,
        conditions_not_true=conditions,
        conditions_omitted=omitted,
    )


def _kind_matches(obj: Dict[str, Any], kind: str) -> bool:
    """An item without ``kind`` is accepted; any other kind is not."""
    value = obj.get("kind")
    return value is None or (isinstance(value, str) and value.lower() == kind)


def _items(doc: Any, kind: str) -> Optional[List[Dict[str, Any]]]:
    """The CR objects in ``doc``, or ``None`` for an unknown shape."""
    if not isinstance(doc, dict):
        return None
    doc_kind = doc.get("kind")
    if isinstance(doc_kind, str) and doc_kind.endswith("List"):
        items = doc.get("items")
    elif _kind_matches(doc, kind) and "metadata" in doc:
        items = [doc]
    else:
        return None
    if not isinstance(items, list):
        return None
    if not all(isinstance(item, dict) and _kind_matches(item, kind) for item in items):
        return None
    return items


def parse_cr_status(text: str, kind: str) -> CrReport:
    """Parse ``oc get <kind> -o json`` output into a :class:`CrReport`.

    ``kind`` must be one of :data:`KINDS` (``ValueError`` otherwise; the
    message never repeats the given value). Never raises on ``text``.
    """
    if not isinstance(kind, str) or kind not in KINDS:
        raise ValueError("unsupported custom resource kind")
    if not isinstance(text, str) or len(text) > MAX_INPUT_CHARS:
        return CrReport(kind=kind, parsed=False)
    try:
        doc = json.loads(text)
    except (ValueError, RecursionError):
        return CrReport(kind=kind, parsed=False)
    items = _items(doc, KINDS[kind].lower())
    if items is None:
        return CrReport(kind=kind, parsed=False)
    return CrReport(
        kind=kind,
        parsed=True,
        items=tuple(_cr(item, kind) for item in items[:MAX_ITEMS]),
        items_omitted=max(len(items) - MAX_ITEMS, 0),
    )


def verdict(report: CrReport) -> str:
    """``OK``, ``DEGRADED`` or ``UNKNOWN`` (fail closed).

    ``DEGRADED`` when any CR has ``Ready=False`` (or a node set reports
    ``deployed: false``); ``OK`` only when the report parsed, has at least
    one CR, none omitted, and every CR is Ready, not stale and (node sets)
    not undeployed; anything else is ``UNKNOWN``.
    """
    if not report.parsed or not report.items:
        return "UNKNOWN"
    if any(cr.ready is False or cr.deployed is False for cr in report.items):
        return "DEGRADED"
    if report.items_omitted or any(cr.ready is not True or cr.stale for cr in report.items):
        return "UNKNOWN"
    return "OK"
