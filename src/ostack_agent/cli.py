"""Typer CLI for ostack-agent.

All commands are stubs for now. They must stay read-only and must never
offer a generic "run arbitrary command" path (see AGENTS.md section 3).
"""

from typing import NoReturn, Optional

import typer

from ostack_agent import __version__

NOT_IMPLEMENTED_EXIT = 2

app = typer.Typer(
    name="ostack",
    help="OStack Agent: strictly read-only OpenStack operations helper.",
    no_args_is_help=True,
    add_completion=False,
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
    resource_id: Optional[str] = typer.Argument(None, metavar="[ID]", help="Resource ID."),
    json_out: bool = JsonOpt,
) -> None:
    """Show read-only information about an OpenStack resource."""
    _not_implemented("info")


@events_app.command("server")
def events_server(
    server_id: str = typer.Argument(..., metavar="ID", help="Server ID."),
    json_out: bool = JsonOpt,
) -> None:
    """Show instance actions (including request_id) for a server."""
    _not_implemented("events server")


@app.command()
def logs(
    service: str = typer.Argument(..., help="Service name, e.g. nova-compute."),
    req_id: Optional[str] = typer.Option(None, "--req-id", help="Filter by request ID."),
    since: str = typer.Option("1h", "--since", help="Time window, e.g. 30m, 1h, 2d."),
    node: Optional[str] = typer.Option(None, "--node", help="Restrict to one node."),
    json_out: bool = JsonOpt,
) -> None:
    """Search normalized service logs."""
    _not_implemented("logs")


@app.command("cp-health")
def cp_health(json_out: bool = JsonOpt) -> None:
    """Summarize control plane health."""
    _not_implemented("cp-health")


@app.command()
def node(
    node_name: str = typer.Argument(..., metavar="NODE", help="Node name from config."),
    check: str = typer.Argument(..., metavar="CHECK", help="Whitelisted check name."),
    json_out: bool = JsonOpt,
) -> None:
    """Run a whitelisted read-only check on a node."""
    _not_implemented("node")
