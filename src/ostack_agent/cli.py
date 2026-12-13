"""Typer CLI for ostack-agent.

Commands must stay read-only and must never offer a generic "run arbitrary
command" path (see AGENTS.md section 3). Commands not wired up yet are stubs
that exit with :data:`NOT_IMPLEMENTED_EXIT`; runtime errors exit with
:data:`ERROR_EXIT`.
"""

import datetime
import os
import subprocess  # nosec B404  # fixed claude argv list without a shell (ostack ask)
import sys
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    NamedTuple,
    NoReturn,
    Optional,
    Sequence,
    Tuple,
)

import typer
from typer.core import TyperCommand

from ostack_agent import __version__, launcher, osc, osc_inprocess
from ostack_agent import detect as platform_detect
from ostack_agent.api import agents as agent_fields
from ostack_agent.api import credentials as credential_fields
from ostack_agent.api import events as event_fields
from ostack_agent.api import flavors as flavor_fields
from ostack_agent.api import hypervisors as hypervisor_fields
from ostack_agent.api import names as name_lookup
from ostack_agent.api import ports as port_fields
from ostack_agent.api import quotas as quota_fields
from ostack_agent.api import servers as server_fields
from ostack_agent.api import services as service_fields
from ostack_agent.api import volumes as volume_fields
from ostack_agent.api.client import (
    ApiError,
    ReadOnlyCloud,
    default_connection_factory,
    pinned_connection_factory,
    require_cloud,
)
from ostack_agent.config import Config, ConfigError, load_config
from ostack_agent.cphealth import (
    KEY_BUNDLES,
    Capped,
    ContainerStatus,
    PacemakerStatus,
    leftovers_explained,
)
from ostack_agent.normalize import format_record, parse_since, record_to_dict, validate_req_id
from ostack_agent.output import (
    EMPTY,
    MAX_VALUE_LEN,
    format_value,
    one_line,
    render_json,
    render_list,
    render_record,
    truncate,
)
from ostack_agent.platform import rhoso, rhosp
from ostack_agent.platform.base import (
    CheckResult,
    CpHealthResult,
    LogResult,
    NodeError,
    PlatformAdapter,
    PlatformError,
)
from ostack_agent.readonly import OPENSTACK_COMMANDS, ReadOnlyViolation
from ostack_agent.redact import redact_text
from ostack_agent.rhoso_pods import LOG_SOURCES
from ostack_agent.rhoso_status import CONTROLPLANE_KIND, NODESET_KIND, CrReport, CrStatus
from ostack_agent.rhoso_status import verdict as cr_verdict

NOT_IMPLEMENTED_EXIT = 2
ERROR_EXIT = 1

# Resource types accepted by `ostack info`; see _INFO_HANDLERS for implemented ones.
INFO_RESOURCES = (
    "server",
    "hypervisor",
    "service",
    "agent",
    "port",
    "volume",
    "flavor",
    "quota",
    "credential",
)
# `ostack info` resources whose list accepts --all-projects.
ALL_PROJECTS_RESOURCES = ("server", "volume", "port")
ALL_PROJECTS_USAGE = "--all-projects only applies to the server, volume or port list (no ID)"
# Most records an `ostack info server|volume|port` list reads from the SDK
# generator; one more is pulled only to know that the list was cut.
MAX_LIST_FETCH = 500
LIST_NOT_READ_LINE = (
    f"... more items not read (limit {MAX_LIST_FETCH}); narrow the query or show one by ID or name"
)
MISSING_PROJECT_PORTS = "current project ID is not available; port list refused"
MAX_ID_LEN = 255
# Characters that could change the request path or query when the ID ends up
# in a URL.
_ID_FORBIDDEN_CHARS = frozenset("/\\?#%")

# Dependency injection point: Config -> zero-argument connection factory.
# Tests replace it with a fixture-backed fake; nothing else should.
connection_factory: Callable[[Config], Callable[[], Any]] = default_connection_factory

# Clock for `ostack info credential` (aware UTC datetime). Tests replace it.
credential_now_fn: Callable[[], datetime.datetime] = credential_fields.utc_now


def _default_launcher_exec(path: str, argv: List[str], env: Dict[str, str]) -> None:
    """Replace this process with ``claude`` (``ostack chat``); returns only in tests."""
    sys.stdout.flush()
    sys.stderr.flush()
    os.execve(path, argv, env)  # noqa: S606  # nosec B606  # fixed argv, absolute path


def _default_launcher_run(argv: List[str], input: bytes, cwd: str, env: Dict[str, str]) -> int:
    """Run ``claude`` (``ostack ask``) and return its exit status.

    stdout and stderr are inherited (not captured): the answer goes to the
    operator unchanged. The question is the only stdin.
    """
    sys.stdout.flush()
    sys.stderr.flush()
    proc = subprocess.run(  # noqa: S603  # nosec B603  # fixed argv, no shell
        argv, input=input, cwd=cwd, env=env, check=False
    )
    return proc.returncode


# Dependency injection points for ostack chat / ostack ask. Tests replace
# them (tests/conftest.py installs hooks that fail hard, so no test ever runs
# a real claude); nothing else should.
launcher_preflight: Callable[[Optional[str], Optional[str]], launcher.Preflight] = (
    launcher.preflight
)
launcher_exec: Callable[[str, List[str], Dict[str, str]], None] = _default_launcher_exec
launcher_run: Callable[[List[str], bytes, str, Dict[str, str]], int] = _default_launcher_run

# Dependency injection point: Config -> RHOSP adapter (default: real ssh
# runner). Tests replace it with an adapter on a fake runner; nothing else
# should.
rhosp_adapter_factory: Callable[[Config], PlatformAdapter] = rhosp.RhospAdapter


def _default_rhoso_adapter(cfg: Config) -> rhoso.RhosoAdapter:
    """Real ``oc`` and ssh runners; the config gives the EDPM nodes for ``node``."""
    return rhoso.RhosoAdapter(config=cfg)


# Dependency injection point: Config -> RHOSO adapter (default: real oc
# runner). Tests replace it with an adapter on a fake runner; nothing else
# should.
rhoso_adapter_factory: Callable[[Config], rhoso.RhosoAdapter] = _default_rhoso_adapter

# Dependency injection point: Config -> Detection (default: the local
# /etc/rhosp-release marker, then one guarded `oc get` for RHOSO). Tests
# replace it so they never read the host /etc or run oc; nothing else should.
platform_detector: Callable[[Config], platform_detect.Detection] = platform_detect.detect

# `platform: auto` is only accepted for RHOSP releases with this major version.
SUPPORTED_RHOSP_MAJOR = "17"

# `ostack logs` text output: at most LOG_MAX_LINES log lines (including the
# "earlier lines omitted" marker), then at most LOG_MAX_NODE_LINES lines about
# skipped/failed nodes. Both must be >= 2: the text output keeps
# LOG_MAX_LINES - 1 records next to the "omitted" marker, and _node_lines
# keeps `room - 1` error lines next to the "more nodes failed" line, where
# room >= LOG_MAX_NODE_LINES - 1 (a negative slice would keep the wrong lines).
LOG_MAX_LINES = 40
LOG_MAX_NODE_LINES = 5

# `ostack logs` window when --since is omitted (kept small on purpose, see
# docs/DECISIONS.md). A --req-id search in this implicit window that finds
# nothing says so, so "nothing in the last 1h" is not read as "nothing at all".
DEFAULT_SINCE = "1h"
DEFAULT_WINDOW_NOTE = (
    f"no matching log lines in the last {DEFAULT_SINCE}; use --since to search older logs"
)

# `ostack node` text output: at most NODE_MAX_LINES lines in total, including
# the header line and the "more lines omitted" marker (must be >= 3).
NODE_MAX_LINES = 40

# `ostack cp-health` text output: verdicts, at most CP_MAX_CONTAINER_LINES
# container lines (including the "more nodes" line) and at most CP_MAX_LINES
# lines in total.
CP_OK = "OK"
CP_DEGRADED = "DEGRADED"
CP_UNKNOWN = "UNKNOWN"
CP_MAX_CONTAINER_LINES = 6
CP_MAX_LINES = 40
# Soft length of one list inside a cp-health line (node states, unhealthy
# containers, ...), so several lists fit in one MAX_VALUE_LEN line.
CP_PART_LEN = 50
# Same for a line that holds a single list (unhealthy bundle instances,
# stopped resources, failed actions, fencing).
CP_WIDE_PART_LEN = 240
# RHOSO cp-health: at most this many not-True condition lines per CR
# (including the "... N more conditions" marker, must be >= 2).
CP_MAX_CONDITION_LINES = 3
# Short labels of the RHOSO status kinds in cp-health output.
RHOSO_KIND_LABELS = {CONTROLPLANE_KIND: "controlplane", NODESET_KIND: "nodeset"}
RHOSO_NOT_PARSED = "output not recognized"
RHOSO_GUARD_REFUSED = "ostack cp-health: oc command refused by the read-only guard"
RHOSO_LOGS_GUARD_REFUSED = "ostack logs: oc command refused by the read-only guard"
RHOSO_ALL_PODS_FAILED = "all pods failed"
RHOSO_NODE_NOT_SUPPORTED = "--node is not supported for rhoso"
NODE_RHOSO_NOT_EDPM = "ostack node: " + rhoso.NOT_EDPM_NODE
LOGS_RHOSO_NOT_EDPM = "ostack logs: " + rhoso.NOT_EDPM_NODE
DETECT_GUARD_REFUSED = "platform detection: oc command refused by the read-only guard"
UNDETECTED_PLATFORM = (
    "platform could not be detected; set 'platform: rhosp' or 'platform: rhoso' in config.yaml"
)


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


def _bounded_rows(
    records: Sequence[Mapping[str, Any]], summarize: Callable[[Mapping[str, Any]], Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], bool]:
    """At most ``MAX_LIST_FETCH`` summarized rows and whether more were read."""
    return [summarize(item) for item in records[:MAX_LIST_FETCH]], len(records) > MAX_LIST_FETCH


def _show_bounded_list(
    rows: List[Dict[str, Any]],
    truncated: bool,
    columns: Any,
    empty: str,
    json_key: str,
    json_out: bool,
) -> None:
    """A list cut at ``MAX_LIST_FETCH``.

    Not cut: unchanged output (JSON array). Cut: the text gets the fixed
    :data:`LIST_NOT_READ_LINE`; the JSON becomes
    ``{json_key: [...], "truncated": true, "limit": MAX_LIST_FETCH}``.
    """
    if not truncated:
        _show_list(rows, columns, empty, json_out)
    elif json_out:
        _emit(render_json({json_key: rows, "truncated": True, "limit": MAX_LIST_FETCH}))
    else:
        _emit(render_list(rows, columns, empty=empty) + "\n" + LIST_NOT_READ_LINE)


def _show_record(record: Mapping[str, Any], fields: Any, json_out: bool) -> None:
    _emit(render_json(record) if json_out else render_record(record, fields))


def _info_server(server_id: Optional[str], json_out: bool, all_projects: bool = False) -> None:
    cloud = _open_cloud()
    compute = cloud.compute
    if server_id is None:
        columns = server_fields.ALL_PROJECTS_COLUMNS if all_projects else server_fields.LIST_COLUMNS
        records = compute.servers(all_projects=all_projects, max_items=MAX_LIST_FETCH + 1)
        rows, truncated = _bounded_rows(
            records, lambda item: server_fields.server_summary(item, columns)
        )
        _show_bounded_list(rows, truncated, columns, "(no servers)", "servers", json_out)
        return
    found_id = _found_id(compute.find_server(server_id), "server")
    record = compute.get_server(found_id)
    detail = _server_names(cloud, record, server_fields.server_detail(record))
    _show_record(detail, server_fields.DETAIL_FIELDS, json_out)


def _is_lookup_id(value: str) -> bool:
    """IDs taken from an API record get the same checks as operator IDs."""
    try:
        validate_id(value)
    except ValueError:
        return False
    return True


def _server_names(
    cloud: ReadOnlyCloud, record: Mapping[str, Any], detail: Dict[str, Any]
) -> Dict[str, Any]:
    """Insert flavor, image, attached volume and project names (detail view only).

    At most one flavor, one image and one project lookup. Failed lookups keep
    the ID (``project_name`` stays empty); ``ReadOnlyViolation`` propagates.
    """
    flavor_names: Dict[str, str] = {}
    flavor_id = server_fields.flavor_lookup_id(record)
    if flavor_id is not None:
        flavors = name_lookup.NameResolver(cloud.compute.get_flavor, limit=1, accept=_is_lookup_id)
        flavor_names = flavors.names([flavor_id])
    image_names: Dict[str, str] = {}
    image_id = server_fields.image_lookup_id(record)
    if image_id is not None:
        images = name_lookup.NameResolver(cloud.image.get_image, limit=1, accept=_is_lookup_id)
        image_names = images.names([image_id])
    volume_names: Dict[str, str] = {}
    if detail.get("volumes"):
        volumes = name_lookup.NameResolver(
            cloud.block_storage.get_volume,
            limit=name_lookup.MAX_VOLUME_LOOKUPS,
            accept=_is_lookup_id,
        )
        volume_names = volumes.names(detail["volumes"])
    return server_fields.with_names(
        detail,
        flavor_names,
        volume_names,
        image_names=image_names,
        project_name=_project_name(cloud, detail.get("project_id")),
    )


def _project_name(cloud: ReadOnlyCloud, project_id: Any) -> Optional[str]:
    """Cleaned name of ``project_id`` (one lookup), or ``None``."""
    if not isinstance(project_id, str) or not project_id:
        return None
    projects = name_lookup.NameResolver(cloud.identity.get_project, limit=1, accept=_is_lookup_id)
    return projects.name(project_id)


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
        if not rows and json_out:
            # An empty list may be policy filtering, not "no agents" (I-5).
            _emit(render_json({"agents": [], "note": agent_fields.EMPTY_NOTE}))
            return
        _show_list(rows, agent_fields.LIST_COLUMNS, f"({agent_fields.EMPTY_NOTE})", json_out)
        return
    detail = agent_fields.agent_detail(network.get_agent(agent_id))
    _show_record(detail, agent_fields.DETAIL_FIELDS, json_out)


def _info_port(port_id: Optional[str], json_out: bool, all_projects: bool = False) -> None:
    cloud = _open_cloud()
    network = cloud.network
    if port_id is None:
        if all_projects:
            columns = port_fields.ALL_PROJECTS_COLUMNS
            records = network.ports(max_items=MAX_LIST_FETCH + 1)
        else:
            # Filter explicitly: an admin credential would otherwise list the
            # ports of every project without --all-projects.
            columns = port_fields.LIST_COLUMNS
            project_id = _current_project_id(cloud, MISSING_PROJECT_PORTS)
            records = network.ports(project_id=project_id, max_items=MAX_LIST_FETCH + 1)
        rows, truncated = _bounded_rows(
            records, lambda item: port_fields.port_summary(item, columns)
        )
        _show_bounded_list(rows, truncated, columns, "(no ports)", "ports", json_out)
        return
    found_id = _found_id(network.find_port(port_id), "port")
    detail = port_fields.port_detail(network.get_port(found_id))
    _show_record(detail, port_fields.DETAIL_FIELDS, json_out)


def _info_volume(volume_id: Optional[str], json_out: bool, all_projects: bool = False) -> None:
    cloud = _open_cloud()
    block_storage = cloud.block_storage
    if volume_id is None:
        columns = volume_fields.ALL_PROJECTS_COLUMNS if all_projects else volume_fields.LIST_COLUMNS
        records = block_storage.volumes(all_projects=all_projects, max_items=MAX_LIST_FETCH + 1)
        rows, truncated = _bounded_rows(
            records, lambda item: volume_fields.volume_summary(item, columns)
        )
        _show_bounded_list(rows, truncated, columns, "(no volumes)", "volumes", json_out)
        return
    found_id = _found_id(block_storage.find_volume(volume_id), "volume")
    record = block_storage.get_volume(found_id)
    detail = _volume_names(cloud, record, volume_fields.volume_detail(record))
    _show_record(detail, volume_fields.DETAIL_FIELDS, json_out)


def _volume_names(
    cloud: ReadOnlyCloud, record: Mapping[str, Any], detail: Dict[str, Any]
) -> Dict[str, Any]:
    """Insert attached server and project names (detail view only).

    At most ``MAX_SERVER_LOOKUPS`` server lookups (one per distinct server)
    and one project lookup. Failed lookups keep the ID (``project_name``
    stays empty); ``ReadOnlyViolation`` propagates.
    """
    server_ids = volume_fields.attached_server_ids(record)
    server_names: Dict[str, str] = {}
    if server_ids:
        servers = name_lookup.NameResolver(
            cloud.compute.get_server,
            limit=name_lookup.MAX_SERVER_LOOKUPS,
            accept=_is_lookup_id,
        )
        server_names = servers.names(server_ids)
    return volume_fields.with_names(
        detail,
        server_ids,
        server_names,
        project_name=_project_name(cloud, detail.get("project_id")),
    )


def _flavor_extra_specs(
    compute: Any, flavor_id: str, record: Mapping[str, Any]
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Extra specs of a flavor, or ``(None, error)`` when they cannot be read.

    A failure here (e.g. 403 from the extra specs policy) must not hide the
    flavor itself.
    """
    inline = flavor_fields.inline_extra_specs(record)
    if inline is not None:
        return inline, None
    try:
        return compute.get_flavor_extra_specs(flavor_id), None
    except ApiError as exc:
        return None, flavor_fields.short_error(str(exc))


def _info_flavor(flavor_id: Optional[str], json_out: bool) -> None:
    compute = _open_cloud().compute
    if flavor_id is None:
        rows = [flavor_fields.flavor_summary(item) for item in compute.flavors()]
        _show_list(rows, flavor_fields.LIST_COLUMNS, "(no flavors)", json_out)
        return
    found_id = _found_id(compute.find_flavor(flavor_id), "flavor")
    record = compute.get_flavor(found_id)
    detail = flavor_fields.flavor_detail(record)
    specs, error = _flavor_extra_specs(compute, found_id, record)
    if json_out:
        data: Dict[str, Any] = dict(detail)
        if specs is None:
            data["extra_specs"] = None
            data["extra_specs_error"] = error
        else:
            items, omitted = flavor_fields.extra_spec_items(specs)
            data["extra_specs"] = dict(items)
            data["extra_specs_omitted"] = omitted
        _emit(render_json(data))
        return
    lines = [render_record(detail, flavor_fields.DETAIL_FIELDS)]
    if specs is None:
        lines.append(flavor_fields.unavailable_line(error or "unknown error"))
    else:
        lines.extend(flavor_fields.extra_spec_lines(specs))
    _emit(redact_text("\n".join(lines)))


def _current_project_id(cloud: ReadOnlyCloud, missing_message: str) -> str:
    """Validated ID of the project the connection is scoped to; fails with
    ``missing_message`` (fixed text) when it is not known."""
    current = cloud.current_project_id()
    if not current:
        _fail(missing_message)
    try:
        return validate_id(current)
    except ValueError:
        _fail("current project ID from the connection is not a valid ID")


def _quota_project_id(cloud: ReadOnlyCloud, project_id: Optional[str]) -> str:
    if project_id is not None:
        return project_id
    return _current_project_id(cloud, "current project ID is not available; pass PROJECT_ID")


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


NOT_APP_CREDENTIAL_MESSAGE = "the current cloud credential is not an application credential"


def _current_credential_ids(cloud: ReadOnlyCloud) -> Tuple[str, str]:
    user_id, credential_id = cloud.current_application_credential()
    if not credential_id:
        _fail(NOT_APP_CREDENTIAL_MESSAGE)
    if not user_id:
        _fail("current user ID is not available from the connection")
    try:
        return validate_id(user_id), validate_id(credential_id)
    except ValueError:
        _fail("current credential IDs from the connection are not valid IDs")


def _info_credential(resource_id: Optional[str], json_out: bool) -> None:
    if resource_id is not None:
        _fail("info credential takes no ID; it shows the credential of the configured cloud")
    cloud = _open_cloud()
    user_id, credential_id = _current_credential_ids(cloud)
    record = cloud.identity.get_application_credential(user_id, credential_id)
    # Role names of the same token (no extra API call); only their class is shown.
    role_names = cloud.current_role_names()
    view = credential_fields.credential_view(record, credential_now_fn, role_names)
    if json_out:
        _emit(render_json({key: view[key] for key in credential_fields.JSON_FIELDS}))
    else:
        _show_record(view, credential_fields.FIELDS, json_out=False)


# Handlers of ALL_PROJECTS_RESOURCES also take the keyword ``all_projects``.
_INFO_HANDLERS: Dict[str, Callable[..., None]] = {
    "server": _info_server,
    "hypervisor": _info_hypervisor,
    "service": _info_service,
    "agent": _info_agent,
    "port": _info_port,
    "volume": _info_volume,
    "flavor": _info_flavor,
    "quota": _info_quota,
    "credential": _info_credential,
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
    """Show the platform: from config.yaml, else detected.

    RHOSP from the local marker /etc/rhosp-release; without it, RHOSO from
    one read-only `oc get openstackcontrolplane` (only when oc is on PATH).
    Exit code 1 when the platform is unknown.
    """
    try:
        found = platform_detector(load_config())
    except ConfigError as exc:
        _fail(str(exc))
    _emit(render_json(_detect_json(found)) if json_out else _detect_text(found))
    if found.platform == platform_detect.UNKNOWN:
        _fail(
            "platform could not be detected; set 'platform' (rhosp, rhoso or kolla) in config.yaml"
        )


def _detect_text(found: platform_detect.Detection) -> str:
    parts = [f"platform: {found.platform}", f"source: {found.source}"]
    if found.version is not None:
        parts.append(f"version: {found.version}")
    lines = [" | ".join(parts)]
    if found.evidence:
        lines.append("evidence: " + ", ".join(found.evidence))
    return redact_text("\n".join(lines))


def _detect_json(found: platform_detect.Detection) -> Dict[str, Any]:
    return {
        "platform": found.platform,
        "source": found.source,
        "version": found.version,
        "evidence": list(found.evidence),
    }


@app.command()
def info(
    resource: str = typer.Argument(..., help="Resource type: " + ", ".join(INFO_RESOURCES) + "."),
    resource_id: Optional[str] = typer.Argument(
        None,
        metavar="[ID]",
        help=(
            "Resource ID. For quota: a project ID (default: current project); "
            "the project is not verified, an unknown ID shows default quotas. "
            "credential takes no ID: it shows id, name, expiry, role class "
            "(admin, member, reader or unknown) and the number of access rules "
            "of the application credential the configured cloud uses."
        ),
    ),
    json_out: bool = JsonOpt,
    all_projects: bool = typer.Option(
        False,
        "--all-projects",
        help=(
            "server, volume and port lists only (no ID): list every project and add a "
            "project_id column; needs a credential whose policy allows it (a reader "
            "usually gets 403). Without it the port list is filtered to the current "
            f"project. Lists read at most {MAX_LIST_FETCH} items; when more exist the "
            "text ends with '... more items not read (limit N)' and the JSON becomes "
            '{"<resource>s": [...], "truncated": true, "limit": N}.'
        ),
    ),
) -> None:
    """Show read-only information about an OpenStack resource."""
    if resource not in INFO_RESOURCES:
        _fail("unknown resource; choose one of: " + ", ".join(INFO_RESOURCES))
    if resource_id is not None:
        try:
            validate_id(resource_id)
        except ValueError as exc:
            _fail(str(exc))
    if all_projects and (resource not in ALL_PROJECTS_RESOURCES or resource_id is not None):
        _fail(ALL_PROJECTS_USAGE)
    handler = _INFO_HANDLERS.get(resource)
    if handler is None:
        _not_implemented(f"info {resource}")
    try:
        if resource in ALL_PROJECTS_RESOURCES:
            handler(resource_id, json_out, all_projects=all_projects)
        else:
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
        help=(
            "Service name; the list differs per platform. RHOSP: "
            + ", ".join(rhosp.SERVICES)
            + " (no --req-id for "
            + ", ".join(rhosp.NO_REQ_ID_SERVICES)
            + ": their logs have no request ids; files under /var/log/containers: "
            + "libvirt/virtqemud.log, openvswitch/ovn-controller.log,"
            + " neutron/ovn-metadata-agent.log)"
            + ". RHOSO (platform: rhoso): control plane pods: "
            + ", ".join(LOG_SOURCES)
            + "; EDPM nodes (config role edpm, over ssh): "
            + ", ".join(rhoso.EDPM_LOG_SERVICES)
            + "."
        ),
    ),
    req_id: Optional[str] = typer.Option(
        None, "--req-id", help="Only lines of this request, exactly req-<uuid>."
    ),
    since: Optional[str] = typer.Option(
        None,
        "--since",
        help=(
            "Time window <n>(s|m|h|d) with n in 1..9999, at most 30d, e.g. 30m, 1h, 2d."
            f" Default: {DEFAULT_SINCE}."
        ),
    ),
    node: Optional[str] = typer.Option(
        None,
        "--node",
        help=(
            "Restrict to one node name from config (default: all nodes)."
            " RHOSO: only for EDPM services, on a node with role edpm."
        ),
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Search normalized service logs.

    RHOSP: over ssh through the node wrapper. RHOSO (platform: rhoso, or auto
    with RHOSO detected): a read-only "oc get pods" and "oc logs" per service
    pod in the openstack namespace; the node column holds the pod name.
    RHOSO EDPM services (nova-compute): over ssh through the node wrapper on
    the config nodes with role "edpm" only.

    Output lines: timestamp | node | service | level | message (UTC, oldest
    first, secrets redacted). Text output keeps the newest lines.
    """
    rhoso_mode = False
    try:
        # Validate every argument before any ssh, oc or adapter work.
        valid_req_id = None if req_id is None else validate_req_id(req_id)
        if valid_req_id is not None and service in rhosp.NO_REQ_ID_SERVICES:
            raise ValueError(rhosp.NO_REQ_ID_MESSAGE)
        window = parse_since(DEFAULT_SINCE if since is None else since)
        cfg = load_config()
        platform = _resolve_platform(cfg, "logs")
        if platform == "rhoso" and service in rhoso.EDPM_LOG_SERVICES:
            # EDPM nodes over ssh: node-style errors and markers, like RHOSP.
            result = _fetch_logs_edpm(cfg, service, window, valid_req_id, node)
        elif platform == "rhoso":
            rhoso_mode = True
            result = _fetch_logs_rhoso(cfg, service, window, valid_req_id, node)
        else:
            if service not in rhosp.SERVICES:
                raise ValueError("unknown service; expected one of: " + ", ".join(rhosp.SERVICES))
            adapter = _rhosp_adapter(cfg, node)
            result = adapter.fetch_logs(service, since=window, req_id=valid_req_id, node=node)
    except PlatformError as exc:
        if rhoso_mode:
            _fail_nodes(str(exc), exc.errors, all_failed=RHOSO_ALL_PODS_FAILED, unit="pods")
        _fail_nodes(str(exc), exc.errors)
    except ReadOnlyViolation as exc:
        # RHOSO: never echo the refused oc argv.
        _fail(RHOSO_LOGS_GUARD_REFUSED if rhoso_mode else str(exc))
    except (ConfigError, ValueError) as exc:
        _fail(str(exc))
    # Only a req-id search in the implicit window gets the note: an empty
    # result there means "not searched further back", not "never happened".
    note = None
    if since is None and valid_req_id is not None and not result.records:
        note = DEFAULT_WINDOW_NOTE
    unit = "pods" if rhoso_mode else "nodes"
    _emit(render_json(_logs_json(result, note)) if json_out else _logs_text(result, note, unit))


def _fetch_logs_rhoso(
    cfg: Config,
    service: str,
    window: datetime.timedelta,
    req_id: Optional[str],
    node: Optional[str],
) -> LogResult:
    """``ostack logs`` for RHOSO: pod logs via ``oc`` (no ssh, no nodes needed).

    Service and ``--node`` are checked before the adapter is built (input
    never echoed).
    """
    if service not in LOG_SOURCES:
        raise ValueError(
            "unknown service for rhoso; expected one of: "
            + ", ".join(list(LOG_SOURCES) + list(rhoso.EDPM_LOG_SERVICES))
        )
    if node is not None:
        raise ValueError(RHOSO_NODE_NOT_SUPPORTED)
    return rhoso_adapter_factory(cfg).fetch_logs(service, since=window, req_id=req_id, node=None)


def _fetch_logs_edpm(
    cfg: Config,
    service: str,
    window: datetime.timedelta,
    req_id: Optional[str],
    node: Optional[str],
) -> LogResult:
    """``ostack logs`` for an RHOSO EDPM service: ssh to config nodes with role "edpm".

    ``--node`` must name an EDPM node; without it at least one EDPM node must
    be configured (both checked before the adapter is built, names not
    echoed). The adapter then reads that node or every EDPM node.
    """
    if node is not None:
        _require_edpm_node(cfg, node, LOGS_RHOSO_NOT_EDPM)
    elif not any(rhoso.EDPM_ROLE in n.roles for n in cfg.nodes):
        raise ConfigError(rhoso.NO_EDPM_NODES + "; add them to config.yaml")
    return rhoso_adapter_factory(cfg).fetch_logs(service, since=window, req_id=req_id, node=node)


def _rhosp_adapter(cfg: Config, node: Optional[str]) -> PlatformAdapter:
    """RHOSP adapter after nodes and ``node`` checks (names not echoed).

    The caller has already resolved the platform to RHOSP (_resolve_platform).
    """
    if not cfg.nodes:
        raise ConfigError("no nodes configured; add nodes to config.yaml")
    if node is not None:
        cfg.get_node(node)  # ConfigError for an unknown node (name not echoed)
    return rhosp_adapter_factory(cfg)


def _resolve_platform(cfg: Config, command: str) -> str:
    """Return "rhosp" or "rhoso" for ``cfg``; ConfigError for anything else.

    An explicit platform is used as is (no detection). `platform: auto` calls
    the detector exactly once: RHOSO (any version) is accepted, RHOSP only
    with major version SUPPORTED_RHOSP_MAJOR.
    """
    if cfg.platform in ("rhosp", "rhoso"):
        return cfg.platform
    if cfg.platform != "auto":
        raise ConfigError(f"ostack {command}: platform not supported yet (only rhosp, rhoso)")
    try:
        found = platform_detector(cfg)
    except ReadOnlyViolation:
        # Fixed message: the refused probe argv is never echoed.
        raise ConfigError(f"ostack {command}: {DETECT_GUARD_REFUSED}") from None
    if found.platform == platform_detect.UNKNOWN:
        raise ConfigError(UNDETECTED_PLATFORM)
    if found.platform == "rhoso":
        return "rhoso"
    if found.platform != "rhosp":
        raise ConfigError(f"ostack {command}: platform not supported yet (only rhosp, rhoso)")
    if platform_detect.major_version(found.version) != SUPPORTED_RHOSP_MAJOR:
        raise ConfigError(
            f"ostack {command}: detected RHOSP release is not supported "
            f"(only {SUPPORTED_RHOSP_MAJOR}.x); set 'platform: rhosp' in config.yaml to override"
        )
    return "rhosp"


def _node_lines(
    skipped: Sequence[str],
    errors: Sequence[NodeError],
    overflow: str = "more nodes failed",
) -> List[str]:
    """Short, redacted lines about skipped and failed nodes (bounded count).

    Errors beyond the limit become one ``error: N <overflow>`` line.
    """
    lines: List[str] = []
    if skipped:
        lines.append("skipped (no log): " + ", ".join(skipped))
    room = LOG_MAX_NODE_LINES - len(lines)
    shown = errors if len(errors) <= room else errors[: room - 1]
    lines.extend(f"error: {e.node}: {e.message}" for e in shown)
    if len(shown) < len(errors):
        lines.append(f"error: {len(errors) - len(shown)} {overflow}")
    return [redact_text(truncate(one_line(line), MAX_VALUE_LEN)) for line in lines]


def _fail_nodes(
    summary: str,
    errors: Sequence[NodeError],
    all_failed: str = "all nodes failed",
    unit: str = "nodes",
) -> NoReturn:
    """Exit 1; with per-target ``errors`` the summary is ``all_failed``.

    ``unit`` names the targets in the overflow line (``nodes``, ``pods``).
    """
    if errors:
        summary = all_failed
    lines = [f"ostack: {redact_text(one_line(summary))}"] + _node_lines(
        (), errors, f"more {unit} failed"
    )
    typer.echo("\n".join(lines), err=True, color=False)
    raise typer.Exit(code=ERROR_EXIT)


def _logs_text(result: LogResult, note: Optional[str] = None, unit: str = "nodes") -> str:
    """Text output; ``note`` replaces the generic empty-result line.

    ``unit`` names the log sources in the error overflow line (``nodes``, ``pods``).
    """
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
        lines = [f"({note or 'no matching log lines'})"]
    lines.extend(_node_lines(result.skipped, result.errors, f"more {unit} failed"))
    return redact_text("\n".join(lines))


def _logs_json(result: LogResult, note: Optional[str] = None) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "records": [record_to_dict(record) for record in result.records],
        "skipped": list(result.skipped),
        "errors": [{"node": e.node, "message": e.message} for e in result.errors],
    }
    if note is not None:
        data["note"] = note
    return data


@app.command("cp-health")
def cp_health(
    node: Optional[str] = typer.Option(
        None,
        "--node",
        help="Check only this node from config (default: every node with role 'controller').",
    ),
    json_out: bool = JsonOpt,
) -> None:
    """Summarize control plane health (RHOSP: pacemaker + containers; RHOSO: CR status).

    The first line is the verdict: "overall: OK|DEGRADED|UNKNOWN". UNKNOWN
    means no usable pacemaker view. Then pacemaker quorum/DC/maintenance,
    node states, key bundles (galera, rabbitmq, ...), containers per
    controller and per-node errors. Without a quorate controller, crm_mon is
    asked on every controller in turn (one ssh call each). Without --node,
    fewer pacemaker online nodes than configured controllers is DEGRADED.
    RHOSO (platform: rhoso, or auto with RHOSO detected): Ready conditions of
    the OpenStackControlPlane and
    OpenStackDataPlaneNodeSet CRs via a read-only "oc get"; --node is not
    supported.
    """
    try:
        cfg = load_config()
        platform = _resolve_platform(cfg, "cp-health")
    except (ConfigError, ValueError) as exc:
        _fail(str(exc))
    if platform == "rhoso":
        _cp_health_rhoso(cfg, node, json_out)
        return
    try:
        adapter = _rhosp_adapter(cfg, node)
        result = adapter.cp_health(node)
    except PlatformError as exc:
        _fail_nodes(str(exc), exc.errors)
    except (ConfigError, ValueError, ReadOnlyViolation) as exc:
        _fail(str(exc))
    targets = _cp_targets(cfg, node)
    # The controller count check only makes sense for the whole cluster.
    count = _ControllerCount(len(targets), _pcmk_online(result), node is None)
    verdict = _cp_verdict(result, targets, count)
    _emit(
        render_json(_cp_json(result, verdict, count))
        if json_out
        else _cp_text(result, verdict, count)
    )
    if verdict == CP_UNKNOWN and not result.containers_by_node:
        raise typer.Exit(code=ERROR_EXIT)


def _cp_targets(cfg: Config, node: Optional[str]) -> Tuple[str, ...]:
    """Names of the nodes the adapter was asked to check."""
    if node is not None:
        return (node,)
    return tuple(n.name for n in cfg.nodes if rhosp.CONTROLLER_ROLE in n.roles)


class _ControllerCount(NamedTuple):
    """Configured controllers vs pacemaker online nodes (``None``: no view).

    Count based only: crm_mon node names may differ from ssh aliases.
    """

    configured: int
    online: Optional[int]
    checked: bool

    @property
    def short(self) -> bool:
        return self.checked and self.online is not None and self.online < self.configured


def _pcmk_online(result: CpHealthResult) -> Optional[int]:
    pcmk = result.pacemaker
    if pcmk is None or not pcmk.parsed:
        return None
    return len(pcmk.online.items) + pcmk.online.omitted


def _pacemaker_ok(pcmk: PacemakerStatus) -> bool:
    key_bundles = [b for b in pcmk.bundles if b.name in KEY_BUNDLES]
    return (
        not pcmk.truncated
        and pcmk.quorum is True
        and bool(pcmk.online.items)
        and not pcmk.maintenance_mode
        and not pcmk.offline.items
        and not pcmk.standby.items
        and not pcmk.other.items
        and not pcmk.missing_bundles
        and all(b.healthy == b.total for b in pcmk.bundles)
        and pcmk.bundles_omitted_unhealthy == 0
        and all(b.total > 0 for b in key_bundles)
        and not pcmk.stopped_resources.items
        and not pcmk.failed_actions.items
        and not pcmk.failed_fencing.items
    )


def _containers_ok(status: ContainerStatus, pcmk: Optional[PacemakerStatus]) -> bool:
    # A controller without any container is not a healthy control plane node.
    # Leftover bundle replica containers only pass when pacemaker explains them.
    return (
        status.total > 0
        and leftovers_explained(status, pcmk)
        and not (
            status.truncated
            or status.unhealthy.items
            or status.exited_nonzero.items
            or status.other.items
            or status.starting.items
            or status.starting.omitted
            or status.malformed
        )
    )


def _cp_verdict(result: CpHealthResult, targets: Sequence[str], count: _ControllerCount) -> str:
    """OK only if every check passed on every target; UNKNOWN without pacemaker view."""
    pcmk = result.pacemaker
    if pcmk is None or not pcmk.parsed:
        return CP_UNKNOWN
    containers = dict(result.containers_by_node)
    ok = (
        _pacemaker_ok(pcmk)
        and not result.errors
        and bool(targets)
        and not count.short
        and all(name in containers and _containers_ok(containers[name], pcmk) for name in targets)
    )
    return CP_OK if ok else CP_DEGRADED


def _capped_text(capped: Capped, sep: str = ",", limit: int = CP_PART_LEN) -> str:
    """Items joined by ``sep`` within about ``limit`` characters.

    Items that do not fit are counted into the ``(+N more)`` suffix instead
    of being cut by the final line truncation, so the count stays visible.
    """
    if not capped.items and not capped.omitted:
        return EMPTY
    shown: List[str] = []
    used = 0
    for item in capped.items:
        # Redact before any cut so a secret cannot be split out of reach.
        item = redact_text(one_line(item))
        cost = len(item) + (len(sep) if shown else 0)
        if shown and used + cost > limit:
            break
        shown.append(truncate(item, limit) if not shown else item)
        used += cost
    hidden = capped.omitted + len(capped.items) - len(shown)
    text = sep.join(shown)
    if hidden:
        text = f"{text} (+{hidden} more)".strip()
    return text


def _yes_no(value: Optional[bool]) -> str:
    if value is None:
        return "unknown"
    return "yes" if value else "no"


def _pacemaker_lines(result: CpHealthResult) -> List[str]:
    pcmk = result.pacemaker
    if pcmk is None:
        return ["pacemaker: unavailable"]
    source = f"pacemaker (from {result.pacemaker_node or EMPTY})"
    if not pcmk.parsed:
        return [f"{source}: unrecognized output"]
    lines = [
        f"{source}: quorum {_yes_no(pcmk.quorum)} | dc {pcmk.dc or EMPTY}"
        f" | maintenance {_yes_no(pcmk.maintenance_mode)}"
        + (" | output truncated" if pcmk.truncated else ""),
        f"nodes: online {_capped_text(pcmk.online)} | offline {_capped_text(pcmk.offline)}"
        f" | standby {_capped_text(pcmk.standby)} | other {_capped_text(pcmk.other)}",
    ]
    for bundle in pcmk.bundles:
        line = f"{bundle.name}: {bundle.healthy}/{bundle.total} healthy"
        if bundle.unhealthy.items or bundle.unhealthy.omitted:
            line += " | unhealthy: " + _capped_text(bundle.unhealthy, "; ", CP_WIDE_PART_LEN)
        lines.append(line)
    if pcmk.bundles_omitted:
        lines.append(
            f"bundles: {pcmk.bundles_omitted} more not shown"
            f" ({pcmk.bundles_omitted_unhealthy} unhealthy)"
        )
    if pcmk.missing_bundles:
        lines.append("missing bundles: " + ", ".join(pcmk.missing_bundles))
    if pcmk.stopped_resources.items or pcmk.stopped_resources.omitted:
        lines.append("stopped: " + _capped_text(pcmk.stopped_resources, "; ", CP_WIDE_PART_LEN))
    if pcmk.failed_actions.items or pcmk.failed_actions.omitted:
        lines.append("failed actions: " + _capped_text(pcmk.failed_actions, "; ", CP_WIDE_PART_LEN))
    if pcmk.failed_fencing.items or pcmk.failed_fencing.omitted:
        lines.append("fencing: " + _capped_text(pcmk.failed_fencing, "; ", CP_WIDE_PART_LEN))
    return lines


def _container_line(name: str, status: ContainerStatus) -> str:
    parts = [f"containers {name}: running {status.running}/{status.total}"]
    for label, capped in (
        ("unhealthy", status.unhealthy),
        ("exited", status.exited_nonzero),
        ("other", status.other),
        ("starting", status.starting),
        ("leftover", status.bundle_leftover),
    ):
        if capped.items or capped.omitted:
            sep = "; " if label == "other" else ","
            parts.append(f"{label} {_capped_text(capped, sep=sep)}")
    if status.total == 0:
        parts.append("no containers")
    if status.truncated:
        parts.append("output truncated")
    if status.malformed:
        parts.append(f"malformed {status.malformed}")
    return " | ".join(parts)


def _cp_text(result: CpHealthResult, verdict: str, count: _ControllerCount) -> str:
    lines = [f"overall: {verdict}"] + _pacemaker_lines(result)
    if count.short:
        # Right after the node states line (count.short implies a parsed view).
        lines.insert(3, f"controllers: {count.online} online < {count.configured} configured")
    containers = list(result.containers_by_node)
    if len(containers) > CP_MAX_CONTAINER_LINES:
        keep = CP_MAX_CONTAINER_LINES - 1
        hidden = len(containers) - keep
        lines.extend(_container_line(name, status) for name, status in containers[:keep])
        lines.append(f"containers: {hidden} more nodes not shown")
    else:
        lines.extend(_container_line(name, status) for name, status in containers)
    safe = [redact_text(truncate(one_line(line), MAX_VALUE_LEN)) for line in lines]
    # Error lines are already bounded, cleaned and redacted by _node_lines.
    safe.extend(_node_lines((), result.errors, overflow="more errors"))
    if len(safe) > CP_MAX_LINES:
        keep = CP_MAX_LINES - 1
        safe = safe[:keep] + [f"... {len(safe) - keep} more"]
    return redact_text("\n".join(safe))


def _capped_json(capped: Capped) -> Dict[str, Any]:
    return {"items": list(capped.items), "omitted": capped.omitted}


def _pacemaker_json(pcmk: PacemakerStatus) -> Dict[str, Any]:
    return {
        "parsed": pcmk.parsed,
        "quorum": pcmk.quorum,
        "dc": pcmk.dc,
        "maintenance_mode": pcmk.maintenance_mode,
        "online": _capped_json(pcmk.online),
        "offline": _capped_json(pcmk.offline),
        "standby": _capped_json(pcmk.standby),
        "other": _capped_json(pcmk.other),
        "bundles": [
            {
                "name": b.name,
                "total": b.total,
                "healthy": b.healthy,
                "unhealthy": _capped_json(b.unhealthy),
            }
            for b in pcmk.bundles
        ],
        "bundles_omitted": pcmk.bundles_omitted,
        "bundles_omitted_unhealthy": pcmk.bundles_omitted_unhealthy,
        "missing_bundles": list(pcmk.missing_bundles),
        "stopped_resources": _capped_json(pcmk.stopped_resources),
        "failed_actions": _capped_json(pcmk.failed_actions),
        "failed_fencing": _capped_json(pcmk.failed_fencing),
        "truncated": pcmk.truncated,
    }


def _cp_json(result: CpHealthResult, verdict: str, count: _ControllerCount) -> Dict[str, Any]:
    return {
        "overall": verdict,
        "controllers": {"configured": count.configured, "online": count.online},
        "pacemaker_node": result.pacemaker_node,
        "pacemaker": None if result.pacemaker is None else _pacemaker_json(result.pacemaker),
        "containers": [
            {
                "node": name,
                "total": status.total,
                "running": status.running,
                "unhealthy": _capped_json(status.unhealthy),
                "exited_nonzero": _capped_json(status.exited_nonzero),
                "other": _capped_json(status.other),
                "starting": _capped_json(status.starting),
                "bundle_leftover": _capped_json(status.bundle_leftover),
                "malformed": status.malformed,
                "truncated": status.truncated,
            }
            for name, status in result.containers_by_node
        ],
        "errors": [{"node": e.node, "message": e.message} for e in result.errors],
    }


def _cp_health_rhoso(cfg: Config, node: Optional[str], json_out: bool) -> None:
    """``ostack cp-health`` for RHOSO: CR status only (no ssh, no nodes)."""
    if node is not None:
        _fail(RHOSO_NODE_NOT_SUPPORTED)
    try:
        status = rhoso_adapter_factory(cfg).cr_status()
    except PlatformError as exc:
        _fail_nodes(str(exc), exc.errors)
    except ReadOnlyViolation:
        # Never echo the refused argv.
        _fail(RHOSO_GUARD_REFUSED)
    reports = ((CONTROLPLANE_KIND, status.controlplane), (NODESET_KIND, status.nodesets))
    errors = list(status.errors)
    errors.extend(
        NodeError(kind, RHOSO_NOT_PARSED)
        for kind, report in reports
        if report is not None and not report.parsed
    )
    verdict = _rhoso_verdict(status.controlplane, status.nodesets, errors)
    _emit(
        render_json(_rhoso_json(status.controlplane, status.nodesets, errors, verdict))
        if json_out
        else _rhoso_text(reports, errors, verdict)
    )
    if not any(report is not None and report.parsed for _, report in reports):
        # Nothing usable was read (every kind failed or was not recognized).
        raise typer.Exit(code=ERROR_EXIT)


def _rhoso_verdict(
    controlplane: Optional[CrReport],
    nodesets: Optional[CrReport],
    errors: Sequence[NodeError],
) -> str:
    """Fail closed: DEGRADED wins, OK only when both kinds are OK without errors."""
    verdicts = [CP_UNKNOWN if r is None else cr_verdict(r) for r in (controlplane, nodesets)]
    if CP_DEGRADED in verdicts:
        return CP_DEGRADED
    if (
        all(v == CP_OK for v in verdicts)
        and not errors
        and controlplane is not None
        and bool(controlplane.items)
    ):
        return CP_OK
    return CP_UNKNOWN


def _cr_flag(value: Optional[bool]) -> str:
    if value is None:
        return "?"
    return "yes" if value else "no"


def _cr_lines(label: str, cr: CrStatus) -> List[str]:
    line = (
        f"{label} {cr.name} | ready: {_cr_flag(cr.ready)}"
        f" | version: {cr.deployed_version or EMPTY}"
        f" | deployed: {EMPTY if cr.deployed is None else _cr_flag(cr.deployed)}"
    )
    if cr.stale:
        line += " | stale"
    lines = [line]
    conditions = cr.conditions_not_true
    hidden = cr.conditions_omitted
    if len(conditions) + hidden > CP_MAX_CONDITION_LINES:
        keep = CP_MAX_CONDITION_LINES - 1
        hidden += len(conditions) - keep
        conditions = conditions[:keep]
    lines.extend(f"condition: {c.type}={c.status} {c.reason}: {c.message}" for c in conditions)
    if hidden:
        lines.append(f"condition: ... {hidden} more")
    return lines


def _rhoso_text(
    reports: Sequence[Tuple[str, Optional[CrReport]]],
    errors: Sequence[NodeError],
    verdict: str,
) -> str:
    body = [f"overall: {verdict}"]
    for kind, report in reports:
        if report is None or not report.parsed:
            continue  # explained by an error line
        label = RHOSO_KIND_LABELS[kind]
        if not report.items:
            body.append(f"{label}: none found")
        for cr in report.items:
            body.extend(_cr_lines(label, cr))
        if report.items_omitted:
            body.append(f"{label}: ... {report.items_omitted} more")
    safe = [redact_text(truncate(one_line(line), MAX_VALUE_LEN)) for line in body]
    # Error lines are bounded, cleaned and redacted by _node_lines and always
    # kept; the CR lines give way to them.
    error_lines = _node_lines((), errors, overflow="more errors")
    room = CP_MAX_LINES - len(error_lines)
    if len(safe) > room:
        keep = room - 1
        safe = safe[:keep] + [f"... {len(safe) - keep} more"]
    return redact_text("\n".join(safe + error_lines))


def _cr_json(cr: CrStatus) -> Dict[str, Any]:
    return {
        "name": cr.name,
        "ready": cr.ready,
        "stale": cr.stale,
        "deployed_version": cr.deployed_version,
        "deployed": cr.deployed,
        "conditions_not_true": [
            {
                "type": c.type,
                "status": c.status,
                "reason": c.reason,
                "message": c.message,
                "severity": c.severity,
            }
            for c in cr.conditions_not_true
        ],
        "conditions_omitted": cr.conditions_omitted,
    }


def _cr_report_json(report: Optional[CrReport]) -> Optional[Dict[str, Any]]:
    if report is None:
        return None
    return {
        "verdict": cr_verdict(report),
        "parsed": report.parsed,
        "items": [_cr_json(cr) for cr in report.items],
        "items_omitted": report.items_omitted,
    }


def _rhoso_json(
    controlplane: Optional[CrReport],
    nodesets: Optional[CrReport],
    errors: Sequence[NodeError],
    verdict: str,
) -> Dict[str, Any]:
    return {
        "overall": verdict,
        "platform": "rhoso",
        "controlplane": _cr_report_json(controlplane),
        "nodesets": _cr_report_json(nodesets),
        "errors": [{"kind": e.node, "message": e.message} for e in errors],
    }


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
    """Run a whitelisted read-only check on a node via the node wrapper.

    RHOSP: any node from config. RHOSO: only EDPM data plane nodes (config
    role "edpm"); any other node exits 1.

    Output: a "node: <name> | check: <check>" line, then the check output
    with control characters removed and secrets redacted.
    """
    try:
        # Validate the check before any config, ssh or adapter work.
        if check not in rhosp.NODE_CHECKS:
            raise ValueError("unknown check; expected one of: " + ", ".join(rhosp.NODE_CHECKS))
        cfg = load_config()
        if _resolve_platform(cfg, "node") == "rhoso":
            _require_edpm_node(cfg, node_name)
            result = rhoso_adapter_factory(cfg).node_check(node_name, check)
        else:
            result = _rhosp_adapter(cfg, node_name).node_check(node_name, check)
    except (PlatformError, ConfigError, ValueError, ReadOnlyViolation) as exc:
        _fail(str(exc))
    _emit(render_json(_node_json(result)) if json_out else _node_text(result))


def _require_edpm_node(cfg: Config, node_name: str, refused: str = NODE_RHOSO_NOT_EDPM) -> None:
    """ConfigError unless ``node_name`` is a config node with role "edpm" (not echoed).

    ``refused`` is the message for a known node without that role.
    """
    if not cfg.nodes:
        raise ConfigError("no nodes configured; add nodes to config.yaml")
    if rhoso.EDPM_ROLE not in cfg.get_node(node_name).roles:
        raise ConfigError(refused)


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


# ---------------------------------------------------------------------------
# ostack os (guarded read-only openstack CLI)
# ---------------------------------------------------------------------------


def default_osc_role_check(cfg: Config, clouds: osc.CloudsFiles) -> Tuple[str, ...]:
    """Role names of the reader cloud's token, read through the HTTP guard.

    Used by ``ostack os`` only on the ``openstack_cli`` subprocess path: the
    cloud is loaded only from the files pinned for the child
    (:func:`osc.pin_clouds_files`), the token request goes through the
    guarded session of :func:`pinned_connection_factory`, nothing else is
    requested, and the connection is closed afterwards.
    """
    cloud = ReadOnlyCloud(pinned_connection_factory(cfg, clouds.config, clouds.secure))
    try:
        return cloud.current_role_names()
    finally:
        cloud.close()


# Dependency injection points for `ostack os`: the in-process runner (used
# when openstack_cli is not set) and the role check, subprocess runner and
# binary resolver (used when it is) handed to osc.run_openstack. Tests
# replace them (tests/conftest.py installs ones that fail hard, so no test
# runs a real openstack or opens a real connection); nothing else should.
osc_inprocess_runner: osc.InprocessRunner = osc_inprocess.run_inprocess
osc_role_check: osc.RoleCheck = default_osc_role_check
osc_runner: osc.Runner = osc.run_subprocess
osc_resolve: Callable[[Config], str] = osc.resolve_openstack

# `ostack os` text output: at most OS_MAX_RECORD_LINES `key: value` lines
# for a show result (including the "... N more" marker), at most OS_MAX_ROWS
# lines below the table header for a list result (including the marker).
OS_MAX_RECORD_LINES = 80
OS_MAX_ROWS = 40
# Longest key or column name shown in `ostack os` text output.
OS_MAX_KEY_LEN = 60
OS_JSON_FLAG = "--json"
OS_HELP_FLAGS = ("--help", "-h")
OS_UNEXPECTED_OUTPUT = "unexpected openstack output"
# Fixed line after the table of an `ostack os` list cut at osc.OS_LIST_LIMIT.
OS_LIST_NOT_READ_LINE = (
    f"... more items not read (limit {osc.OS_LIST_LIMIT}); narrow the query "
    "(--limit, --marker, filters) or show one by ID or name"
)
_OS_RAW_ARGS = "ostack_os_raw_args"
# List columns cut at MAX_VALUE_LEN instead of the shorter cell limit, so an
# endpoint URL (scheme, host and port of an API VIP) is shown whole.
OS_FULL_COLUMNS = ("URL", "Endpoints")
# `catalog list` text: interfaces in this order, any other name after them.
_CATALOG_INTERFACES = ("public", "internal", "admin")


class _RawArgsCommand(TyperCommand):
    """Keeps the argv of ``ostack os`` exactly as typed.

    Click would drop a ``--`` and parse ``--help`` itself; here the raw
    tokens are stored for the command (the guard decides about them) and the
    parser sees nothing.
    """

    def parse_args(self, ctx: typer.Context, args: List[str]) -> List[str]:
        ctx.meta[_OS_RAW_ARGS] = list(args)
        return super().parse_args(ctx, [])


def os_commands_help() -> str:
    """Help of ``ostack os``; the command list comes from OPENSTACK_COMMANDS."""
    lines = [
        "Usage: ostack os RESOURCE ACTION [ARGS]... [--json] [--long]",
        "",
        "Run one read-only openstack (python-openstackclient) command with the",
        "reader cloud from config.yaml (cloud, region). The command is checked by",
        "the read-only guard; output is always fetched as JSON and redacted.",
        "--json prints that JSON; otherwise a show result is printed as",
        f"key: value lines (at most {OS_MAX_RECORD_LINES}) and a list result as a table",
        f"(at most {OS_MAX_ROWS} rows). Global options (--os-*, --debug, ...) and",
        "-f/--format are refused. The text of catalog list shows the endpoints of",
        "each service as interface=url pairs.",
        "",
        f"A list returns at most {osc.OS_LIST_LIMIT} items; when more were read, --json",
        f'prints {{"items": [...], "truncated": true, "limit": {osc.OS_LIST_LIMIT}}} and the text',
        f"adds one line. --limit N must be 1..{osc.OS_LIST_LIMIT}; without it, --limit "
        f"{osc.OS_LIST_LIMIT + 1} is added",
        "to: " + ", ".join(" ".join(c) for c in sorted(osc.LIMIT_LIST_COMMANDS)) + ".",
        "Page with --marker <last ID shown>. server list and volume list take",
        "--all-projects (only with a credential that may read all projects).",
        "",
        "By default the command runs in-process with the [osc] extra",
        "(pip install 'ostack-agent[osc]'); the HTTP guard lets only read requests",
        "(GET/HEAD and the token request) reach the API. With openstack_cli set in",
        "config.yaml that binary runs as a child process instead (not covered by",
        "the HTTP guard); it is refused when the token of the reader cloud has the",
        "admin role or its roles cannot be verified (one extra token request).",
        "",
        "Allowed commands (RESOURCE ACTION):",
    ]
    for resource, actions in OPENSTACK_COMMANDS:
        lines.extend(f"  {resource} {action}" for action in actions)
    lines.extend(
        [
            "",
            "A 403 means the cloud policy denies this to the current credential;",
            "it is not retried.",
        ]
    )
    return "\n".join(lines)


def _os_key(key: Any) -> str:
    return truncate(one_line(str(key)), OS_MAX_KEY_LEN) or EMPTY


def _catalog_endpoints(endpoints: Any) -> Optional[str]:
    """``interface=url`` pairs of one ``catalog list`` service, or None.

    None when the value is not a list of mappings with a string
    ``interface`` and ``url`` (the generic table is used then).
    """
    if not isinstance(endpoints, list):
        return None
    pairs = []
    for endpoint in endpoints:
        if not isinstance(endpoint, Mapping):
            return None
        interface, url = endpoint.get("interface"), endpoint.get("url")
        if not isinstance(interface, str) or not isinstance(url, str):
            return None
        pairs.append((interface, url))

    def _rank(pair: Tuple[str, str]) -> Tuple[int, str]:
        name = pair[0]
        if name in _CATALOG_INTERFACES:
            return (_CATALOG_INTERFACES.index(name), "")
        return (len(_CATALOG_INTERFACES), name)

    return " ".join(f"{interface}={url}" for interface, url in sorted(pairs, key=_rank))


def _catalog_rows(data: List[Any]) -> Optional[List[Dict[str, Any]]]:
    """``catalog list`` rows with the endpoints as one ``interface=url`` cell.

    The JSON of ``catalog list`` has one item per service whose
    ``Endpoints`` is a list of ``{id, interface, region, region_id, url}``;
    as a generic cell the URLs would be cut away. None (generic table) for
    any other shape; ``--json`` keeps every field.
    """
    rows = []
    for item in data:
        if not isinstance(item, Mapping):
            return None
        endpoints = _catalog_endpoints(item.get("Endpoints"))
        if endpoints is None:
            return None
        rows.append({"Name": item.get("Name"), "Type": item.get("Type"), "Endpoints": endpoints})
    return rows


def _os_text(data: Any, catalog: bool = False) -> str:
    """Compact text of an ``openstack -f json`` result; ValueError if unexpected.

    ``catalog``: the result of ``catalog list`` (see :func:`_catalog_rows`).
    """
    if isinstance(data, Mapping):
        if not data:
            return "(none)"
        record = {_os_key(key): value for key, value in data.items()}
        return render_record(record, list(record), max_lines=OS_MAX_RECORD_LINES)
    if isinstance(data, list):
        if not data:
            return "(none)"
        if not all(isinstance(item, Mapping) for item in data):
            raise ValueError(OS_UNEXPECTED_OUTPUT)
        flat = _catalog_rows(data) if catalog else None
        if flat is not None:
            data = flat
        rows = [{_os_key(key): value for key, value in item.items()} for item in data]
        columns = list(rows[0])
        if not columns:
            raise ValueError(OS_UNEXPECTED_OUTPUT)
        return render_list(rows, columns, max_lines=OS_MAX_ROWS + 1, full_columns=OS_FULL_COLUMNS)
    raise ValueError(OS_UNEXPECTED_OUTPUT)


def _os_output(data: Any, json_out: bool, catalog: bool = False) -> str:
    """Output of ``ostack os``; a list over ``osc.OS_LIST_LIMIT`` items is cut.

    Not cut: the JSON array or the table, unchanged. Cut (both paths): the
    first ``OS_LIST_LIMIT`` items; ``--json`` prints
    ``{"items": [...], "truncated": true, "limit": OS_LIST_LIMIT}``, the text
    adds :data:`OS_LIST_NOT_READ_LINE` after the table.
    """
    limit = osc.OS_LIST_LIMIT
    if not isinstance(data, list) or len(data) <= limit:
        return render_json(data) if json_out else _os_text(data, catalog)
    items = data[:limit]
    if json_out:
        return render_json({"items": items, "truncated": True, "limit": limit})
    return _os_text(items, catalog) + "\n" + OS_LIST_NOT_READ_LINE


@app.command(
    "os",
    cls=_RawArgsCommand,
    add_help_option=False,
    context_settings={"help_option_names": []},
)
def os_command(ctx: typer.Context) -> None:
    """Run one guarded read-only openstack list/show command (see `ostack os --help`)."""
    raw: List[str] = list(ctx.meta.get(_OS_RAW_ARGS, []))
    if not raw:
        typer.echo(os_commands_help(), color=False)
        raise typer.Exit(code=USAGE_EXIT)
    if any(arg in OS_HELP_FLAGS for arg in raw):
        _emit(os_commands_help())
        raise typer.Exit()
    json_out = OS_JSON_FLAG in raw
    args = [arg for arg in raw if arg != OS_JSON_FLAG]
    try:
        cfg = load_config()
        data = osc.run_openstack(
            cfg,
            args,
            runner=osc_runner,
            resolve=osc_resolve,
            inprocess=osc_inprocess_runner,
            role_check=osc_role_check,
        )
        text = _os_output(data, json_out, catalog=args[:2] == ["catalog", "list"])
    except (ConfigError, ReadOnlyViolation, osc.OscError, ValueError) as exc:
        _fail(str(exc))
    _emit(text)


# ---------------------------------------------------------------------------
# ostack chat / ostack ask (operator launcher)
# ---------------------------------------------------------------------------

# Longest accepted `ostack ask` question, in characters.
MAX_QUESTION_LEN = 8000
USAGE_EXIT = 2
# 128 + SIGINT, the usual shell status for an interrupted command.
INTERRUPTED_EXIT = 130

AllowUserOpt = typer.Option(
    None,
    "--allow-user",
    metavar="NAME",
    help="Lab tests only: allow this exact user name (e.g. stack). Never allows root.",
)


def refuse_nested_session(prog: str) -> None:
    """Exit 1 with one fixed stderr line when running inside an agent session.

    Checked first by every agent entry point (``ostack chat``/``ask`` and
    ``ostack-agent``), before the config is read or anything is started.
    The message never contains the value of the environment variable.
    """
    problem = launcher.nested_session_problem(os.environ)
    if problem is not None:
        typer.echo(f"{prog}: {problem}", err=True, color=False)
        raise typer.Exit(code=ERROR_EXIT)


def _launch_preflight(allow_user: Optional[str]) -> launcher.Preflight:
    """Config + preflight checks; on failure print one line to stderr and exit 1."""
    try:
        cfg = load_config()
        pre = launcher_preflight(cfg.deploy_root, allow_user)
    except (ConfigError, launcher.LaunchError) as exc:
        _fail(str(exc))
    for warning in pre.warnings:
        typer.echo(redact_text(warning), err=True, color=False)
    return pre


def _claude_env() -> Dict[str, str]:
    """Environment for claude; warn (names only) about removed secret variables."""
    dropped = launcher.secret_env_names(os.environ)
    if dropped:
        typer.echo(
            "WARNING: not passing " + ", ".join(dropped) + " to claude; "
            "ostack reads the credential from clouds.yaml (OS_CLOUD)",
            err=True,
            color=False,
        )
    return launcher.launch_env(os.environ)


def question_problem(question: str) -> Optional[str]:
    """Fixed reason why ``question`` is not accepted (never echoes it), or None.

    The rules of ``ostack ask``, shared with ``ostack-agent ask``: not empty
    or blank, at most :data:`MAX_QUESTION_LEN` characters, valid UTF-8.
    """
    if not question.strip():
        return "question is empty"
    if len(question) > MAX_QUESTION_LEN:
        return f"question is too long (max {MAX_QUESTION_LEN} characters)"
    try:
        question.encode("utf-8")
    except UnicodeEncodeError:
        return "question is not valid UTF-8"
    return None


def _question_bytes(question: str) -> bytes:
    """Validated UTF-8 question; exit 2 (without echoing it) when invalid."""
    problem = question_problem(question)
    if problem is None:
        return question.encode("utf-8")
    typer.echo(f"ostack ask: {problem}", err=True, color=False)
    raise typer.Exit(code=USAGE_EXIT)


#: One fixed stderr line printed by ``ostack chat`` / ``ostack ask`` only
#: (never by the ``ostack-agent`` fallback, which calls :func:`run_chat` /
#: :func:`run_ask` directly). It never contains the question, a path, a user
#: name or an environment value.
CHAT_DEPRECATION_NOTE = "ostack chat: note: deprecated, use 'ostack-agent chat'"
ASK_DEPRECATION_NOTE = "ostack ask: note: deprecated, use 'ostack-agent ask'"


def run_chat(allow_user: Optional[str]) -> None:
    """Start the interactive claude session (shared by ``ostack chat`` and ``ostack-agent``).

    Preflight checks first (user, deploy root, profile hash, no
    settings.local.json, project settings.json only as a profile copy,
    claude on PATH). OpenStack secret variables are not passed on. Then
    claude replaces this process with a fixed argv, in the deploy root.
    Refused inside an agent session. Prints no deprecation note.
    """
    refuse_nested_session("ostack")
    pre = _launch_preflight(allow_user)
    env = _claude_env()
    try:
        os.chdir(pre.deploy_root)
        launcher_exec(pre.claude, launcher.chat_argv(pre), env)
    except OSError as exc:
        _fail(f"cannot start claude: {type(exc).__name__}")


def run_ask(question: str, json_out: bool, allow_user: Optional[str]) -> None:
    """Run ``claude -p`` once (shared by ``ostack ask`` and ``ostack-agent ask``).

    The question is sent on stdin, never as an argument; claude's output is
    printed unchanged and its exit code is returned. Refused inside an
    agent session. Prints no deprecation note.
    """
    refuse_nested_session("ostack")
    data = _question_bytes(question)
    pre = _launch_preflight(allow_user)
    env = _claude_env()
    try:
        code = launcher_run(launcher.ask_argv(pre, json_out), data, pre.deploy_root, env)
    except KeyboardInterrupt:
        raise typer.Exit(code=INTERRUPTED_EXIT) from None
    except OSError as exc:
        _fail(f"cannot start claude: {type(exc).__name__}")
    if code < 0:
        code = 128 - code
    raise typer.Exit(code=code)


@app.command()
def chat(allow_user: Optional[str] = AllowUserOpt) -> None:
    """Deprecated: use ostack-agent chat. Start an interactive agent session.

    Claude with the read-only profile, after the preflight checks. Prints
    one deprecation note on stderr, then behaves exactly as before. Refused
    inside an agent session.
    """
    refuse_nested_session("ostack")
    typer.echo(CHAT_DEPRECATION_NOTE, err=True, color=False)
    run_chat(allow_user)


@app.command()
def ask(
    question: str = typer.Argument(
        ..., help="The question; sent to claude on stdin only (use -- before a leading '-')."
    ),
    json_out: bool = typer.Option(False, "--json", help="claude JSON output."),
    allow_user: Optional[str] = AllowUserOpt,
) -> None:
    """Deprecated: use ostack-agent ask. Ask the agent one question.

    claude -p with the read-only profile; the question is sent on stdin
    only, claude's output is printed unchanged and its exit code is
    returned. Prints one deprecation note on stderr first. Refused inside
    an agent session.
    """
    refuse_nested_session("ostack")
    typer.echo(ASK_DEPRECATION_NOTE, err=True, color=False)
    run_ask(question, json_out, allow_user)
