"""``ostack-agent``: the agent application entry point.

``ostack-agent`` starts the operator agent; the read-only commands that the
skills call (``detect``, ``info``, ``events``, ``logs``, ``cp-health``,
``node``) live only in ``ostack`` (:mod:`ostack_agent.cli`). Without a
subcommand it does exactly what ``ostack chat`` does; ``chat`` and ``ask``
are the same command functions as ``ostack chat`` / ``ostack ask`` (same
preflight, argv, cwd, environment and exit codes). Any other subcommand is a
usage error (exit 2), so the runtime profile only needs ``Bash(ostack:*)``
and an agent session cannot start a nested agent.

Import direction: this module imports :mod:`ostack_agent.cli`; no read tool
module may import this one.
"""

import typer

from ostack_agent import __version__, cli

app = typer.Typer(
    name="ostack-agent",
    help=(
        "OStack Agent: start the read-only OpenStack operations agent. "
        "Without a command it starts an interactive session (same as 'chat'). "
        "The read-only commands (detect, info, events, logs, cp-health, node) "
        "are in 'ostack'."
    ),
    invoke_without_command=True,
    add_completion=False,
    # No Rich tracebacks: they print local variables, which may hold secrets.
    pretty_exceptions_enable=False,
    rich_markup_mode=None,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"ostack-agent {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    """Start the agent; without a command this is the same as 'chat'."""
    if ctx.invoked_subcommand is None:
        cli.chat(allow_user=None)


# The same functions as `ostack chat` / `ostack ask`: no duplicated preflight.
app.command("chat")(cli.chat)
app.command("ask")(cli.ask)
