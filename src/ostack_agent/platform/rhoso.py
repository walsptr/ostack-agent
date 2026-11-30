"""RHOSO 18 adapter, part 1: custom resource status through a guarded ``oc``.

The agent never execs into pods (no ``oc exec``/``oc rsh``) and never reads
secrets. This module only ever builds the fixed argv
``oc get <kind> --namespace=openstack -o json`` for the two status kinds in
:data:`CR_KINDS`; every argv is checked by
:func:`ostack_agent.readonly.check_oc_argv` with the namespace locked to
:data:`NAMESPACE` before any runner sees it, and the default runner
:func:`run_oc` checks it again. Credentials come from the kubeconfig of the
runtime user (``~/.kube/config`` of ``ostack-agent``) and never appear in
argv (``--kubeconfig``/``--token``/``--context`` are denied by the guard).

``oc`` output is untrusted: stdout is size-capped and handed to the parser
in :mod:`ostack_agent.rhoso_status` (which cleans and redacts every field);
stderr is capped, cleaned and redacted before it reaches an error message.
Raw stdout/stderr are never returned.

For logs, :func:`oc_pods_argv` and :func:`oc_logs_argv` build the only two
other argv shapes (``oc get pods`` by a fixed label selector and ``oc logs``
of one pod and one candidate container from
:data:`ostack_agent.rhoso_pods.LOG_SOURCES`); both are checked by the same
namespace-locked guard. Nothing here runs them yet.
"""

import datetime
from dataclasses import dataclass
from typing import List, Optional, Tuple

from ostack_agent.normalize import MAX_SINCE, clean_line
from ostack_agent.output import truncate
from ostack_agent.platform.base import NodeError, PlatformError, Runner, RunResult
from ostack_agent.readonly import check_oc_argv
from ostack_agent.rhoso_pods import LOG_CONTAINERS, log_source
from ostack_agent.rhoso_status import (
    CONTROLPLANE_KIND,
    MAX_INPUT_CHARS,
    NODESET_KIND,
    CrReport,
    parse_cr_status,
    valid_name,
)

# Same namespace as the Role/RoleBinding in rhoso-rbac.example.yaml
# (a test reads the manifest and compares).
NAMESPACE = "openstack"

CR_KINDS: Tuple[str, ...] = (CONTROLPLANE_KIND, NODESET_KIND)

OC_BINARY = "oc"
OC_TIMEOUT = 60  # seconds per oc invocation
MAX_STDERR_BYTES = 4096
MAX_ERROR_LEN = 200
MAX_LOG_TAIL = 2000  # lines per oc logs call


@dataclass(frozen=True)
class RhosoStatusResult:
    """Status of the control plane and data plane node set CRs.

    A report is ``None`` when its ``oc get`` failed; ``errors`` then holds
    one :class:`NodeError` per failed kind (``node`` is the kind).
    """

    controlplane: Optional[CrReport] = None
    nodesets: Optional[CrReport] = None
    errors: Tuple[NodeError, ...] = ()


def oc_get_argv(kind: str) -> List[str]:
    """Fixed argv ``oc get <kind> --namespace=openstack -o json`` (kind not echoed)."""
    if not isinstance(kind, str) or kind not in CR_KINDS:
        raise ValueError(
            "unsupported custom resource kind; expected one of: " + ", ".join(CR_KINDS)
        )
    return [OC_BINARY, "get", kind, f"--namespace={NAMESPACE}", "-o", "json"]


def oc_pods_argv(service: str) -> List[str]:
    """Fixed argv ``oc get pods --namespace=openstack --selector=<sel> -o json``.

    ``service`` must be a key of :data:`ostack_agent.rhoso_pods.LOG_SOURCES` (``ValueError``
    otherwise, the value is not echoed). The argv passes the guard.
    """
    selector = log_source(service).selector
    argv = [
        OC_BINARY,
        "get",
        "pods",
        f"--namespace={NAMESPACE}",
        f"--selector={selector}",
        "-o",
        "json",
    ]
    _guard(argv)
    return argv


def _since_seconds(since: datetime.timedelta) -> int:
    """Whole seconds of ``since`` (rounded up), in ``1..MAX_SINCE``."""
    if not isinstance(since, datetime.timedelta) or since <= datetime.timedelta(0):
        raise ValueError("invalid since; expected a positive duration")
    if since > MAX_SINCE:
        raise ValueError("invalid since; maximum is 30d")
    return since.days * 86400 + since.seconds + (1 if since.microseconds else 0)


def oc_logs_argv(pod: str, container: str, since: datetime.timedelta) -> List[str]:
    """Argv ``oc logs <pod> --namespace=openstack --container=<c> --since=<N>s --tail=<MAX>``.

    ``pod`` must be a valid object name (DNS-1123 subdomain, at most 253
    characters), ``container`` one of the candidate containers in
    :data:`ostack_agent.rhoso_pods.LOG_SOURCES` and ``since`` a positive :class:`datetime.timedelta`
    of at most ``normalize.MAX_SINCE`` (rounded up to whole seconds).
    Invalid input raises ``ValueError`` without echoing it; the argv passes
    the guard.
    """
    if not isinstance(pod, str) or not valid_name(pod):
        raise ValueError("invalid pod name")
    if not isinstance(container, str) or container not in LOG_CONTAINERS:
        raise ValueError("container is not a known log container")
    seconds = _since_seconds(since)
    argv = [
        OC_BINARY,
        "logs",
        pod,
        f"--namespace={NAMESPACE}",
        f"--container={container}",
        f"--since={seconds}s",
        f"--tail={MAX_LOG_TAIL}",
    ]
    _guard(argv)
    return argv


def _guard(argv: List[str]) -> None:
    """Refuse anything but a read-only ``oc`` argv locked to :data:`NAMESPACE`."""
    if not isinstance(argv, list) or not argv or argv[0] != OC_BINARY:
        raise ValueError("invalid oc argv")
    check_oc_argv(argv[1:], namespace=NAMESPACE)


def run_oc(argv: List[str]) -> RunResult:
    """Default runner: argv list, no shell, no stdin, fixed timeout.

    The argv is checked by the read-only guard again here. A timeout is
    raised as :class:`TimeoutError` and a missing ``oc`` binary as
    :class:`FileNotFoundError` (both turned into short errors by the adapter).
    """
    _guard(argv)
    # Imported here so subprocess is used nowhere else in this module.
    import subprocess  # nosec B404  # fixed, guarded oc argv list without a shell

    try:
        proc = subprocess.run(  # noqa: S603  # nosec B603
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=OC_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("oc timed out") from None
    return RunResult(proc.returncode, proc.stdout or b"", proc.stderr or b"")


def _stderr_hint(stderr: bytes) -> str:
    text = stderr[:MAX_STDERR_BYTES].decode("utf-8", errors="replace")
    return clean_line(text, MAX_ERROR_LEN)


def _read_kind(runner: Runner, kind: str) -> Tuple[Optional[CrReport], Optional[str]]:
    """``(report, None)`` on success, ``(None, short error)`` otherwise."""
    argv = oc_get_argv(kind)
    _guard(argv)  # ReadOnlyViolation propagates: never run an unguarded argv
    try:
        result = runner(argv)
    except TimeoutError:
        return None, f"oc timed out after {OC_TIMEOUT}s"
    except FileNotFoundError:
        return None, "oc client not found"
    except OSError:
        return None, "oc could not be started"
    if result.returncode != 0:
        hint = _stderr_hint(result.stderr or b"")
        message = f"oc failed (exit {result.returncode})" + (f": {hint}" if hint else "")
        return None, truncate(message, MAX_ERROR_LEN)
    stdout = result.stdout or b""
    if len(stdout) > MAX_INPUT_CHARS:
        return None, "output too large"
    return parse_cr_status(stdout.decode("utf-8", errors="replace"), kind), None


class RhosoAdapter:
    """RHOSO 18 adapter (CR status only); ``runner`` is injectable for tests.

    Deliberately no method that runs an arbitrary ``oc`` command.
    """

    def __init__(self, runner: Runner = run_oc) -> None:
        self._runner = runner

    def cr_status(self) -> RhosoStatusResult:
        """Read both status kinds; one failing kind does not hide the other.

        Raises :class:`PlatformError` (with per-kind ``errors``) only when
        every kind failed.
        """
        reports = {}
        errors = []
        for kind in CR_KINDS:
            report, error = _read_kind(self._runner, kind)
            reports[kind] = report
            if error is not None:
                errors.append(NodeError(kind, error))
        if len(errors) == len(CR_KINDS):
            raise PlatformError("every oc read failed", tuple(errors))
        return RhosoStatusResult(
            controlplane=reports[CONTROLPLANE_KIND],
            nodesets=reports[NODESET_KIND],
            errors=tuple(errors),
        )
