"""RHOSP 17.1 (TripleO) adapter: logs and node checks over ssh via the wrapper.

Every node runs ``node-wrapper/ostack-node-wrapper.sh`` as the ssh
``ForceCommand``. This module only ever sends protocol v1 requests
``tail <service> <N>``, ``grep-req <service> <req-id>`` and
``check <uptime|df|free>`` and protocol v2 requests ``cp <pacemaker|containers>``;
the ssh argv is built from constants plus
validated config values, and is always passed to the runner as a list
(never through a shell).

Wrapper output is untrusted: it is capped, decoded and passed through the
cleaning + redaction path of :mod:`ostack_agent.normalize` (``parse_line``
for logs, ``clean_line`` for check output) before anything leaves this
module or reaches the control plane parsers in :mod:`ostack_agent.cphealth`.
Raw stdout/stderr are never returned.
"""

import dataclasses
import datetime
import re
import subprocess  # nosec B404  # fixed ssh argv list without a shell
from typing import Callable, List, NamedTuple, Optional, Sequence, Tuple

from ostack_agent.config import Config, ConfigError, Node
from ostack_agent.cphealth import (
    ContainerStatus,
    PacemakerStatus,
    parse_crm_mon,
    parse_podman_ps,
)
from ostack_agent.normalize import (
    MAX_SINCE,
    LogRecord,
    clean_line,
    matches_req_id,
    parse_line,
    resolve_timezone,
    validate_req_id,
)
from ostack_agent.output import one_line, truncate
from ostack_agent.platform.base import (
    CheckResult,
    CpHealthResult,
    LogResult,
    NodeError,
    PlatformAdapter,
    PlatformError,
)
from ostack_agent.redact import redact_text

# Must stay identical to SERVICES in node-wrapper/ostack-node-wrapper.sh
# (a test parses the script and compares).
SERVICES = (
    "nova-api",
    "nova-compute",
    "nova-conductor",
    "nova-scheduler",
    "placement-api",
    "neutron-server",
    "keystone",
    "glance-api",
    "cinder-api",
    "cinder-scheduler",
    "cinder-volume",
)

# Must stay identical to the checks in the wrapper's ``check`` case
# (a test parses the script and compares).
NODE_CHECKS = ("uptime", "df", "free")

# Must stay identical to the subcommands in the wrapper's ``cp`` case
# (wrapper protocol v2; a test parses the script and compares).
CP_CHECKS = ("pacemaker", "containers")

SSH_OPTIONS = (
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForwardX11=no",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "PermitLocalCommand=no",
    "-o",
    "RequestTTY=no",
)
SSH_TIMEOUT = 60  # seconds per node, whole ssh invocation

# Wrapper requests this module may send (see tail_command / grep_req_command /
# check_command / cp_command); ssh_argv refuses anything else.
REMOTE_COMMANDS = frozenset({"tail", "grep-req", "check", "cp"})

# Requests whose single argument must come from a fixed allowlist.
_FIXED_ARG_COMMANDS = {"check": NODE_CHECKS, "cp": CP_CHECKS}

CONTROLLER_ROLE = "controller"

TAIL_LINES = 5000  # wrapper maximum
MAX_STDOUT_BYTES = 2 * 1024 * 1024
MAX_STDOUT_LINES = 5000
MAX_STDERR_BYTES = 4096
MAX_ERROR_LEN = 200

# Node check output caps (head kept): bytes, lines, characters per line.
MAX_CHECK_BYTES = 64 * 1024
MAX_CHECK_LINES = 200
MAX_CHECK_LINE_LEN = 300

# Control plane check output caps (head kept). Larger than the node check
# caps because a truncated crm_mon/podman list could hide a problem; the
# adapter marks such a result ``truncated`` so it is never reported healthy.
MAX_CP_BYTES = 512 * 1024
MAX_CP_LINES = 2000
# Characters per cleaned cp line. crm_mon puts a whole clone instance list
# (``* Stopped: [ n1 n2 ... ]``) on one line; cutting it would lose the
# closing ``]`` and hide the list, so a longer line marks the result
# ``truncated`` instead.
MAX_CP_LINE_LEN = 2000

EXIT_OK = 0
EXIT_NOT_AVAILABLE = 1
EXIT_REJECTED = 2
EXIT_SSH = 255

# Same shape the wrapper accepts: words of [A-Za-z0-9._-], single spaces.
_REMOTE_RE = re.compile(r"[A-Za-z0-9._-]+(?: [A-Za-z0-9._-]+)*")
# Defensive re-check of config values that reach the ssh argv.
_ARG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,252}")


class RunResult(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: bytes


Runner = Callable[[List[str]], RunResult]
Clock = Callable[[], datetime.datetime]


def run_ssh(argv: List[str]) -> RunResult:
    """Default runner: argv list, no shell, no stdin, fixed timeout."""
    # argv is built only from constants + validated config (see ssh_argv).
    proc = subprocess.run(  # noqa: S603  # nosec B603
        argv,
        shell=False,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=SSH_TIMEOUT,
        check=False,
    )
    return RunResult(proc.returncode, proc.stdout or b"", proc.stderr or b"")


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _service(service: str) -> str:
    if not isinstance(service, str) or service not in SERVICES:
        raise ValueError("unknown service; expected one of: " + ", ".join(SERVICES))
    return service


def _remote(*words: str) -> str:
    command = " ".join(words)
    if _REMOTE_RE.fullmatch(command) is None or ".." in command:
        raise ValueError("invalid remote request")
    if any(word.startswith("-") for word in words):
        raise ValueError("invalid remote request")
    return command


def tail_command(service: str, lines: int = TAIL_LINES) -> str:
    """Wrapper request ``tail <service> <N>``."""
    if isinstance(lines, bool) or not isinstance(lines, int) or not 1 <= lines <= TAIL_LINES:
        raise ValueError(f"invalid line count; expected 1..{TAIL_LINES}")
    return _remote("tail", _service(service), str(lines))


def grep_req_command(service: str, req_id: str) -> str:
    """Wrapper request ``grep-req <service> <req-id>``."""
    return _remote("grep-req", _service(service), validate_req_id(req_id))


def check_command(check: str) -> str:
    """Wrapper request ``check <uptime|df|free>`` (input never echoed)."""
    if not isinstance(check, str) or check not in NODE_CHECKS:
        raise ValueError("unknown check; expected one of: " + ", ".join(NODE_CHECKS))
    return _remote("check", check)


def cp_command(check: str) -> str:
    """Wrapper request ``cp <pacemaker|containers>`` (input never echoed)."""
    if not isinstance(check, str) or check not in CP_CHECKS:
        raise ValueError("unknown cp check; expected one of: " + ", ".join(CP_CHECKS))
    return _remote("cp", check)


def ssh_argv(node: Node, ssh_user: Optional[str], remote_command: str) -> List[str]:
    """Full ssh argv for one wrapper request on ``node``."""
    if _ARG_RE.fullmatch(node.address or "") is None:
        raise PlatformError("invalid node address in config")
    if (
        not isinstance(remote_command, str)
        or _REMOTE_RE.fullmatch(remote_command) is None
        or remote_command.split(" ", 1)[0] not in REMOTE_COMMANDS
    ):
        raise ValueError("invalid remote request")
    words = remote_command.split(" ")
    allowed = _FIXED_ARG_COMMANDS.get(words[0])
    if allowed is not None and (len(words) != 2 or words[1] not in allowed):
        raise ValueError("invalid remote request")
    argv = ["ssh", *SSH_OPTIONS]
    if ssh_user is not None:
        if _ARG_RE.fullmatch(ssh_user) is None:
            raise PlatformError("invalid ssh_user in config")
        argv += ["-l", ssh_user]
    return argv + ["--", node.address, remote_command]


def _short(text: str) -> str:
    return truncate(redact_text(one_line(text)), MAX_ERROR_LEN)


def _stderr_hint(stderr: bytes) -> str:
    return _short(stderr[:MAX_STDERR_BYTES].decode("utf-8", errors="replace"))


def _cap_lines(stdout: bytes, keep_newest: bool, max_bytes: int, max_lines: int) -> List[str]:
    """Decode at most ``max_bytes`` / ``max_lines``; partial lines dropped."""
    if len(stdout) > max_bytes:
        if keep_newest:
            chunk = stdout[-max_bytes:]
            stdout = chunk[chunk.find(b"\n") + 1 :] if b"\n" in chunk else b""
        else:
            chunk = stdout[:max_bytes]
            stdout = chunk[: chunk.rfind(b"\n") + 1]
    # Split on "\n" only: str.splitlines() also breaks on \r, \x0b, \x0c,
    # \x1c-\x1e, \x85, U+2028/U+2029, which could separate a secret's key
    # from its value and defeat redaction. Other control characters stay in
    # the line for parse_line to clean after it sees the whole line.
    text = stdout.decode("utf-8", errors="replace")
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) > max_lines:
        lines = lines[-max_lines:] if keep_newest else lines[:max_lines]
    return lines


def _exceeds(stdout: bytes, max_bytes: int, max_lines: int) -> bool:
    """True if :func:`_cap_lines` (head kept) would drop any line."""
    if len(stdout) > max_bytes:
        return True
    lines = stdout.count(b"\n") + (0 if stdout.endswith(b"\n") or not stdout else 1)
    return lines > max_lines


def _run(runner: Runner, argv: List[str]) -> Tuple[Optional[RunResult], Optional[str]]:
    """Run one ssh argv; a start/timeout failure becomes a short message."""
    try:
        return runner(argv), None
    except subprocess.TimeoutExpired:
        return None, f"ssh timed out after {SSH_TIMEOUT}s"
    except FileNotFoundError:
        return None, "ssh client not found"
    except OSError:
        return None, "ssh could not be started"


def _exit_error(result: RunResult, failure: str) -> Optional[str]:
    """Short redacted message for a non-zero exit (``failure`` for 1/other)."""
    code = result.returncode
    if code == EXIT_OK:
        return None
    if code == EXIT_REJECTED:
        return "request rejected by node wrapper"
    if code == EXIT_SSH:
        hint = _stderr_hint(result.stderr)
        return _short("ssh failed" + (f": {hint}" if hint else ""))
    return f"{failure} (exit {code})"


def _filter(
    records: Sequence[LogRecord], cutoff: datetime.datetime, req_id: Optional[str]
) -> List[List[LogRecord]]:
    """Keep matching records; timestamp-less lines follow the previous record.

    Returns groups (a timestamped record plus its continuation lines) so the
    merge across nodes keeps continuations attached.
    """
    groups: List[List[LogRecord]] = []
    keep = False
    for record in records:
        if record.timestamp is None:
            if keep:
                groups[-1].append(record)
            continue
        keep = record.timestamp >= cutoff and (req_id is None or matches_req_id(record, req_id))
        if keep:
            groups.append([record])
    return groups


class _NodeOutcome(NamedTuple):
    groups: List[List[LogRecord]]
    skipped: bool
    error: Optional[str]


class RhospAdapter(PlatformAdapter):
    """RHOSP 17.1 adapter; ``runner`` and ``now`` are injectable for tests."""

    def __init__(
        self, config: Config, runner: Optional[Runner] = None, now: Optional[Clock] = None
    ) -> None:
        self._config = config
        self._runner: Runner = runner or run_ssh
        self._now: Clock = now or _utc_now

    def _nodes(self, node: Optional[str]) -> Tuple[Node, ...]:
        if not self._config.nodes:
            raise PlatformError("no nodes configured")
        if node is None:
            return self._config.nodes
        if not isinstance(node, str):
            raise ValueError("invalid node name")
        try:
            return (self._config.get_node(node),)
        except ConfigError as exc:
            raise PlatformError(str(exc)) from None

    def _cutoff(self, since: datetime.timedelta) -> datetime.datetime:
        if not isinstance(since, datetime.timedelta) or not (
            datetime.timedelta(0) < since <= MAX_SINCE
        ):
            raise ValueError("invalid since; expected a duration up to 30d")
        now = self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=datetime.timezone.utc)
        return now - since

    def _zone(self, node: Node) -> datetime.tzinfo:
        """Zone for timestamps without an offset in ``node``'s logs."""
        try:
            return resolve_timezone(self._config.node_timezone(node))
        except ValueError:
            raise PlatformError("invalid log_timezone in config") from None

    def _run_node(
        self,
        node: Node,
        argv: List[str],
        service: str,
        cutoff: datetime.datetime,
        req_id: Optional[str],
        zone: datetime.tzinfo,
    ) -> _NodeOutcome:
        result, error = _run(self._runner, argv)
        if result is None:
            return _NodeOutcome([], False, error)
        if result.returncode == EXIT_NOT_AVAILABLE:
            return _NodeOutcome([], True, None)
        error = _exit_error(result, "node request failed")
        if error is not None:
            return _NodeOutcome([], False, error)
        lines = _cap_lines(
            result.stdout,
            keep_newest=req_id is None,
            max_bytes=MAX_STDOUT_BYTES,
            max_lines=MAX_STDOUT_LINES,
        )
        records = [parse_line(line, node.name, service, tz=zone) for line in lines]
        return _NodeOutcome(_filter(records, cutoff, req_id), False, None)

    def fetch_logs(
        self,
        service: str,
        *,
        since: datetime.timedelta,
        req_id: Optional[str] = None,
        node: Optional[str] = None,
    ) -> LogResult:
        # Validate everything and build every argv before running anything.
        if req_id is not None:
            req_id = validate_req_id(req_id)
            remote = grep_req_command(service, req_id)
        else:
            remote = tail_command(service)
        cutoff = self._cutoff(since)
        nodes = self._nodes(node)
        plans = [(n, ssh_argv(n, self._config.ssh_user, remote), self._zone(n)) for n in nodes]

        groups: List[List[LogRecord]] = []
        skipped: List[str] = []
        errors: List[NodeError] = []
        for target, argv, zone in plans:
            outcome = self._run_node(target, argv, service, cutoff, req_id, zone)
            if outcome.error is not None:
                errors.append(NodeError(target.name, outcome.error))
            elif outcome.skipped:
                skipped.append(target.name)
            else:
                groups.extend(outcome.groups)

        if errors and len(errors) == len(plans):
            detail = "; ".join(f"{e.node}: {e.message}" for e in errors)
            raise PlatformError(_short(f"all nodes failed: {detail}"), tuple(errors))

        # Timestamps are UTC here (log_timezone applied), so nodes in
        # different zones merge in real time order.
        # Stable: equal timestamps keep config node order, then log order.
        groups.sort(key=lambda group: group[0].timestamp)  # type: ignore[arg-type, return-value]
        records = tuple(record for group in groups for record in group)
        return LogResult(records=records, skipped=tuple(skipped), errors=tuple(errors))

    def node_check(self, node: str, check: str) -> CheckResult:
        # Validate everything and build the argv before running anything.
        remote = check_command(check)
        if not isinstance(node, str):
            raise ValueError("invalid node name")
        (target,) = self._nodes(node)
        argv = ssh_argv(target, self._config.ssh_user, remote)

        lines, error = self._check_lines(argv)
        if lines is None:
            raise PlatformError(error or "ssh failed")
        return CheckResult(node=target.name, check=check, lines=tuple(lines))

    def _check_lines(self, argv: List[str]) -> Tuple[Optional[List[str]], Optional[str]]:
        """Run one check argv; cleaned + redacted lines, or a short error."""
        lines, _, error = self._capped_lines(
            argv, MAX_CHECK_BYTES, MAX_CHECK_LINES, MAX_CHECK_LINE_LEN
        )
        return lines, error

    def _capped_lines(
        self, argv: List[str], max_bytes: int, max_lines: int, max_line_len: int
    ) -> Tuple[Optional[List[str]], bool, Optional[str]]:
        """Cleaned + redacted head lines, whether any were cut, or an error.

        A line longer than ``max_line_len`` after cleaning is cut to that
        length and also counts as cut output.
        """
        result, error = _run(self._runner, argv)
        if result is None:
            return None, False, error or "ssh failed"
        error = _exit_error(result, "check failed")
        if error is not None:
            return None, False, error
        truncated = _exceeds(result.stdout, max_bytes, max_lines)
        raw = _cap_lines(result.stdout, keep_newest=False, max_bytes=max_bytes, max_lines=max_lines)
        lines: List[str] = []
        for line in raw:
            # One character over the cap tells a long line from one at the cap;
            # a long line is cleaned again at the cap (redaction runs inside
            # clean_line before any cut, and a withheld marker stays whole).
            cleaned = clean_line(line, max_line_len + 1)
            if len(cleaned) > max_line_len:
                truncated = True
                cleaned = clean_line(line, max_line_len)
            if cleaned:
                lines.append(cleaned)
        return lines, truncated, None

    def _controllers(self, node: Optional[str]) -> Tuple[Node, ...]:
        if node is not None:
            return self._nodes(node)
        controllers = tuple(n for n in self._config.nodes if CONTROLLER_ROLE in n.roles)
        if not controllers:
            raise PlatformError("no controller nodes configured")
        return controllers

    def cp_health(self, node: Optional[str] = None) -> CpHealthResult:
        # Validate everything and build every argv before running anything.
        targets = self._controllers(node)
        user = self._config.ssh_user
        pcmk_remote = cp_command("pacemaker")
        ctr_remote = cp_command("containers")
        pcmk_plans = [(n, ssh_argv(n, user, pcmk_remote)) for n in targets]
        ctr_plans = [(n, ssh_argv(n, user, ctr_remote)) for n in targets]

        errors: List[NodeError] = []
        pacemaker: Optional[PacemakerStatus] = None
        pacemaker_node: Optional[str] = None
        best = -1
        # Cluster-wide view: stop at the first controller with a quorate view.
        # A partition without (or with unknown) quorum may be isolated, so
        # keep asking and prefer a quorate one; unrecognized output is an
        # error but is kept (last one) when nothing better arrives.
        for target, argv in pcmk_plans:
            lines, truncated, error = self._capped_lines(
                argv, MAX_CP_BYTES, MAX_CP_LINES, MAX_CP_LINE_LEN
            )
            if lines is None:
                errors.append(NodeError(target.name, f"pacemaker: {error}"))
                continue
            status = parse_crm_mon(lines)
            if truncated:
                status = dataclasses.replace(status, truncated=True)
            if not status.parsed:
                errors.append(NodeError(target.name, "pacemaker: unrecognized crm_mon output"))
            rank = (2 if status.quorum is True else 1) if status.parsed else 0
            if rank > best or rank == best == 0:
                pacemaker, pacemaker_node, best = status, target.name, rank
            if rank == 2:
                break

        containers: List[Tuple[str, ContainerStatus]] = []
        for target, argv in ctr_plans:
            lines, truncated, error = self._capped_lines(
                argv, MAX_CP_BYTES, MAX_CP_LINES, MAX_CP_LINE_LEN
            )
            if lines is None:
                errors.append(NodeError(target.name, f"containers: {error}"))
                continue
            ctr = parse_podman_ps(lines)
            if truncated:
                ctr = dataclasses.replace(ctr, truncated=True)
            containers.append((target.name, ctr))

        if pacemaker is None and not containers:
            detail = "; ".join(f"{e.node}: {e.message}" for e in errors)
            raise PlatformError(_short(f"all control plane checks failed: {detail}"), tuple(errors))
        return CpHealthResult(
            pacemaker=pacemaker,
            pacemaker_node=pacemaker_node,
            containers_by_node=tuple(containers),
            errors=tuple(errors),
        )
