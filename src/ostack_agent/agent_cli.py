"""``ostack-agent``: the agent application entry point.

``ostack-agent`` starts the operator agent; the read-only commands that the
skills call (``detect``, ``info``, ``events``, ``logs``, ``cp-health``,
``node``) live only in ``ostack`` (:mod:`ostack_agent.cli`). Without a
subcommand it is the same as ``chat``. ``chat`` and ``ask`` run the
in-process agent loop (:mod:`ostack_agent.agent_app`: a line-based session
or one turn) when ``config.yaml`` has ``agent: provider: openai-compat``.
With ``agent: provider: claude-code``, ``ask`` runs one rendered
``claude`` stream-json turn (:func:`ostack_agent.agent_app.run_ask_claude_code`)
and ``chat`` is a line-based chat of resumed ``claude`` turns
(:func:`ostack_agent.agent_app.run_chat_claude_code`). Otherwise (no ``agent:`` section, invalid
config) they call ``ostack chat`` / ``ostack ask`` unchanged (same
preflight, argv, cwd, environment and exit codes). Any other subcommand is a usage error (exit
2), so the runtime profile only needs ``Bash(ostack:*)``. Inside an agent
session (``OSTACK_AGENT_SESSION`` or ``CLAUDECODE`` in the environment) every
entry point exits 1 before reading the config
(:func:`ostack_agent.cli.refuse_nested_session`), so an agent session cannot
start a nested agent.

Import direction: this module imports :mod:`ostack_agent.cli` and
:mod:`ostack_agent.agent_app`; no read tool module may import this one.
"""

from typing import Optional

import typer

from ostack_agent import __version__, agent_app, cli

PROG = "ostack-agent"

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
        _chat(allow_user=None)


def _chat(allow_user: Optional[str]) -> None:
    cli.refuse_nested_session(PROG)
    cfg = agent_app.agent_loop_config()
    if cfg is not None:
        raise typer.Exit(code=agent_app.run_chat(cfg, allow_user=allow_user))
    cfg = agent_app.claude_code_config()
    if cfg is not None:
        raise typer.Exit(code=agent_app.run_chat_claude_code(cfg, allow_user=allow_user))
    # Exactly `ostack chat` (no duplicated preflight).
    cli.chat(allow_user=allow_user)


@app.command("chat")
def chat(allow_user: Optional[str] = cli.AllowUserOpt) -> None:
    """Start an interactive agent session.

    With 'agent: provider: openai-compat' in config.yaml: a line-based chat
    with the in-process agent (/help lists the commands). With 'agent:
    provider: claude-code': a line-based chat whose turns are claude -p
    stream-json runs of one resumed session, rendered like 'ask'. Otherwise
    exactly 'ostack chat' (claude with the read-only profile).
    """
    _chat(allow_user)


@app.command("ask")
def ask(
    question: str = typer.Argument(
        ..., help="The question (use -- before a leading '-'); never passed as an option."
    ),
    json_out: bool = typer.Option(False, "--json", help="JSON output."),
    allow_user: Optional[str] = cli.AllowUserOpt,
) -> None:
    """Ask the agent one question.

    With 'agent: provider: openai-compat' in config.yaml: one bounded turn of
    the in-process agent (tool calls on stderr, the answer on stdout). With
    'agent: provider: claude-code': one claude -p stream-json run with the
    read-only profile, rendered the same way. Otherwise exactly 'ostack ask'
    (claude -p with the read-only profile).
    """
    cli.refuse_nested_session(PROG)
    cfg = agent_app.agent_loop_config()
    if cfg is not None:
        code = agent_app.run_ask(cfg, question, json_out=json_out, allow_user=allow_user)
        raise typer.Exit(code=code)
    cfg = agent_app.claude_code_config()
    if cfg is not None:
        code = agent_app.run_ask_claude_code(
            cfg, question, json_out=json_out, allow_user=allow_user
        )
        raise typer.Exit(code=code)
    cli.ask(question=question, json_out=json_out, allow_user=allow_user)
