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
namespace-locked guard. :meth:`RhosoAdapter.fetch_logs` runs them: one
``oc get pods``, then one ``oc logs`` per target pod (at most
:data:`ostack_agent.rhoso_pods.MAX_LOG_PODS`). Every log line is size-capped
in bytes before decoding and passed through
:func:`ostack_agent.normalize.parse_line` (cleaned and redacted) before it
leaves this module; ``since``/``req_id`` are filtered on the client side.

For platform detection, :func:`probe_controlplane` runs the same fixed
``oc get openstackcontrolplane`` argv once (only when ``oc`` is on PATH) and
returns only whether a control plane CR exists and its validated version;
nothing from stdout/stderr is returned.

For node checks, :meth:`RhosoAdapter.node_check` reuses the RHOSP ssh
transport to the node wrapper unchanged (:func:`ostack_agent.platform.rhosp.ssh_argv`,
:func:`ostack_agent.platform.rhosp.check_command`,
:func:`ostack_agent.platform.rhosp.check_lines`), but only for config nodes
with the role :data:`EDPM_ROLE`: OpenShift and control plane nodes are never
reached over ssh, and ``oc`` is not used on this path.

For EDPM logs (:data:`EDPM_LOG_SERVICES`, i.e. ``nova-compute``),
:meth:`RhosoAdapter.fetch_logs` delegates unchanged to
:meth:`ostack_agent.platform.rhosp.RhospAdapter.fetch_logs` on a copy of the
config that holds only the nodes with the role :data:`EDPM_ROLE` (same
wrapper requests, ssh argv, caps, parsing, redaction and errors); ``oc`` is
not used on that path either.
"""

import dataclasses
import datetime
import re
import shutil
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple

from ostack_agent.config import Config, ConfigError, Node
from ostack_agent.normalize import (
    MAX_SINCE,
    LogRecord,
    clean_line,
    parse_line,
    validate_req_id,
)
from ostack_agent.output import truncate
from ostack_agent.platform import rhosp
from ostack_agent.platform.base import (
    CheckResult,
    LogResult,
    NodeError,
    PlatformError,
    Runner,
    RunResult,
    cap_lines,
    filter_groups,
)
from ostack_agent.readonly import check_oc_argv
from ostack_agent.rhoso_pods import (
    LOG_CONTAINERS,
    MAX_LOG_PODS,
    log_source,
    log_targets,
    parse_pods,
)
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
MAX_LOG_BYTES = 2 * 1024 * 1024  # stdout bytes kept per oc logs call (newest)
MAX_LOG_RECORDS = 5000  # records kept across every pod (newest)
NODE_NOT_SUPPORTED = "node selection is not supported for rhoso"

# Config role that marks an EDPM data plane node; `ostack node` on rhoso
# refuses every node without it (fail closed: never ssh to OpenShift nodes).
EDPM_ROLE = "edpm"
NOT_EDPM_NODE = f"node is not an EDPM node (role '{EDPM_ROLE}') for rhoso"
NO_EDPM_NODES = f"no EDPM nodes configured (role '{EDPM_ROLE}')"

# Services whose logs live on EDPM data plane nodes (read over ssh through
# the node wrapper, like RHOSP); each must be in rhosp.SERVICES and none in
# rhoso_pods.LOG_SOURCES (tests compare).
EDPM_LOG_SERVICES: Tuple[str, ...] = ("nova-compute",)

# Detection probe: evidence label and the accepted shape of a deployed
# version (e.g. "18.0.3" or "18.0.3-20250101.1"); anything else is dropped.
PROBE_EVIDENCE = "oc get openstackcontrolplane"
PROBE_VERSION_RE = re.compile(
    r"\d{1,3}(?:\.\d{1,4}){1,3}(?:-[0-9A-Za-z][0-9A-Za-z.]{0,31})?", re.ASCII
)

Clock = Callable[[], datetime.datetime]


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


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _run(runner: Runner, argv: List[str], failure: str) -> Tuple[Optional[bytes], Optional[str]]:
    """``(stdout, None)`` on exit 0, ``(None, short redacted error)`` otherwise.

    The argv is guarded first; :class:`ReadOnlyViolation` propagates (never
    run an unguarded argv). ``failure`` prefixes a non-zero exit message.
    """
    _guard(argv)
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
        message = f"{failure} (exit {result.returncode})" + (f": {hint}" if hint else "")
        return None, truncate(message, MAX_ERROR_LEN)
    return result.stdout or b"", None


def _read_kind(runner: Runner, kind: str) -> Tuple[Optional[CrReport], Optional[str]]:
    """``(report, None)`` on success, ``(None, short error)`` otherwise."""
    stdout, error = _run(runner, oc_get_argv(kind), "oc failed")
    if stdout is None:
        return None, error
    if len(stdout) > MAX_INPUT_CHARS:
        return None, "output too large"
    return parse_cr_status(stdout.decode("utf-8", errors="replace"), kind), None


@dataclass(frozen=True)
class RhosoProbe:
    """Result of a successful detection probe (an OpenStackControlPlane exists)."""

    version: Optional[str] = None


def _probe_version(report: CrReport) -> Optional[str]:
    version = report.items[0].deployed_version
    if isinstance(version, str) and PROBE_VERSION_RE.fullmatch(version):
        return version
    return None


def probe_controlplane(
    runner: Runner = run_oc,
    which: Callable[[str], Optional[str]] = shutil.which,
) -> Optional[RhosoProbe]:
    """One read-only ``oc get openstackcontrolplane``; ``None`` unless RHOSO.

    ``oc`` is only run when ``which("oc")`` finds it. A probe result needs
    exit 0, parsed output and at least one CR; every other outcome (missing
    ``oc``, timeout, start failure, non-zero exit, output over
    :data:`ostack_agent.rhoso_status.MAX_INPUT_CHARS` bytes, unrecognized
    JSON, no CR) gives ``None`` without raising. :class:`ReadOnlyViolation`
    still propagates (a programming error). Output is never returned.
    """
    if not which(OC_BINARY):
        return None
    stdout, _ = _run(runner, oc_get_argv(CONTROLPLANE_KIND), "oc failed")
    if stdout is None or len(stdout) > MAX_INPUT_CHARS:
        return None
    report = parse_cr_status(stdout.decode("utf-8", errors="replace"), CONTROLPLANE_KIND)
    if not report.parsed or not report.items:
        return None
    return RhosoProbe(version=_probe_version(report))


def _newest(groups: List[List[LogRecord]], limit: int) -> List[List[LogRecord]]:
    """The newest whole groups holding at most ``limit`` records in total."""
    kept: List[List[LogRecord]] = []
    total = 0
    for group in reversed(groups):
        if total + len(group) > limit:
            break
        kept.append(group)
        total += len(group)
    kept.reverse()
    return kept


class RhosoAdapter:
    """RHOSO 18 adapter; ``runner``, ``now`` and ``ssh_runner`` are injectable for tests.

    ``runner`` runs the guarded ``oc`` argv; ``ssh_runner`` runs the ssh argv
    of :meth:`node_check` (EDPM nodes from ``config`` only). Deliberately no
    method that runs an arbitrary ``oc`` or ssh command.
    """

    def __init__(
        self,
        runner: Runner = run_oc,
        now: Optional[Clock] = None,
        config: Optional[Config] = None,
        ssh_runner: Runner = rhosp.run_ssh,
    ) -> None:
        self._runner = runner
        self._now: Clock = now or _utc_now
        self._config = config
        self._ssh_runner = ssh_runner

    def node_check(self, node: str, check: str) -> CheckResult:
        """One whitelisted check on an EDPM node through the node wrapper.

        Same request, ssh argv, output caps, cleaning, redaction and errors
        as :meth:`ostack_agent.platform.rhosp.RhospAdapter.node_check`. A
        node without the role :data:`EDPM_ROLE` raises :class:`PlatformError`
        before ssh runs; neither the node name nor the check is echoed.
        """
        # Validate everything and build the argv before running anything.
        remote = rhosp.check_command(check)
        if not isinstance(node, str):
            raise ValueError("invalid node name")
        if self._config is None or not self._config.nodes:
            raise PlatformError("no nodes configured")
        try:
            target = self._config.get_node(node)
        except ConfigError as exc:
            raise PlatformError(str(exc)) from None
        if EDPM_ROLE not in target.roles:
            raise PlatformError(NOT_EDPM_NODE)
        argv = rhosp.ssh_argv(target, self._config.ssh_user, remote)

        lines, error = rhosp.check_lines(self._ssh_runner, argv)
        if lines is None:
            raise PlatformError(error or "ssh failed")
        return CheckResult(node=target.name, check=check, lines=tuple(lines))

    @staticmethod
    def _edpm_nodes(config: Config, node: Optional[str]) -> Tuple[Node, ...]:
        """Config nodes with role :data:`EDPM_ROLE` (config order), or just ``node``.

        Raises :class:`PlatformError` (name not echoed) for an unknown or
        non-EDPM ``node`` and when no EDPM node is configured.
        """
        if node is None:
            nodes = tuple(n for n in config.nodes if EDPM_ROLE in n.roles)
            if not nodes:
                raise PlatformError(NO_EDPM_NODES)
            return nodes
        if not config.nodes:
            raise PlatformError(NO_EDPM_NODES)
        try:
            target = config.get_node(node)
        except ConfigError as exc:
            raise PlatformError(str(exc)) from None
        if EDPM_ROLE not in target.roles:
            raise PlatformError(NOT_EDPM_NODE)
        return (target,)

    def _fetch_edpm_logs(
        self,
        service: str,
        since: datetime.timedelta,
        req_id: Optional[str],
        node: Optional[str],
    ) -> LogResult:
        """EDPM service logs through :class:`ostack_agent.platform.rhosp.RhospAdapter`.

        Input is validated before any node is resolved; the RHOSP adapter
        only ever sees EDPM nodes and the ssh runner (never ``oc``).
        """
        if req_id is not None:
            req_id = validate_req_id(req_id)
        _since_seconds(since)
        if node is not None and not isinstance(node, str):
            raise ValueError("invalid node name")
        if self._config is None:
            raise PlatformError(NO_EDPM_NODES)
        nodes = self._edpm_nodes(self._config, node)
        edpm_config = dataclasses.replace(self._config, nodes=nodes)
        adapter = rhosp.RhospAdapter(edpm_config, runner=self._ssh_runner, now=self._now)
        return adapter.fetch_logs(service, since=since, req_id=req_id, node=None)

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

    def _cutoff(self, since: datetime.timedelta) -> datetime.datetime:
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=datetime.timezone.utc)
        return now - since

    def _pods(self, service: str) -> Tuple[Tuple[Tuple[str, str], ...], List[str], int]:
        """``(targets, skipped pod names, pods not read over the limit)``."""
        stdout, error = _run(self._runner, oc_pods_argv(service), "oc get pods failed")
        if stdout is None:
            raise PlatformError(error or "oc get pods failed")
        if len(stdout) > MAX_INPUT_CHARS:
            raise PlatformError("pod list too large")
        report = parse_pods(stdout.decode("utf-8", errors="replace"), service)
        if not report.parsed:
            raise PlatformError("pod list not recognized")
        chosen = log_targets(report.pods, service)
        read = {pod for pod, _ in chosen.targets}
        # Pods without a candidate container (or with an invalid name); pods
        # over the limit are reported by count instead.
        skipped = sorted(
            {pod.name for pod in report.pods if not log_targets((pod,), service).targets} - read
        )
        return chosen.targets, skipped, chosen.omitted + report.items_omitted

    def _read_pod(
        self,
        pod: str,
        container: str,
        service: str,
        since: datetime.timedelta,
        cutoff: datetime.datetime,
        req_id: Optional[str],
    ) -> Tuple[List[List[LogRecord]], Optional[str]]:
        argv = oc_logs_argv(pod, container, since)
        stdout, error = _run(self._runner, argv, "oc logs failed")
        if stdout is None:
            return [], error
        lines = cap_lines(stdout, keep_newest=True, max_bytes=MAX_LOG_BYTES, max_lines=MAX_LOG_TAIL)
        records = [parse_line(line, pod, service) for line in lines]
        return filter_groups(records, cutoff, req_id), None

    def fetch_logs(
        self,
        service: str,
        *,
        since: datetime.timedelta,
        req_id: Optional[str] = None,
        node: Optional[str] = None,
    ) -> LogResult:
        """Normalized log records of ``service`` newer than ``now - since``.

        For :data:`EDPM_LOG_SERVICES`: logs of the config nodes with the role
        :data:`EDPM_ROLE` (or only ``node``, which must have that role) over
        ssh, exactly as :meth:`ostack_agent.platform.rhosp.RhospAdapter.fetch_logs`.

        Otherwise the service's pods: ``node`` must be ``None`` (no node
        selection for pods). Raises
        :class:`PlatformError` when the pod list cannot be read or when
        every pod failed (``errors`` per pod); one failing pod does not hide
        the others. ``NodeError.node`` is the pod name (``pods`` for the
        pods over :data:`ostack_agent.rhoso_pods.MAX_LOG_PODS`).
        """
        if isinstance(service, str) and service in EDPM_LOG_SERVICES:
            return self._fetch_edpm_logs(service, since, req_id, node)
        # Validate everything before running anything.
        log_source(service)
        if req_id is not None:
            req_id = validate_req_id(req_id)
        _since_seconds(since)
        if node is not None:
            raise ValueError(NODE_NOT_SUPPORTED)
        cutoff = self._cutoff(since)

        targets, skipped, omitted = self._pods(service)
        groups: List[List[LogRecord]] = []
        errors: List[NodeError] = []
        for pod, container in targets:
            pod_groups, error = self._read_pod(pod, container, service, since, cutoff, req_id)
            if error is not None:
                errors.append(NodeError(pod, error))
            groups.extend(pod_groups)

        if targets and len(errors) == len(targets):
            detail = "; ".join(f"{e.node}: {e.message}" for e in errors)
            raise PlatformError(
                truncate(f"all pods failed: {detail}", MAX_ERROR_LEN), tuple(errors)
            )
        if omitted:
            errors.append(NodeError("pods", f"{omitted} more pods not read (limit {MAX_LOG_PODS})"))

        # Stable: equal timestamps keep pod name order, then log order.
        groups.sort(key=lambda group: group[0].timestamp)  # type: ignore[arg-type, return-value]
        records = tuple(record for group in _newest(groups, MAX_LOG_RECORDS) for record in group)
        return LogResult(records=records, skipped=tuple(skipped), errors=tuple(errors))
