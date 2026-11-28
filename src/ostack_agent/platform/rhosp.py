"""RHOSP 17.1 (TripleO) adapter: logs over ssh through the node wrapper.

Every node runs ``node-wrapper/ostack-node-wrapper.sh`` as the ssh
``ForceCommand``. This module only ever sends protocol v1 requests
``tail <service> <N>`` and ``grep-req <service> <req-id>``; the ssh argv is
built from constants plus validated config values, and is always passed to
the runner as a list (never through a shell).

Wrapper output is raw log text: it is capped, decoded and passed through
:func:`ostack_agent.normalize.parse_line` (cleaning + redaction) before
anything leaves this module. Raw stdout/stderr are never returned.
"""

import datetime
import re
import subprocess  # nosec B404  # fixed ssh argv list without a shell
from typing import Callable, List, NamedTuple, Optional, Sequence, Tuple

from ostack_agent.config import Config, ConfigError, Node
from ostack_agent.normalize import (
    MAX_SINCE,
    LogRecord,
    matches_req_id,
    parse_line,
    validate_req_id,
)
from ostack_agent.output import one_line, truncate
from ostack_agent.platform.base import LogResult, NodeError, PlatformAdapter, PlatformError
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

# Wrapper protocol v1 requests this module may send (see tail_command /
# grep_req_command); ssh_argv refuses anything else.
REMOTE_COMMANDS = frozenset({"tail", "grep-req"})

TAIL_LINES = 5000  # wrapper maximum
MAX_STDOUT_BYTES = 2 * 1024 * 1024
MAX_STDOUT_LINES = 5000
MAX_STDERR_BYTES = 4096
MAX_ERROR_LEN = 200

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


def _cap_lines(stdout: bytes, keep_newest: bool) -> List[str]:
    """Decode at most MAX_STDOUT_BYTES / MAX_STDOUT_LINES; partial lines dropped."""
    if len(stdout) > MAX_STDOUT_BYTES:
        if keep_newest:
            chunk = stdout[-MAX_STDOUT_BYTES:]
            stdout = chunk[chunk.find(b"\n") + 1 :] if b"\n" in chunk else b""
        else:
            chunk = stdout[:MAX_STDOUT_BYTES]
            stdout = chunk[: chunk.rfind(b"\n") + 1]
    # Split on "\n" only: str.splitlines() also breaks on \r, \x0b, \x0c,
    # \x1c-\x1e, \x85, U+2028/U+2029, which could separate a secret's key
    # from its value and defeat redaction. Other control characters stay in
    # the line for parse_line to clean after it sees the whole line.
    text = stdout.decode("utf-8", errors="replace")
    lines = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) > MAX_STDOUT_LINES:
        lines = lines[-MAX_STDOUT_LINES:] if keep_newest else lines[:MAX_STDOUT_LINES]
    return lines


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

    def _run_node(
        self,
        node: Node,
        argv: List[str],
        service: str,
        cutoff: datetime.datetime,
        req_id: Optional[str],
    ) -> _NodeOutcome:
        try:
            result = self._runner(argv)
        except subprocess.TimeoutExpired:
            return _NodeOutcome([], False, f"ssh timed out after {SSH_TIMEOUT}s")
        except FileNotFoundError:
            return _NodeOutcome([], False, "ssh client not found")
        except OSError:
            return _NodeOutcome([], False, "ssh could not be started")
        code = result.returncode
        if code == EXIT_NOT_AVAILABLE:
            return _NodeOutcome([], True, None)
        if code == EXIT_REJECTED:
            return _NodeOutcome([], False, "request rejected by node wrapper")
        if code == EXIT_SSH:
            hint = _stderr_hint(result.stderr)
            return _NodeOutcome([], False, _short("ssh failed" + (f": {hint}" if hint else "")))
        if code != EXIT_OK:
            return _NodeOutcome([], False, f"node request failed (exit {code})")
        lines = _cap_lines(result.stdout, keep_newest=req_id is None)
        records = [parse_line(line, node.name, service) for line in lines]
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
        plans = [(n, ssh_argv(n, self._config.ssh_user, remote)) for n in nodes]

        groups: List[List[LogRecord]] = []
        skipped: List[str] = []
        errors: List[NodeError] = []
        for target, argv in plans:
            outcome = self._run_node(target, argv, service, cutoff, req_id)
            if outcome.error is not None:
                errors.append(NodeError(target.name, outcome.error))
            elif outcome.skipped:
                skipped.append(target.name)
            else:
                groups.extend(outcome.groups)

        if errors and len(errors) == len(plans):
            detail = "; ".join(f"{e.node}: {e.message}" for e in errors)
            raise PlatformError(_short(f"all nodes failed: {detail}"), tuple(errors))

        # Stable: equal timestamps keep config node order, then log order.
        groups.sort(key=lambda group: group[0].timestamp)  # type: ignore[arg-type, return-value]
        records = tuple(record for group in groups for record in group)
        return LogResult(records=records, skipped=tuple(skipped), errors=tuple(errors))
