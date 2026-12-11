"""Start the full-screen ``ostack-agent`` chat (openai-compat or claude-code).

:func:`run_tui` does the setup of the line-based chat
(:func:`ostack_agent.agent_app.run_chat`) before the screen opens: the
provider must be ``openai-compat``, the provider key and ``base_url`` are
collected with :func:`~ostack_agent.agent_app.agent_secrets`, then
:func:`~ostack_agent.agent_app.setup_agent` runs the agent preflight, builds
the provider and the :class:`~ostack_agent.agent.skills.SkillLibrary`. Any
failure prints the same fixed message on stderr as the line-based chat and
returns 1; the application is then never built and the provider never
called. Preflight warnings go to stderr before the screen opens.

Audit log (M5.4 item 1c): after a successful setup one
:class:`~ostack_agent.agent_app.AuditSession` (one session id for the whole
chat, kept across ``/clear`` and ``/model``) is made on the ``audit``
argument or :func:`~ostack_agent.agent_app.new_audit_log` and given to the
controller, which records each question it sends and each answered tool
call (fail-closed, see :mod:`ostack_agent.tui.controller`). A failed setup
makes no log.

On success one :class:`~ostack_agent.tui.controller.ChatController` is made
(with :func:`~ostack_agent.agent_app.model_provider_for` for ``/model NAME``)
and handed with the status bar (a callable without arguments building
:func:`~ostack_agent.tui.view.status_line` from the controller's active
model: platform, cloud, provider, model; cleaned, redacted, scrubbed of the
key and ``base_url``, one line; called once before the application starts)
to ``app_runner`` (default :func:`ostack_agent.tui.app.run_app`, looked up
at call time). Its exit code (0 or 130) is returned. Ctrl-C outside the
application exits 130 with the fixed ``interrupted`` line; an exception of
the application exits 1 with a fixed line naming only its type; so does
an exception while the controller or the status bar is made.

:func:`run_tui_claude_code` does the same for ``agent: provider:
claude-code`` with the setup of the line-based claude-code chat
(:func:`~ostack_agent.agent_app.setup_claude_session`) and a
:class:`~ostack_agent.tui.claude_controller.ClaudeChatController`; the
session is always closed and the last turn waited for when it returns.
A provider token stored by ``ostack-agent login`` (added to the console
secrets by that setup) is scrubbed from the chat view, the status bar and
``/export``. Audit log (M5.4 item 1e): after a successful
:func:`~ostack_agent.agent_app.setup_claude_session` one
:class:`~ostack_agent.agent_app.AuditSession` (provider ``claude-code``, one
session id for the whole chat, kept across ``/clear``) is made the same way
and given to the controller (fail-closed, see
:mod:`ostack_agent.tui.claude_controller`); a failed setup makes no log.

Banner credential line (M5.5 R4-e5c): both functions call
:func:`ostack_agent.agent_app.chat_credential_role` (looked up at call
time, so its :data:`~ostack_agent.agent_app.credential_probe` is the one in
place) exactly once per chat, after a successful setup and before the
application is built; a failed setup never calls it. The fixed line of that
class (:func:`~ostack_agent.agent_app.credential_line`, never anything of
the probe's child) goes to ``app_runner`` as the keyword ``credential`` and
is shown right after the status line of the full-screen banner; the same
class is set on the chat's audit session before the first question
(``credential`` of every ``question`` record, M5.5 R4-e7b). A probe that
raises is the unreadable line; Ctrl-C while it runs exits 130 with the
fixed ``interrupted`` line (the claude-code session is still closed).

This module starts no process itself (the session is made by
:mod:`ostack_agent.agent_app`; the one child of the credential probe is
started by :mod:`ostack_agent.doctor` through it).

Importing this module never needs the optional UI library
(:mod:`ostack_agent.tui.app` imports it inside its functions only).
"""

import time
from datetime import datetime
from typing import Any, Callable, List, Mapping, Optional, Tuple, Union

from ostack_agent import agent_app
from ostack_agent.agent_app import (
    CLAUDE_CODE_PROVIDER,
    ERROR_EXIT,
    INTERRUPTED,
    INTERRUPTED_EXIT,
    NOT_CLAUDE_CODE,
    NOT_OPENAI_COMPAT,
    PROG,
    PROVIDER_NAME,
    AgentPreflightFn,
    AuditLog,
    AuditSession,
    ClaudePreflightFn,
    Console,
    OutputFailed,
    ProviderFactory,
    Writer,
    agent_secrets,
    alias_paths,
    interrupted_exit,
    model_provider_for,
    resolve_defaults,
    setup_agent,
)
from ostack_agent.config import Config
from ostack_agent.tui import app as tui_app
from ostack_agent.tui.app import Status, tui_available
from ostack_agent.tui.claude_controller import ClaudeChatController
from ostack_agent.tui.controller import ChatController
from ostack_agent.tui.view import status_line

__all__ = ["APP_FAILED", "AppRunner", "run_tui", "run_tui_claude_code", "tui_available"]

APP_FAILED = f"{PROG}: the full-screen chat failed ({{name}})"

AppController = Union[ChatController, ClaudeChatController]
# app_runner(controller, status, credential=line) -> exit code.
AppRunner = Callable[..., int]


def run_tui(
    cfg: Config,
    *,
    allow_user: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    provider_factory: Optional[ProviderFactory] = None,
    preflight: Optional[AgentPreflightFn] = None,
    err: Optional[Writer] = None,
    app_runner: Optional[AppRunner] = None,
    now: Optional[Callable[[], datetime]] = None,
    clock: Callable[[], float] = time.monotonic,
    audit: Optional[AuditLog] = None,
) -> int:
    """Full-screen chat with the agent loop; return the exit code (see module doc).

    Defaults as in :func:`ostack_agent.agent_app.run_chat`; ``err`` is the
    stderr writer of the setup messages,
    ``app_runner(controller, status, credential=line)`` runs the
    application (``status()`` is the status bar of the active model;
    ``credential`` the banner line of
    :func:`~ostack_agent.agent_app.credential_line` of one
    :func:`~ostack_agent.agent_app.chat_credential_role` after a
    successful setup, whose class is also the audit session's).
    ``audit`` (default :func:`ostack_agent.agent_app.new_audit_log`, looked
    up at call time) gets one session id for the whole chat, made after a
    successful setup.
    """
    provider_factory, preflight, environ = resolve_defaults(provider_factory, preflight, environ)
    writer = agent_app.write_stderr if err is None else err
    # Nothing is written to stdout before or after the application.
    console = Console(writer, writer, ())
    try:
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != PROVIDER_NAME:
            console.err(NOT_OPENAI_COMPAT)
            return ERROR_EXIT
        secrets = agent_secrets(agent_cfg, environ)
        console.secrets = tuple(secrets)
        ready = setup_agent(
            cfg,
            agent_cfg,
            allow_user,
            environ,
            console,
            provider_factory,
            preflight,
            header=False,
        )
        if ready is None:
            return ERROR_EXIT
        provider, skills = ready
        # One audit session (one id) for the whole chat, kept across /clear
        # and /model; made only once the setup succeeded.
        session = AuditSession(
            audit if audit is not None else agent_app.new_audit_log(), PROVIDER_NAME
        )

        model_provider = model_provider_for(agent_cfg, environ, provider_factory)

        def make() -> Tuple[AppController, Status]:
            controller = ChatController(
                provider,
                skills,
                agent_cfg,
                cfg,
                secrets,
                clock=clock,
                now=now,
                model_provider=model_provider,
                audit=session,
            )

            def status() -> str:
                model = controller.model
                return status_line(cfg.platform, cfg.cloud, PROVIDER_NAME, model, secrets)

            return controller, status

        # Once per chat, after the setup and before the screen opens; the
        # same class goes to the audit session before the first question.
        role = agent_app.chat_credential_role()
        session.credential = role
        credential = agent_app.credential_line(role)
        return _run_app(console, make, app_runner, [], credential)
    except KeyboardInterrupt:
        console.err_quietly(INTERRUPTED)
        return INTERRUPTED_EXIT
    except OutputFailed:
        return ERROR_EXIT


def run_tui_claude_code(
    cfg: Config,
    *,
    allow_user: Optional[str] = None,
    err: Optional[Writer] = None,
    preflight: Optional[ClaudePreflightFn] = None,
    popen: Optional[Callable[..., Any]] = None,
    app_runner: Optional[AppRunner] = None,
    now: Optional[Callable[[], datetime]] = None,
    clock: Callable[[], float] = time.monotonic,
    audit: Optional[AuditLog] = None,
) -> int:
    """Full-screen chat through one ``claude`` session; return the exit code.

    The setup is that of :func:`ostack_agent.agent_app.run_chat_claude_code`
    (:func:`~ostack_agent.agent_app.setup_claude_session`: full launcher
    preflight once, clean environment, one session; the same fixed messages
    and exit 1 on failure, the application is then never built). On success
    one :class:`~ostack_agent.tui.claude_controller.ClaudeChatController` and
    the status bar (a callable: platform, cloud, ``claude-code``, the model
    ``claude`` reported once known, else the configured one; the deploy root
    and ``$HOME`` aliased) go to ``app_runner``. Whatever
    happens after the session was made (normal end, ``/exit``, Ctrl-C, a
    SIGHUP/SIGTERM turned into an interrupt, an exception), the session is
    closed and the last turn cancelled and waited for (bounded), so no
    ``claude`` process group is left behind. ``preflight`` and ``popen``
    default to :data:`ostack_agent.agent_app.claude_preflight` and
    :data:`~ostack_agent.agent_app.claude_popen` (looked up at call time).
    ``audit`` (default :func:`ostack_agent.agent_app.new_audit_log`, looked
    up at call time) gets one session id for the whole chat, made after a
    successful setup; ``clock`` is the controller's monotonic clock (tool
    durations of the audit log, turn timing).
    """
    if preflight is None:
        preflight = agent_app.claude_preflight
    if popen is None:
        popen = agent_app.claude_popen
    writer = agent_app.write_stderr if err is None else err
    # Nothing is written to stdout before or after the application.
    console = Console(writer, writer, ())
    try:
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != CLAUDE_CODE_PROVIDER:
            console.err(NOT_CLAUDE_CODE)
            return ERROR_EXIT
        # Looked up at call time (tests replace it).
        ready = agent_app.setup_claude_session(
            cfg, agent_cfg, allow_user, console, preflight, popen
        )
        if ready is None:
            return ERROR_EXIT
        session, aliases = ready
        # The stored provider token (if any) was added by setup_claude_session.
        secrets = console.secrets
        made: List[AppController] = []
        try:
            # One audit session (one id) for the whole chat, kept across
            # /clear; made only once the setup succeeded.
            audit_session = AuditSession(
                audit if audit is not None else agent_app.new_audit_log(),
                CLAUDE_CODE_PROVIDER,
            )

            def make() -> Tuple[AppController, Status]:
                controller = ClaudeChatController(
                    session,
                    cfg,
                    agent_cfg,
                    secrets,
                    aliases,
                    now=now,
                    clock=clock,
                    audit=audit_session,
                )

                def status() -> str:
                    model = controller.model or agent_cfg.model
                    line = status_line(
                        cfg.platform, cfg.cloud, CLAUDE_CODE_PROVIDER, model, secrets
                    )
                    return alias_paths(line, aliases)

                return controller, status

            # Once per chat, after the setup and before the screen opens;
            # inside the try: Ctrl-C here still closes the session. The same
            # class goes to the audit session before the first question.
            role = agent_app.chat_credential_role()
            audit_session.credential = role
            credential = agent_app.credential_line(role)
            return _run_app(console, make, app_runner, made, credential)
        finally:
            # Every exit path: no new turn, the running one cancelled and
            # waited for (its claude process group is ended and reaped).
            session.close()
            for controller in made:
                tui_app.finish(controller)
    except KeyboardInterrupt as exc:
        console.err_quietly(INTERRUPTED)
        return interrupted_exit(exc)
    except OutputFailed:
        return ERROR_EXIT


def _run_app(
    console: Console,
    make: Callable[[], Tuple[AppController, Status]],
    app_runner: Optional[AppRunner],
    made: List[AppController],
    credential: Optional[str] = None,
) -> int:
    """Build the controller and status bar, run the application; the exit code.

    Any exception of ``make``, of the first status bar text or of the
    application (except Ctrl-C and an output error) prints
    :data:`APP_FAILED` with the type name only and returns 1. ``made``
    receives the controller once it exists; ``credential`` (the banner
    line) goes to the runner as a keyword.
    """
    try:
        controller, status = make()
        made.append(controller)
        if callable(status):
            status()  # a status bar that cannot be built fails before the screen
        runner = app_runner if app_runner is not None else tui_app.run_app
        code = runner(controller, status, credential=credential)
    except (KeyboardInterrupt, OutputFailed):
        raise
    except Exception as exc:  # never a traceback or exception text
        console.err(APP_FAILED.format(name=type(exc).__name__))
        return ERROR_EXIT
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return ERROR_EXIT
