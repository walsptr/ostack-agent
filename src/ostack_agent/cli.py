"""Typer CLI for ostack-agent.

Commands must stay read-only and must never offer a generic "run arbitrary
command" path (see AGENTS.md section 3). Commands not wired up yet are stubs
that exit with :data:`NOT_IMPLEMENTED_EXIT`; runtime errors exit with
:data:`ERROR_EXIT`.
"""

from typing import Any, Callable, Dict, List, Mapping, NoReturn, Optional, Sequence

import typer

from ostack_agent import __version__
from ostack_agent.api import agents as agent_fields
from ostack_agent.api import events as event_fields
from ostack_agent.api import hypervisors as hypervisor_fields
from ostack_agent.api import ports as port_fields
from ostack_agent.api import quotas as quota_fields
from ostack_agent.api import servers as server_fields
from ostack_agent.api import services as service_fields
from ostack_agent.api import volumes as volume_fields
from ostack_agent.api.client import (
    ApiError,
    ReadOnlyCloud,
    default_connection_factory,
    require_cloud,
)
from ostack_agent.config import Config, ConfigError, load_config
from ostack_agent.normalize import format_record, parse_since, record_to_dict, validate_req_id
from ostack_agent.output import (
    MAX_VALUE_LEN,
    format_value,
    one_line,
    render_json,
    render_list,
    render_record,
    truncate,
)
from ostack_agent.platform import rhosp
from ostack_agent.platform.base import (
    CheckResult,
    LogResult,
    NodeError,
    PlatformAdapter,
    PlatformError,
)
from ostack_agent.readonly import ReadOnlyViolation
from ostack_agent.redact import redact_text

NOT_IMPLEMENTED_EXIT = 2
ERROR_EXIT = 1

# Resource types accepted by `ostack info`; see _INFO_HANDLERS for implemented ones.
INFO_RESOURCES = ("server", "hypervisor", "service", "agent", "port", "volume", "quota")
MAX_ID_LEN = 255
# Characters that could change the request path or query when the ID ends up
# in a URL.
_ID_FORBIDDEN_CHARS = frozenset("/\\?#%")

# Dependency injection point: Config -> zero-argument connection factory.
# Tests replace it with a fixture-backed fake; nothing else should.
connection_factory: Callable[[Config], Callable[[], Any]] = default_connection_factory

# Dependency injection point: Config -> RHOSP adapter (default: real ssh
# runner). Tests replace it with an adapter on a fake runner; nothing else
# should.
rhosp_adapter_factory: Callable[[Config], PlatformAdapter] = rhosp.RhospAdapter

# `ostack logs` text output: at most LOG_MAX_LINES log lines (including the
# "earlier lines omitted" marker), then at most LOG_MAX_NODE_LINES lines about
# skipped/failed nodes. Both must be >= 2: the text output keeps
# LOG_MAX_LINES - 1 records next to the "omitted" marker, and _node_lines
# keeps `room - 1` error lines next to the "more nodes failed" line, where
# room >= LOG_MAX_NODE_LINES - 1 (a negative slice would keep the wrong lines).
LOG_MAX_LINES = 40
LOG_MAX_NODE_LINES = 5

# `ostack node` text output: at most NODE_MAX_LINES lines in total, including
# the header line and the "more lines omitted" marker (must be >= 3).
NODE_MAX_LINES = 40


def _check_log_limits(max_lines: int, max_node_lines: int) -> None:
    """Raise ValueError unless both output limits are at least 2."""
    if max_lines < 2 or max_node_lines < 2:
        raise ValueError("LOG_MAX_LINES and LOG_MAX_NODE_LINES must be >= 2")


_check_log_limits(LOG_MAX_LINES, LOG_MAX_NODE_LINES)

app = typer.Typer(
    name="ostack",
    help="OStack Agent: strictly read-only OpenStack operations helper.",
    no_args_is_help=True,
    add_completion=False,
    # No Rich tracebacks: they print local variables, which may hold secrets.
    pretty_exceptions_enable=False,
    rich_markup_mode=None,
)

events_app = typer.Typer(
    help="Show events for a resource (only 'server' is supported).",
    no_args_is_help=True,
)
app.add_typer(events_app, name="events")

JsonOpt = typer.Option(False, "--json", help="Emit JSON instead of compact text.")


def _not_implemented(command: str) -> NoReturn:
    typer.echo(f"ostack {command}: not implemented yet", err=True)
    raise typer.Exit(code=NOT_IMPLEMENTED_EXIT)


def _fail(message: str) -> NoReturn:
    typer.echo(f"ostack: {redact_text(message)}", err=True, color=False)
    raise typer.Exit(code=ERROR_EXIT)


def _emit(text: str) -> None:
    typer.echo(text, color=False)


def validate_id(value: str) -> str:
    """Reject IDs that could be read as options or alter a request URL."""
    if not value or len(value) > MAX_ID_LEN:
        raise ValueError(f"invalid ID: must be 1-{MAX_ID_LEN} characters")
    if value.startswith("-"):
        raise ValueError("invalid ID: must not start with '-'")
    if value in (".", ".."):
        raise ValueError("invalid ID: '.' and '..' are not allowed")
    for ch in value:
        if ch.isspace() or not ch.isprintable():
            raise ValueError("invalid ID: whitespace and control characters are not allowed")
        if ch in _ID_FORBIDDEN_CHARS:
            raise ValueError("invalid ID: characters / \\ ? # % are not allowed")
    return value


def _open_cloud() -> ReadOnlyCloud:
    cfg = load_config()
    require_cloud(cfg)
    return ReadOnlyCloud(connection_factory(cfg))


def _found_id(found: Optional[Mapping[str, Any]], kind: str) -> str:
    """ID of a ``find_*`` result; a missing result or ID means not found."""
    found_id = None if found is None else found.get("id")
    if found_id in (None, ""):
        _fail(f"{kind} not found")
    return str(found_id)


def _show_list(rows: Any, columns: Any, empty: str, json_out: bool) -> None:
    _emit(render_json(rows) if json_out else render_list(rows, columns, empty=empty))


def _show_record(record: Mapping[str, Any], fields: Any, json_out: bool) -> None:
    _emit(render_json(record) if json_out else render_record(record, fields))


def _info_server(server_id: Optional[str], json_out: bool) -> None:
    compute = _open_cloud().compute
    if server_id is None:
        rows = [server_fields.server_summary(item) for item in compute.servers()]
        _show_list(rows, server_fields.LIST_COLUMNS, "(no servers)", json_out)
        return
    found_id = _found_id(compute.find_server(server_id), "server")
    detail = server_fields.server_detail(compute.get_server(found_id))
    _show_record(detail, server_fields.DETAIL_FIELDS, json_out)


def _info_hypervisor(hypervisor_id: Optional[str], json_out: bool) -> None:
    compute = _open_cloud().compute
    if hypervisor_id is None:
        rows = hypervisor_fields.hypervisor_rows(compute.hypervisors())
        _show_list(rows, hypervisor_fields.LIST_COLUMNS, "(no hypervisors)", json_out)
        return
    found_id = _found_id(compute.find_hypervisor(hypervisor_id), "hypervisor")
    detail = hypervisor_fields.hypervisor_detail(compute.get_hypervisor(found_id))
    _show_record(detail, hypervisor_fields.DETAIL_FIELDS, json_out)


def _info_service(service_id: Optional[str], json_out: bool) -> None:
    records = _open_cloud().compute.services()
    if service_id is None:
        rows = service_fields.service_rows(records)
        _show_list(rows, service_fields.LIST_COLUMNS, "(no services)", json_out)
        return
    detail = service_fields.find_by_id(records, service_id)
    if detail is None:
        _fail("service not found")
    _show_record(detail, service_fields.DETAIL_FIELDS, json_out)


def _info_agent(agent_id: Optional[str], json_out: bool) -> None:
    network = _open_cloud().network
    if agent_id is None:
        rows = agent_fields.agent_rows(network.agents())
        _show_list(rows, agent_fields.LIST_COLUMNS, "(no agents)", json_out)
        return
    detail = agent_fields.agent_detail(network.get_agent(agent_id))
    _show_record(detail, agent_fields.DETAIL_FIELDS, json_out)


def _info_port(port_id: Optional[str], json_out: bool) -> None:
    network = _open_cloud().network
    if port_id is None:
        rows = [port_fields.port_summary(item) for item in network.ports()]
        _show_list(rows, port_fields.LIST_COLUMNS, "(no ports)", json_out)
        return
    found_id = _found_id(network.find_port(port_id), "port")
    detail = port_fields.port_detail(network.get_port(found_id))
    _show_record(detail, port_fields.DETAIL_FIELDS, json_out)


def _info_volume(volume_id: Optional[str], json_out: bool) -> None:
    block_storage = _open_cloud().block_storage
    if volume_id is None:
        rows = [volume_fields.volume_summary(item) for item in block_storage.volumes()]
        _show_list(rows, volume_fields.LIST_COLUMNS, "(no volumes)", json_out)
        return
    found_id = _found_id(block_storage.find_volume(volume_id), "volume")
    detail = volume_fields.volume_detail(block_storage.get_volume(found_id))
    _show_record(detail, volume_fields.DETAIL_FIELDS, json_out)


def _quota_project_id(cloud: ReadOnlyCloud, project_id: Optional[str]) -> str:
    if project_id is not None:
        return project_id
    current = cloud.current_project_id()
    if not current:
        _fail("current project ID is not available; pass PROJECT_ID")
    try:
        return validate_id(current)
    except ValueError:
        _fail("current project ID from the connection is not a valid ID")


def _info_quota(project_id: Optional[str], json_out: bool) -> None:
    cloud = _open_cloud()
    target = _quota_project_id(cloud, project_id)
    readers: Dict[str, Callable[[], Mapping[str, Any]]] = {
        "compute": lambda: cloud.compute.get_quota_set(target),
        "network": lambda: cloud.network.get_quota(target),
        "volume": lambda: cloud.block_storage.get_quota_set(target),
    }
    rows: List[Dict[str, Any]] = []
    errors: List[str] = []
    for service, resources in quota_fields.SERVICES:
        try:
            record = readers[service]()
        except ApiError as exc:
            # One failing service (no endpoint, policy denied, not found)
            # must not hide the others.
            errors.append(f"{service}: {exc}")
            rows.append(quota_fields.unavailable_row(service, str(exc)))
            continue
        rows.extend(quota_fields.quota_rows(service, resources, record))
    if len(errors) == len(quota_fields.SERVICES):
        _fail(quota_fields.short_error("quota unavailable; " + "; ".join(errors)))
    if json_out:
        _emit(render_json(rows))
    else:
        lines = [render_list(rows, quota_fields.COLUMNS)]
        lines.extend(redact_text(format_value(line)) for line in quota_fields.error_lines(rows))
        _emit("\n".join(lines))


_INFO_HANDLERS: Dict[str, Callable[[Optional[str], bool], None]] = {
    "server": _info_server,
    "hypervisor": _info_hypervisor,
    "service": _info_service,
    "agent": _info_agent,
    "port": _info_port,
    "volume": _info_volume,
    "quota": _info_quota,
}


def _events_server(server_id: str, json_out: bool) -> None:
    compute = _open_cloud().compute
    found_id = _found_id(compute.find_server(server_id), "server")
    rows = event_fields.action_rows(compute.server_actions(found_id))
    if json_out:
        _emit(render_json(rows))
    else:
        _emit(
            render_list(
                rows,
                event_fields.TEXT_COLUMNS,
                empty="(no actions)",
                full_columns=event_fields.FULL_COLUMNS,
                keep_last=True,
            )
        )


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"ostack-agent {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    """OStack Agent: strictly read-only OpenStack operations helper."""


@app.command()
def detect(json_out: bool = JsonOpt) -> None:
    """Detect the OpenStack platform (RHOSP, RHOSO, kolla)."""
    _not_implemented("detect")


@app.command()
def info(
    resource: str = typer.Argument(..., help="Resource type, e.g. server, hypervisor, port."),
    resource_id: Optional[str] = typer.Argument(
        None,
        metavar="[ID]",
        help=(
            "Resource ID. For quota: a project ID (default: current project); "
            "the project is not verified, an unknown ID shows default quotas."
        ),
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Show read-only information about an OpenStack resource."""
    if resource not in INFO_RESOURCES:
        _fail("unknown resource; choose one of: " + ", ".join(INFO_RESOURCES))
    if resource_id is not None:
        try:
            validate_id(resource_id)
        except ValueError as exc:
            _fail(str(exc))
    handler = _INFO_HANDLERS.get(resource)
    if handler is None:
        _not_implemented(f"info {resource}")
    try:
        handler(resource_id, json_out)
    except (ConfigError, ApiError, ReadOnlyViolation) as exc:
        _fail(str(exc))


@events_app.command("server")
def events_server(
    server_id: str = typer.Argument(..., metavar="ID", help="Server ID or name."),
    json_out: bool = JsonOpt,
) -> None:
    """Show instance actions (including request_id) for a server, oldest first."""
    try:
        validate_id(server_id)
    except ValueError as exc:
        _fail(str(exc))
    try:
        _events_server(server_id, json_out)
    except (ConfigError, ApiError, ReadOnlyViolation) as exc:
        _fail(str(exc))


@app.command()
def logs(
    service: str = typer.Argument(
        ...,
        help="Service name, one of: " + ", ".join(rhosp.SERVICES) + ".",
    ),
    req_id: Optional[str] = typer.Option(
        None, "--req-id", help="Only lines of this request, exactly req-<uuid>."
    ),
    since: str = typer.Option(
        "1h",
        "--since",
        help="Time window <n>(s|m|h|d) with n in 1..9999, at most 30d, e.g. 30m, 1h, 2d.",
    ),
    node: Optional[str] = typer.Option(
        None, "--node", help="Restrict to one node name from config (default: all nodes)."
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Search normalized service logs (RHOSP: over ssh through the node wrapper).

    Output lines: timestamp | node | service | level | message (UTC, oldest
    first, secrets redacted). Text output keeps the newest lines.
    """
    try:
        # Validate every argument before any config, ssh or adapter work.
        if service not in rhosp.SERVICES:
            raise ValueError("unknown service; expected one of: " + ", ".join(rhosp.SERVICES))
        valid_req_id = None if req_id is None else validate_req_id(req_id)
        window = parse_since(since)
        adapter = _rhosp_adapter(load_config(), node, "logs")
        result = adapter.fetch_logs(service, since=window, req_id=valid_req_id, node=node)
    except PlatformError as exc:
        _fail_nodes(str(exc), exc.errors)
    except (ConfigError, ValueError, ReadOnlyViolation) as exc:
        _fail(str(exc))
    _emit(render_json(_logs_json(result)) if json_out else _logs_text(result))


def _rhosp_adapter(cfg: Config, node: Optional[str], command: str) -> PlatformAdapter:
    """RHOSP adapter after platform, nodes and ``node`` checks (names not echoed)."""
    if cfg.platform == "auto":
        raise ConfigError(
            "platform detection is not available yet; set 'platform: rhosp' in config.yaml"
        )
    if cfg.platform != "rhosp":
        raise ConfigError(f"ostack {command}: platform not supported yet (only rhosp)")
    if not cfg.nodes:
        raise ConfigError("no nodes configured; add nodes to config.yaml")
    if node is not None:
        cfg.get_node(node)  # ConfigError for an unknown node (name not echoed)
    return rhosp_adapter_factory(cfg)


def _node_lines(skipped: Sequence[str], errors: Sequence[NodeError]) -> List[str]:
    """Short, redacted lines about skipped and failed nodes (bounded count)."""
    lines: List[str] = []
    if skipped:
        lines.append("skipped (no log): " + ", ".join(skipped))
    room = LOG_MAX_NODE_LINES - len(lines)
    shown = errors if len(errors) <= room else errors[: room - 1]
    lines.extend(f"error: {e.node}: {e.message}" for e in shown)
    if len(shown) < len(errors):
        lines.append(f"error: {len(errors) - len(shown)} more nodes failed")
    return [redact_text(truncate(one_line(line), MAX_VALUE_LEN)) for line in lines]


def _fail_nodes(summary: str, errors: Sequence[NodeError]) -> NoReturn:
    if errors:
        summary = "all nodes failed"
    lines = [f"ostack: {redact_text(one_line(summary))}"] + _node_lines((), errors)
    typer.echo("\n".join(lines), err=True, color=False)
    raise typer.Exit(code=ERROR_EXIT)


def _logs_text(result: LogResult) -> str:
    _check_log_limits(LOG_MAX_LINES, LOG_MAX_NODE_LINES)
    records = result.records
    omitted: List[str] = []
    if len(records) > LOG_MAX_LINES:
        # Cut before formatting: format_record is the expensive step.
        keep = LOG_MAX_LINES - 1
        omitted = [f"... {len(records) - keep} earlier lines omitted"]
        records = records[-keep:]
    lines = omitted + [format_record(record) for record in records]
    if not lines:
        lines = ["(no matching log lines)"]
    lines.extend(_node_lines(result.skipped, result.errors))
    return redact_text("\n".join(lines))


def _logs_json(result: LogResult) -> Dict[str, Any]:
    return {
        "records": [record_to_dict(record) for record in result.records],
        "skipped": list(result.skipped),
        "errors": [{"node": e.node, "message": e.message} for e in result.errors],
    }


@app.command("cp-health")
def cp_health(json_out: bool = JsonOpt) -> None:
    """Summarize control plane health."""
    _not_implemented("cp-health")


@app.command()
def node(
    node_name: str = typer.Argument(..., metavar="NODE", help="Node name from config."),
    check: str = typer.Argument(
        ...,
        metavar="CHECK",
        help="Whitelisted check, one of: " + ", ".join(rhosp.NODE_CHECKS) + ".",
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Run a whitelisted read-only check on a node (RHOSP: via the node wrapper).

    Output: a "node: <name> | check: <check>" line, then the check output
    with control characters removed and secrets redacted.
    """
    try:
        # Validate the check before any config, ssh or adapter work.
        if check not in rhosp.NODE_CHECKS:
            raise ValueError("unknown check; expected one of: " + ", ".join(rhosp.NODE_CHECKS))
        adapter = _rhosp_adapter(load_config(), node_name, "node")
        result = adapter.node_check(node_name, check)
    except (PlatformError, ConfigError, ValueError, ReadOnlyViolation) as exc:
        _fail(str(exc))
    _emit(render_json(_node_json(result)) if json_out else _node_text(result))


def _node_text(result: CheckResult) -> str:
    if NODE_MAX_LINES < 3:
        raise ValueError("NODE_MAX_LINES must be >= 3")
    header = f"node: {result.node} | check: {result.check}"
    body = list(result.lines) or ["(no output)"]
    room = NODE_MAX_LINES - 1
    if len(body) > room:
        keep = room - 1
        body = body[:keep] + [f"... {len(body) - keep} more lines omitted"]
    return redact_text("\n".join([header] + body))


def _node_json(result: CheckResult) -> Dict[str, Any]:
    return {"node": result.node, "check": result.check, "lines": list(result.lines)}
