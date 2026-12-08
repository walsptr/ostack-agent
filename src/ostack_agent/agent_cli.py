"""``ostack-agent``: the agent application entry point.

``ostack-agent`` starts the operator agent; the read-only commands that the
skills call (``detect``, ``info``, ``events``, ``logs``, ``cp-health``,
``node``, ``os``) live only in ``ostack`` (:mod:`ostack_agent.cli`). Without a
subcommand it is the same as ``chat``. ``chat`` and ``ask`` run the
in-process agent loop (:mod:`ostack_agent.agent_app`: a line-based session
or one turn) when ``config.yaml`` has ``agent: provider: openai-compat``.
``chat`` with ``openai-compat`` opens the full-screen chat
(:func:`ostack_agent.tui.run.run_tui`) when stdin and stdout are both
terminals and the optional UI library (extra ``[tui]``) can be imported; on a
terminal without the extra it prints :data:`TUI_HINT` on stderr and runs
the line-based chat; without a terminal (pipe, redirect) it runs the
line-based chat exactly as before, without importing :mod:`ostack_agent.tui`.
With ``agent: provider: claude-code``, ``ask`` runs one rendered
``claude`` stream-json turn (:func:`ostack_agent.agent_app.run_ask_claude_code`)
and ``chat`` is a chat of resumed ``claude`` turns, full-screen
(:func:`ostack_agent.tui.run.run_tui_claude_code`) or line-based
(:func:`ostack_agent.agent_app.run_chat_claude_code`) by the same terminal
and extra rules as ``openai-compat``, both inside
:func:`run_guarded`: a SIGHUP or SIGTERM ends the run like Ctrl-C (the
``claude`` process group is ended and reaped) with exit code ``128 +
signum``. Otherwise (no ``agent:`` section, invalid
config) they call ``ostack chat`` / ``ostack ask`` unchanged (same
preflight, argv, cwd, environment and exit codes). ``eval`` replays the fixture scenarios
(``tests/fixtures/eval/<NAME>/scenario.json``) through the agent loop with
``openai-compat`` only (:func:`ostack_agent.agent_app.run_eval_command`);
it never runs an ``ostack`` command. ``login`` stores the provider token
pasted by the operator (:mod:`ostack_agent.provider_token`) and ``logout``
removes it; both work without ``config.yaml`` and run no process. Any
other subcommand is a usage error
(exit 2), so the runtime profile only needs ``Bash(ostack:*)``. Inside an agent
session (``OSTACK_AGENT_SESSION`` or ``CLAUDECODE`` in the environment) every
entry point exits 1 before reading the config
(:func:`ostack_agent.cli.refuse_nested_session`), so an agent session cannot
start a nested agent.

Import direction: this module imports :mod:`ostack_agent.cli`,
:mod:`ostack_agent.agent_app`, :mod:`ostack_agent.exit_signals`,
:mod:`ostack_agent.provider_token` (and
:mod:`ostack_agent.tui.run` inside :func:`_full_screen_or_line` only); no
read tool module may import this one.
"""

import getpass
import sys
import warnings
from typing import Any, Callable, List, Optional

import typer

from ostack_agent import __version__, agent_app, cli, provider_token
from ostack_agent.config import Config
from ostack_agent.exit_signals import ExitSignals

PROG = "ostack-agent"
TUI_HINT = f"{PROG}: full-screen chat needs the optional extra: pip install 'ostack-agent[tui]'"

app = typer.Typer(
    name="ostack-agent",
    help=(
        "OStack Agent: start the read-only OpenStack operations agent. "
        "Without a command it starts an interactive session (same as 'chat'); "
        "'eval' scores the agent on recorded fixture scenarios; "
        "'login'/'logout' store/remove the provider token. "
        "The read-only commands (detect, info, events, logs, cp-health, node, os) "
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


def _stdio_isatty() -> bool:
    """True when stdin and stdout are both terminals; never raises."""
    try:
        return bool(sys.stdin.isatty()) and bool(sys.stdout.isatty())
    except (AttributeError, OSError, ValueError):  # closed or replaced streams
        return False


# Looked up at call time, so tests can replace it.
stdio_isatty: Callable[[], bool] = _stdio_isatty


def _hint() -> None:
    try:
        agent_app.write_stderr(TUI_HINT)
    except OSError:
        pass  # the line-based chat reports output errors itself


def _full_screen_or_line(full_screen: Callable[[Any], int], line: Callable[[], int]) -> int:
    """``full_screen(tui.run module)`` on a terminal with the extra, else ``line()``.

    Without a terminal ``line()`` runs and :mod:`ostack_agent.tui` is never
    imported; on a terminal without the extra :data:`TUI_HINT` is printed
    on stderr first.
    """
    if not stdio_isatty():
        return line()
    # Imported here only: `ask` and the line-based paths never load the UI.
    from ostack_agent.tui import run as tui_run

    if not tui_run.tui_available():
        _hint()
        return line()
    return full_screen(tui_run)


def _chat_openai_compat(cfg: Config, allow_user: Optional[str]) -> int:
    """The full-screen chat on a terminal with the extra, else the line-based one."""
    return _full_screen_or_line(
        lambda tui_run: tui_run.run_tui(cfg, allow_user=allow_user),
        lambda: agent_app.run_chat(cfg, allow_user=allow_user),
    )


def _chat_claude_code(cfg: Config, allow_user: Optional[str]) -> int:
    """As :func:`_chat_openai_compat`, for ``agent: provider: claude-code``."""
    return _full_screen_or_line(
        lambda tui_run: tui_run.run_tui_claude_code(cfg, allow_user=allow_user),
        lambda: agent_app.run_chat_claude_code(cfg, allow_user=allow_user),
    )


def run_guarded(run: Callable[[], int]) -> int:
    """Run a ``claude-code`` command inside :class:`ExitSignals`; return its exit code.

    A SIGHUP or SIGTERM during ``run`` ends it like Ctrl-C (``claude`` and its
    process group are ended and reaped) and the exit code is ``128 + signum``.
    The previous handlers are restored before this returns.
    """
    guard = ExitSignals()
    code = agent_app.INTERRUPTED_EXIT
    try:
        with guard:
            code = run()
    except KeyboardInterrupt:
        if guard.signum is None:
            raise  # Ctrl-C outside the command's own handling: unchanged
        try:
            agent_app.write_stderr(agent_app.INTERRUPTED)
        except (OSError, ValueError):
            pass  # the terminal is gone: never a traceback
    return guard.exit_code(code)


def _chat(allow_user: Optional[str]) -> None:
    cli.refuse_nested_session(PROG)
    cfg = agent_app.agent_loop_config()
    if cfg is not None:
        raise typer.Exit(code=_chat_openai_compat(cfg, allow_user))
    cfg = agent_app.claude_code_config()
    if cfg is not None:
        raise typer.Exit(code=run_guarded(lambda: _chat_claude_code(cfg, allow_user)))
    # Exactly `ostack chat` (no duplicated preflight, no deprecation note).
    cli.run_chat(allow_user=allow_user)


@app.command("chat")
def chat(allow_user: Optional[str] = cli.AllowUserOpt) -> None:
    """Start an interactive agent session.

    With 'agent: provider: openai-compat' (the in-process agent) or 'agent:
    provider: claude-code' (claude -p stream-json turns of one resumed
    session) in config.yaml: full-screen on a terminal when the optional
    extra is installed (pip install 'ostack-agent[tui]'; Enter sends, Esc
    or Ctrl-C cancels the turn, Ctrl-C when idle leaves, Ctrl-D twice
    leaves, Ctrl-T opens the last tool block, /clear, /export), line-based
    otherwise (/help lists the commands). Otherwise exactly 'ostack chat'
    (claude with the read-only profile).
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
        code = run_guarded(
            lambda: agent_app.run_ask_claude_code(
                cfg, question, json_out=json_out, allow_user=allow_user
            )
        )
        raise typer.Exit(code=code)
    cli.run_ask(question=question, json_out=json_out, allow_user=allow_user)


EvalNamesArg = typer.Argument(
    None,
    metavar="NAME",
    help="Scenario names (directories below --dir); default: all of them.",
)


@app.command("eval", context_settings={"ignore_unknown_options": True})
def eval_command(
    names: Optional[List[str]] = EvalNamesArg,
    scenario_dir: str = typer.Option(
        agent_app.EVAL_DEFAULT_DIR,
        "--dir",
        metavar="DIR",
        help="Directory of the scenarios (<DIR>/<NAME>/scenario.json).",
    ),
    json_out: bool = typer.Option(False, "--json", help="JSON output."),
    show_report: bool = typer.Option(
        False, "--report", help="Also print the (redacted) report of each scenario."
    ),
    allow_user: Optional[str] = cli.AllowUserOpt,
) -> None:
    """Score the agent on recorded scenarios (openai-compat only).

    Each scenario is a question plus recorded ostack outputs: the agent's
    tool calls are answered from the recordings (no ostack command, ssh or
    cloud access) and its RCA report is scored (headings, root cause,
    evidence quotes that really appear in the replayed output). Only the
    scenario content and the loaded skills are sent to the provider. Exit
    code 0 when every scenario passed, 1 otherwise.
    """
    cli.refuse_nested_session(PROG)
    code = agent_app.run_eval_command(
        names or [],
        scenario_dir=scenario_dir,
        json_out=json_out,
        show_report=show_report,
        allow_user=allow_user,
    )
    raise typer.Exit(code=code)


LOGIN_HINT = (
    f"{PROG}: run 'claude setup-token' as this user, then paste the token here (input is hidden)"
)
LOGIN_PROMPT = "token: "
LOGIN_SAVED = f"{PROG}: login saved"
LOGIN_EMPTY = f"{PROG}: login: no token given"
LOGIN_TOO_LONG = f"{PROG}: login: input line too long"
LOGIN_CANCELLED = f"{PROG}: login: cancelled"
LOGIN_READ_FAILED = f"{PROG}: login: cannot read the token"
LOGIN_NO_ARGUMENTS = (
    f"{PROG}: login: the token is read from the terminal or stdin, not from arguments"
)
LOGOUT_NO_ARGUMENTS = f"{PROG}: logout: takes no arguments"
LOGGED_OUT = f"{PROG}: logged out"
NOT_LOGGED_IN = f"{PROG}: not logged in"
MAX_LOGIN_LINE_BYTES = 4096


def _stdin_isatty() -> bool:
    """True when stdin is a terminal; never raises."""
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


# Looked up at call time, so tests can replace them.
stdin_isatty: Callable[[], bool] = _stdin_isatty
read_hidden: Callable[[str], str] = getpass.getpass


def _fail(message: str) -> None:
    typer.echo(message, err=True, color=False)
    raise typer.Exit(code=cli.ERROR_EXIT)


def _refuse_arguments(ctx: typer.Context, message: str) -> None:
    """Exit 2 with the fixed ``message`` when any extra argument was given.

    The command accepts (and ignores) unknown arguments and options so that
    click never prints them in a usage error: a token pasted on the command
    line must never be echoed.
    """
    if ctx.args:
        typer.echo(message, err=True, color=False)
        raise typer.Exit(code=cli.USAGE_EXIT)


def _read_hidden_strict(prompt: str) -> str:
    """:data:`read_hidden` with its echoing fallback turned into an error.

    ``getpass`` warns (``GetPassWarning``) and then reads with echo when it
    cannot turn echo off; here that warning is raised instead, before any
    input is read. The warning filter is changed only inside this call.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return read_hidden(prompt)


def _read_token_line() -> str:
    """One stdin line of at most :data:`MAX_LOGIN_LINE_BYTES` bytes (no echo needed)."""
    stream = getattr(sys.stdin, "buffer", None)
    if stream is not None:
        raw = stream.readline(MAX_LOGIN_LINE_BYTES + 1)
    else:  # a text-only stream
        raw = sys.stdin.readline(MAX_LOGIN_LINE_BYTES + 1).encode("utf-8", errors="replace")
    if len(raw.rstrip(b"\r\n")) > MAX_LOGIN_LINE_BYTES:
        _fail(LOGIN_TOO_LONG)
    return raw.decode("utf-8", errors="replace")


# Extra arguments are collected (never parsed or echoed) and refused.
_NO_ARGS_SETTINGS = {"allow_extra_args": True, "ignore_unknown_options": True}


@app.command("login", context_settings=_NO_ARGS_SETTINGS)
def login(ctx: typer.Context) -> None:
    """Store the provider token (made by 'claude setup-token').

    On a terminal it asks for the token without echo; otherwise it reads one
    line from stdin. The token is kept in ~/.config/ostack-agent/provider-token
    (mode 0600) and is never printed. Needs no config.yaml. Takes no
    arguments (a token given as an argument is refused, never echoed).
    """
    _refuse_arguments(ctx, LOGIN_NO_ARGUMENTS)
    cli.refuse_nested_session(PROG)
    try:
        if stdin_isatty():
            typer.echo(LOGIN_HINT, err=True, color=False)
            text = _read_hidden_strict(LOGIN_PROMPT)
        else:
            text = _read_token_line()
    except (EOFError, KeyboardInterrupt):
        _fail(LOGIN_CANCELLED)
    except (OSError, ValueError, UnicodeError, getpass.GetPassWarning):
        _fail(LOGIN_READ_FAILED)
    token = text.strip()
    if not token:
        _fail(LOGIN_EMPTY)
    try:
        provider_token.save_token(token)
    except provider_token.TokenError as exc:
        _fail(f"{PROG}: {exc}")
    typer.echo(LOGIN_SAVED, color=False)


@app.command("logout", context_settings=_NO_ARGS_SETTINGS)
def logout(ctx: typer.Context) -> None:
    """Remove the stored provider token. Needs no config.yaml. Takes no arguments."""
    _refuse_arguments(ctx, LOGOUT_NO_ARGUMENTS)
    cli.refuse_nested_session(PROG)
    try:
        removed = provider_token.remove_token()
    except provider_token.TokenError as exc:
        _fail(f"{PROG}: {exc}")
    typer.echo(LOGGED_OUT if removed else NOT_LOGGED_IN, color=False)
