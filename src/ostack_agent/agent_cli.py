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
it never runs an ``ostack`` command. ``login`` on a terminal hands the
terminal to ``claude auth login`` (:mod:`ostack_agent.claude_auth`: the
Claude CLI signs in and stores its own credentials; ``ostack-agent`` never
reads its output) and then checks ``claude auth status``; ``login
--manual`` and a non-terminal stdin store a pasted token
(:mod:`ostack_agent.provider_token`). ``logout`` removes that token and
runs ``claude auth logout``; both work without ``config.yaml``.
``status`` prints the provider, the model and the login state (fixed,
redacted lines; it reads ``config.yaml``, the token file and the presence
of the Claude CLI login file, runs no process and writes no file).
``doctor [--json]`` runs the local, read-only installation checks of
:mod:`ostack_agent.doctor` (no process, no socket, no write; exit 1 when a
check fails). ``audit [--since] [--limit] [--json]`` reads the audit log back
(:func:`ostack_agent.audit.read_records`, read-only: it creates, writes or
locks nothing, reads neither ``config.yaml`` nor the token file and runs no
process) and prints one cleaned, redacted line per record. Any other
subcommand or unknown option is a usage error (exit 2) with the fixed
:data:`UNKNOWN_COMMAND` line that never repeats the argument
(:class:`AgentGroup`), so the runtime profile only needs
``Bash(ostack:*)`` and a token typed in the wrong place is not echoed. A
usage error of ``chat``, ``ask``, ``eval``, ``doctor`` or ``audit`` is the
fixed :func:`invalid_arguments` line of that command (:class:`AgentCommand`),
also exit 2 and before the nesting guard. Inside an agent
session (``OSTACK_AGENT_SESSION`` or ``CLAUDECODE`` in the environment) every
entry point exits 1 before reading the config
(:func:`ostack_agent.cli.refuse_nested_session`), so an agent session cannot
start a nested agent.

Import direction: this module imports :mod:`ostack_agent.cli`,
:mod:`ostack_agent.agent_app`, :mod:`ostack_agent.exit_signals`,
:mod:`ostack_agent.provider_token`, :mod:`ostack_agent.doctor`,
:mod:`ostack_agent.launcher` (``find_claude``, ``launch_env``, ``passwd_home``),
:mod:`ostack_agent.claude_auth`,
:mod:`ostack_agent.audit` (the reader and renderers only),
:mod:`ostack_agent.normalize` (``parse_since``) (and
:mod:`ostack_agent.tui.run` inside :func:`_full_screen_or_line` only); no
read tool module may import this one.
"""

import getpass
import os
import stat
import sys
import warnings
from typing import Any, Callable, List, Mapping, NoReturn, Optional, Sequence, Tuple

import typer
from typer.core import TyperCommand, TyperGroup

from ostack_agent import (
    __version__,
    agent_app,
    audit,
    claude_auth,
    cli,
    doctor,
    launcher,
    normalize,
    provider_token,
)
from ostack_agent import version as version_info
from ostack_agent.config import Config, ConfigError, load_config
from ostack_agent.exit_signals import ExitSignals


def usage_error_classes(modules: Sequence[Any]) -> Tuple[type, ...]:
    """The distinct ``exceptions.UsageError`` classes of the click ``modules``.

    Newer typer ships its own copy of click (``typer.core._click``) whose
    ``UsageError`` is not the class of ``click`` itself; both are caught
    when both exist. A module without that class (or ``None``) is skipped;
    the order is kept and a class is listed once.
    """
    found: List[type] = []
    for module in modules:
        exceptions = getattr(module, "exceptions", None)
        cls = getattr(exceptions, "UsageError", None)
        if isinstance(cls, type) and issubclass(cls, Exception) and cls not in found:
            found.append(cls)
    return tuple(found)


def click_modules() -> List[Any]:
    """The importable click modules: typer's own copy first, then ``click``."""
    modules: List[Any] = []
    try:  # newer typer ships its own copy of click
        from typer.core import _click as typer_click

        modules.append(typer_click)
    except ImportError:  # older typer uses click itself
        pass
    try:
        import click

        modules.append(click)
    except ImportError:  # newer typer does not need click
        pass
    return modules


USAGE_ERRORS: Tuple[type, ...] = usage_error_classes(click_modules())

PROG = "ostack-agent"
TUI_HINT = f"{PROG}: full-screen chat needs the optional extra: pip install 'ostack-agent[tui]'"
UNKNOWN_COMMAND = f"{PROG}: unknown command (see '{PROG} --help')"
INVALID_ARGUMENTS = "{prog} {command}: invalid arguments (see '{prog} {command} --help')"


class AgentGroup(TyperGroup):
    """The top-level group: an unknown command or option is never echoed.

    click reports ``No such command 'X'`` / ``No such option: X`` with the
    argument in the message; a token pasted as ``ostack-agent <TOKEN>`` would
    then be printed. Every usage error of the top level (not of a
    subcommand) prints :data:`UNKNOWN_COMMAND` on stderr instead and exits 2.
    """

    def parse_args(self, ctx: Any, args: List[str]) -> List[str]:
        try:
            return super().parse_args(ctx, args)
        except USAGE_ERRORS:
            _usage_error(UNKNOWN_COMMAND)

    def resolve_command(self, ctx: Any, args: List[str]) -> Tuple[Optional[str], Any, List[str]]:
        try:
            return super().resolve_command(ctx, args)
        except USAGE_ERRORS:
            _usage_error(UNKNOWN_COMMAND)


#: The subcommands parsed by :class:`AgentCommand` (their fixed names).
ARGUMENT_CHECKED_COMMANDS = ("chat", "ask", "eval", "doctor", "audit")


def invalid_arguments(command: str) -> str:
    """The fixed usage error line of the subcommand ``command`` (a constant)."""
    if command not in ARGUMENT_CHECKED_COMMANDS:
        return UNKNOWN_COMMAND
    return INVALID_ARGUMENTS.format(prog=PROG, command=command)


class AgentCommand(TyperCommand):
    """A subcommand whose usage errors never repeat the arguments.

    click reports ``Got unexpected extra argument (X)``, ``No such option:
    X`` or ``Invalid value ...`` with the argument in the message; a token
    pasted as ``ostack-agent chat <TOKEN>`` would then be printed. Every
    usage error while parsing the arguments prints the fixed
    :func:`invalid_arguments` line of this command on stderr instead and
    exits 2, before the command runs (so before the nesting guard, the
    config, the token and any process).
    """

    def parse_args(self, ctx: Any, args: List[str]) -> List[str]:
        try:
            return super().parse_args(ctx, args)
        except USAGE_ERRORS:
            _usage_error(invalid_arguments(str(self.name)))


def _usage_error(line: str) -> NoReturn:
    typer.echo(line, err=True, color=False)
    raise typer.Exit(code=cli.USAGE_EXIT)


app = typer.Typer(
    name="ostack-agent",
    cls=AgentGroup,
    help=(
        "OStack Agent: start the read-only OpenStack operations agent. "
        "Without a command it starts an interactive session (same as 'chat'); "
        "'eval' scores the agent on recorded fixture scenarios; "
        "'login'/'logout' store/remove the provider token; "
        "'status' shows the provider, the model and the login state; "
        "'doctor' checks the local installation; "
        "'audit' shows the audit log. "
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
        # Build commit only from the package-data file; no git, no process.
        commit = version_info.read_build_commit()
        typer.echo(version_info.version_line("ostack-agent", __version__, commit))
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


@app.command("chat", cls=AgentCommand)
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


@app.command("ask", cls=AgentCommand)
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


@app.command("eval", cls=AgentCommand, context_settings={"ignore_unknown_options": True})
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
    # A bad name (also an unknown option, collected as a name) is a usage
    # error: refused before the nesting guard, never echoed.
    if not all(agent_app.valid_scenario_name(name) for name in names or []):
        _usage_error(agent_app.EVAL_BAD_NAME)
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
LOGIN_MANUAL_OPTION = "--manual"
# Login with the Claude CLI's own sign-in (`claude auth login`, R5-1c).
_MANUAL_HINT = f"or run '{PROG} login --manual' to paste a token instead"
LOGIN_START = (
    f"{PROG}: starting 'claude auth login': open the URL it shows in a browser, log in,"
    " then paste the code where it asks"
)
LOGIN_CLI_SAVED = f"{PROG}: login saved (Claude CLI login)"
LOGIN_TOKEN_REPLACED = f"{PROG}: the token stored earlier by '{PROG} login --manual' was removed"
LOGIN_NO_CLAUDE = f"{PROG}: login: claude CLI not found or not usable; {_MANUAL_HINT}"
LOGIN_TIMED_OUT = (
    f"{PROG}: login: 'claude auth login' took too long and was stopped; {_MANUAL_HINT}"
)
LOGIN_NOT_LOGGED_IN = (
    f"{PROG}: login: the Claude CLI is not logged in after 'claude auth login'; try again,"
    f" {_MANUAL_HINT}"
)
LOGOUT_NO_ARGUMENTS = f"{PROG}: logout: takes no arguments"
LOGOUT_CLI_FAILED = (
    f"{PROG}: logout: 'claude auth logout' failed; run 'claude auth logout' as this user"
)
LOGGED_OUT = f"{PROG}: logged out"
NOT_LOGGED_IN = f"{PROG}: not logged in"
MAX_LOGIN_LINE_BYTES = 4096


def _stdin_isatty() -> bool:
    """True when stdin is a terminal; never raises."""
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _stderr_isatty() -> bool:
    """True when stderr is a terminal; never raises."""
    try:
        return bool(sys.stderr.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _find_claude() -> str:
    """The ``claude`` of ``preflight`` (:func:`ostack_agent.launcher.find_claude`)."""
    return launcher.find_claude(launcher.passwd_home(os.geteuid()), os.environ)


# Looked up at call time, so tests can replace them.
stdin_isatty: Callable[[], bool] = _stdin_isatty
stderr_isatty: Callable[[], bool] = _stderr_isatty
read_hidden: Callable[[str], str] = getpass.getpass
find_claude: Callable[[], str] = _find_claude
claude_auth_login: Callable[..., Any] = claude_auth.login
claude_logged_in: Callable[..., Optional[bool]] = claude_auth.logged_in
claude_auth_logout: Callable[..., bool] = claude_auth.logout


def _cli_login_present() -> bool:
    """True when the Claude CLI login file of this user (passwd home) is a
    regular file (``lstat`` only: never opened, never read; no process)."""
    try:
        home = launcher.passwd_home(os.geteuid())
        if not os.path.isabs(home):
            return False
        mode = os.lstat(os.path.join(home, doctor.CLAUDE_CREDENTIALS_REL)).st_mode
    except (OSError, KeyError, TypeError, ValueError, launcher.LaunchError):
        return False
    return stat.S_ISREG(mode)


cli_login_present: Callable[[], bool] = _cli_login_present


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


def _save(token: str) -> None:
    try:
        provider_token.save_token(token)
    except provider_token.TokenError as exc:
        _fail(f"{PROG}: {exc}")
    typer.echo(LOGIN_SAVED, color=False)


def _claude_or_none() -> Optional[str]:
    """The ``claude`` of :data:`find_claude` when it is an absolute path, else None."""
    try:
        claude = find_claude()
    except (launcher.LaunchError, OSError):
        return None
    if not isinstance(claude, str) or not os.path.isabs(claude):
        return None
    return claude


def _login_cli() -> None:
    """Hand the terminal to ``claude auth login``, then check the result.

    ``ostack-agent`` shows one fixed line, never reads what ``claude``
    prints and never sees the code or a token: the Claude CLI stores its own
    login. Success needs exit status 0 of ``claude auth login`` and
    ``loggedIn`` true from ``claude auth status`` afterwards;
    then a token stored earlier by ``login --manual`` (which would take
    precedence over the CLI login) is removed.
    """
    claude = _claude_or_none()
    if claude is None:
        _fail(LOGIN_NO_CLAUDE)
    env = claude_auth.auth_env(os.environ)
    typer.echo(LOGIN_START, err=True, color=False)
    try:
        result = claude_auth_login(claude, env)
    except KeyboardInterrupt:
        result = claude_auth.CANCELLED
    except (TypeError, ValueError):
        _fail(LOGIN_NO_CLAUDE)
    if result == claude_auth.CANCELLED:
        _fail(LOGIN_CANCELLED)
    if result == claude_auth.TIMED_OUT:
        _fail(LOGIN_TIMED_OUT)
    if result != 0:
        _fail(LOGIN_NOT_LOGGED_IN)
    try:
        state = claude_logged_in(claude, env)
    except (TypeError, ValueError):
        state = None
    if state is not True:
        _fail(LOGIN_NOT_LOGGED_IN)
    try:
        removed = provider_token.remove_token()
    except provider_token.TokenError as exc:
        _fail(f"{PROG}: {exc}")
    if removed:
        typer.echo(LOGIN_TOKEN_REPLACED, err=True, color=False)
    typer.echo(LOGIN_CLI_SAVED, color=False)


@app.command("login", context_settings=_NO_ARGS_SETTINGS)
def login(ctx: typer.Context) -> None:
    """Log in to the Claude provider.

    With stdin and stderr on a terminal it hands the terminal to 'claude
    auth login' (the Claude CLI shows its sign-in URL, asks for the code and
    stores its own login; up to 15 minutes), then checks 'claude auth
    status'. A token stored earlier with --manual is removed then, so the
    CLI login is used. Otherwise (pipe, script) it reads one token line from
    stdin and keeps it in ~/.config/ostack-agent/provider-token (mode 0600),
    never printed. Needs no config.yaml.

    --manual: paste a token made by 'claude setup-token' by hand (hidden on
    a terminal, else one stdin line). Takes no other argument (a token given
    as an argument is refused, never echoed).
    """
    # `--manual` (at most once) selects the paste flow; anything else is
    # refused before it can be parsed or echoed.
    if ctx.args not in ([], [LOGIN_MANUAL_OPTION]):
        typer.echo(LOGIN_NO_ARGUMENTS, err=True, color=False)
        raise typer.Exit(code=cli.USAGE_EXIT)
    cli.refuse_nested_session(PROG)
    if not ctx.args and stdin_isatty() and stderr_isatty():
        _login_cli()
        return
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
    _save(token)


@app.command("logout", context_settings=_NO_ARGS_SETTINGS)
def logout(ctx: typer.Context) -> None:
    """Remove the stored provider token and log the Claude CLI out
    ('claude auth logout'). Needs no config.yaml. Takes no arguments."""
    _refuse_arguments(ctx, LOGOUT_NO_ARGUMENTS)
    cli.refuse_nested_session(PROG)
    try:
        removed = provider_token.remove_token()
    except provider_token.TokenError as exc:
        _fail(f"{PROG}: {exc}")
    cli_out = False
    claude = _claude_or_none() if cli_login_present() else None
    if claude is not None:
        env = claude_auth.auth_env(os.environ)
        if not claude_auth_logout(claude, env):
            _fail(LOGOUT_CLI_FAILED)
        cli_out = True
    typer.echo(LOGGED_OUT if removed or cli_out else NOT_LOGGED_IN, color=False)


STATUS_NO_ARGUMENTS = f"{PROG}: status: takes no arguments"
STATUS_NO_AGENT = "provider: - (no agent section in config.yaml)"
STATUS_CONFIG_UNUSABLE = (
    "config: not usable (config.yaml is invalid or unreadable; 'ostack detect' shows why)"
)
STATUS_PROVIDER = "provider: {provider}"
STATUS_MODEL = "model: {model}"
STATUS_MODEL_CLAUDE = STATUS_MODEL.format(model=agent_app.CLAUDE_MODEL_CHOSEN)
STATUS_MODEL_NONE = "model: -"
STATUS_KEY_ENV = "api_key_env: {name} ({state})"
STATUS_KEY_ENV_NONE = "api_key_env: - (not configured)"
STATUS_LOGGED_IN = "login: logged in"
STATUS_LOGGED_IN_CLI = "login: logged in (Claude CLI login)"
STATUS_NOT_LOGGED_IN = f"login: not logged in (run '{PROG} login')"
STATUS_TOKEN_UNUSABLE = f"login: stored token unusable (run '{PROG} logout' and '{PROG} login')"


def _config_lines(cfg: Config, environ: Mapping[str, str]) -> List[str]:
    """Provider, model and (openai-compat) key variable lines; no secret values."""
    agent_cfg = cfg.agent
    if agent_cfg is None:
        return [STATUS_NO_AGENT]
    lines = [STATUS_PROVIDER.format(provider=agent_cfg.provider)]
    if agent_cfg.model:
        lines.append(STATUS_MODEL.format(model=agent_cfg.model))
    elif agent_cfg.provider == agent_app.CLAUDE_CODE_PROVIDER:
        lines.append(STATUS_MODEL_CLAUDE)
    else:
        lines.append(STATUS_MODEL_NONE)
    if agent_cfg.provider == agent_app.PROVIDER_NAME:
        name = agent_cfg.api_key_env
        if name:
            state = "set" if environ.get(name) else "not set"
            lines.append(STATUS_KEY_ENV.format(name=name, state=state))
        else:
            lines.append(STATUS_KEY_ENV_NONE)
    return lines


def status_lines(environ: Mapping[str, str]) -> Tuple[int, List[str]]:
    """``(exit code, lines)`` of ``ostack-agent status``.

    Reads ``config.yaml`` (:func:`ostack_agent.config.load_config`) and the
    token file (:func:`ostack_agent.provider_token.load_token`); runs no
    process and writes nothing. Never shows a token, the key value, the
    ``base_url``, a path or the text of a config error. Exit code 0 when the
    config is valid and the token state is known, else 1.
    """
    code = agent_app.OK_EXIT
    secrets: List[str] = []
    try:
        cfg = load_config()
    except ConfigError:
        code = cli.ERROR_EXIT
        lines = [STATUS_CONFIG_UNUSABLE]
    else:
        lines = _config_lines(cfg, environ)
        if cfg.agent is not None:
            secrets = agent_app.agent_secrets(cfg.agent, environ)
    try:
        token = provider_token.load_token()
    except provider_token.TokenError:
        code = cli.ERROR_EXIT
        lines.append(STATUS_TOKEN_UNUSABLE)
    else:
        if token is not None and len(token) >= agent_app.MIN_SCRUB_CHARS:
            secrets.append(token)
        if token is not None:
            lines.append(STATUS_LOGGED_IN)
        elif cli_login_present():
            lines.append(STATUS_LOGGED_IN_CLI)
        else:
            lines.append(STATUS_NOT_LOGGED_IN)
    secrets.sort(key=len, reverse=True)
    return code, shown_lines(lines, secrets)


def shown_line(line: str, secrets: Sequence[str] = ()) -> str:
    """One redacted output line of ``status``/``doctor``; ``?`` when not ASCII."""
    shown = agent_app.display_line(line, secrets=secrets)
    # Fixed ASCII lines only: anything else would come from outside this module.
    return shown if shown.isascii() else "?"


def shown_lines(lines: Sequence[str], secrets: Sequence[str] = ()) -> List[str]:
    """:func:`shown_line` of every line (the redaction path of ``status``)."""
    return [shown_line(line, secrets) for line in lines]


@app.command("status", context_settings=_NO_ARGS_SETTINGS)
def status(ctx: typer.Context) -> None:
    """Show the provider, the model and the login state.

    Reads config.yaml, the stored token file and whether the Claude CLI
    login file exists (lstat only): it runs no process (claude is not asked
    whether the login still works) and writes nothing.
    The token, the provider key, base_url and file paths are never printed;
    for openai-compat only the name of agent.api_key_env and whether it is
    set. Exit code 0, or 1 when config.yaml or the stored token cannot be
    used. Takes no arguments.
    """
    _refuse_arguments(ctx, STATUS_NO_ARGUMENTS)
    cli.refuse_nested_session(PROG)
    code, lines = status_lines(os.environ)
    for line in lines:
        typer.echo(line, color=False)
    raise typer.Exit(code=code)


@app.command("doctor", cls=AgentCommand)
def doctor_command(json_out: bool = typer.Option(False, "--json", help="JSON output.")) -> None:
    """Check the local installation (read-only).

    One line per check (PASS, WARN or FAIL with a hint), in this order:
    config (config.yaml is valid), profile (deploy root, skills directory,
    runtime profile, no .claude/settings.local.json), isolation-overcloudrc
    (this user cannot open the overcloudrc of the stack user; the file is
    never read) and extras (the optional [tui] and [osc] extras; missing is
    a WARN). Runs no process, opens no network connection and writes
    nothing; never prints a path below a home directory, file content or a
    secret. Exit code 1 when any check fails, else 0.
    """
    cli.refuse_nested_session(PROG)
    results = doctor.run_checks()
    # Each field is redacted on its own (status's path), so the columns stay.
    shown = doctor.cleaned(results, shown_line)
    if json_out:
        typer.echo(doctor.render_json(shown), color=False)
    else:
        for line in doctor.render_text(shown):
            typer.echo(line, color=False)
    raise typer.Exit(code=doctor.exit_code(results))


#: Line cap of ``audit`` text output: a full question (2000 characters) or
#: argv (32 x 200) plus the other fields fits; ``display_line`` cuts beyond.
AUDIT_LINE_CHARS = audit.MAX_RECORD_BYTES
AUDIT_DEFAULT_LIMIT = 100
AUDIT_READ_FAILED = f"{PROG}: {audit.ERR_READ}"


def _check_since(value: Optional[str]) -> Optional[str]:
    """``--since`` must parse (``<n>(s|m|h|d)``, at most 30d); never echoed."""
    if value is not None:
        try:
            normalize.parse_since(value)
        except ValueError:
            # Caught by AgentCommand: the fixed usage line, not this text.
            raise typer.BadParameter("invalid --since") from None
    return value


@app.command("audit", cls=AgentCommand)
def audit_command(
    since: Optional[str] = typer.Option(
        None,
        "--since",
        metavar="AGE",
        callback=_check_since,
        help="Only records of the last <n>(s|m|h|d), at most 30d (e.g. 1h).",
    ),
    limit: int = typer.Option(
        AUDIT_DEFAULT_LIMIT,
        "--limit",
        metavar="N",
        min=1,
        max=audit.MAX_READ_RECORDS,
        help=f"The newest N records (1..{audit.MAX_READ_RECORDS}).",
    ),
    json_out: bool = typer.Option(False, "--json", help="JSON output."),
) -> None:
    """Show the audit log (questions and tool calls), oldest first.

    Reads ~/.local/state/ostack-agent/audit.jsonl and its rotated copies of
    this user. One line per record: question lines show the provider/model,
    the credential role class of the chat and the question, tool lines the
    exit code, the duration and the command; tool output is never logged.
    Read-only: creates, writes or locks nothing, reads neither config.yaml
    nor the token file and runs no process. An operator's record, not a
    tamper-proof log. Exit code 0, or 1 when the log cannot be read safely.
    """
    cli.refuse_nested_session(PROG)
    delta = None if since is None else normalize.parse_since(since)
    try:
        result = audit.read_records(since=delta, limit=limit)
    except audit.AuditError as exc:
        _fail(shown_line(f"{PROG}: {exc}"))
    except ValueError:  # the arguments are checked above: never a traceback
        _fail(AUDIT_READ_FAILED)
    if json_out:
        typer.echo(audit.render_json(result), color=False)
        raise typer.Exit(code=agent_app.OK_EXIT)
    for line in audit.render_text(result):
        typer.echo(agent_app.display_line(line, limit=AUDIT_LINE_CHARS), color=False)
    raise typer.Exit(code=agent_app.OK_EXIT)
