"""Abstract platform adapter interface.

An adapter exposes a small, fixed set of read-only operations. There is
deliberately no "run a command" method: every operation maps to a fixed,
allowlisted request built inside the adapter.
"""

import abc
import datetime
from dataclasses import dataclass
from typing import Callable, List, NamedTuple, Optional, Tuple

from ostack_agent.cphealth import ContainerStatus, PacemakerStatus
from ostack_agent.normalize import LogRecord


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
