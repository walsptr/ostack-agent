"""Abstract platform adapter interface.

An adapter exposes a small, fixed set of read-only operations. There is
deliberately no "run a command" method: every operation maps to a fixed,
allowlisted request built inside the adapter.
"""

import abc
import datetime
from dataclasses import dataclass
from typing import Callable, List, NamedTuple, Optional, Sequence, Tuple

from ostack_agent.cphealth import ContainerStatus, PacemakerStatus
from ostack_agent.normalize import LogRecord, matches_req_id


class RunResult(NamedTuple):
    """Exit code and raw output of one fixed, guarded argv (ssh or oc)."""

    returncode: int
    stdout: bytes
    stderr: bytes


# A runner executes one already-validated argv list (never through a shell).
Runner = Callable[[List[str]], RunResult]


@dataclass(frozen=True)
class NodeError:
    """One node that could not be read; ``message`` is redacted and short."""

    node: str
    message: str


class PlatformError(Exception):
    """Adapter failure that is safe to show (message redacted and short).

    ``errors`` holds the per-node failures when every node failed, so a
    caller can show each one instead of only the shortened summary.
    """

    def __init__(self, message: str, errors: Tuple[NodeError, ...] = ()) -> None:
        super().__init__(message)
        self.errors: Tuple[NodeError, ...] = tuple(errors)


@dataclass(frozen=True)
class LogResult:
    """Normalized records from every reachable node plus per-node problems.

    ``skipped`` lists nodes where the log does not exist (not an error: not
    every service runs on every node); ``errors`` lists nodes that failed.
    """

    records: Tuple[LogRecord, ...] = ()
    skipped: Tuple[str, ...] = ()
    errors: Tuple[NodeError, ...] = ()


def cap_lines(stdout: bytes, keep_newest: bool, max_bytes: int, max_lines: int) -> List[str]:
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


def filter_groups(
    records: Sequence[LogRecord], cutoff: datetime.datetime, req_id: Optional[str]
) -> List[List[LogRecord]]:
    """Keep matching records; timestamp-less lines follow the previous record.

    Returns groups (a timestamped record plus its continuation lines) so the
    merge across nodes (or pods) keeps continuations attached.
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


@dataclass(frozen=True)
class CheckResult:
    """Output of one whitelisted node check; every line cleaned and redacted."""

    node: str
    check: str
    lines: Tuple[str, ...] = ()


@dataclass(frozen=True)
class CpHealthResult:
    """Control plane health from the controllers.

    ``pacemaker`` is the cluster-wide view read from ``pacemaker_node`` (the
    first controller that answered; both ``None`` if none did).
    ``containers_by_node`` pairs each controller that answered with its
    container summary. ``errors`` lists every failed request, the message
    prefixed with the check name (``pacemaker: ...`` / ``containers: ...``).
    """

    pacemaker: Optional[PacemakerStatus] = None
    pacemaker_node: Optional[str] = None
    containers_by_node: Tuple[Tuple[str, ContainerStatus], ...] = ()
    errors: Tuple[NodeError, ...] = ()


class PlatformAdapter(abc.ABC):
    """Read-only access to one deployment's nodes."""

    @abc.abstractmethod
    def fetch_logs(
        self,
        service: str,
        *,
        since: datetime.timedelta,
        req_id: Optional[str] = None,
        node: Optional[str] = None,
    ) -> LogResult:
        """Normalized log records of ``service`` newer than ``now - since``.

        ``req_id`` (``req-<uuid>``) restricts the result to that request;
        ``node`` restricts it to one configured node (default: all nodes).
        """

    @abc.abstractmethod
    def node_check(self, node: str, check: str) -> CheckResult:
        """Run one whitelisted read-only ``check`` on the configured ``node``."""

    @abc.abstractmethod
    def cp_health(self, node: Optional[str] = None) -> CpHealthResult:
        """Control plane health of the controllers (or only ``node``)."""
