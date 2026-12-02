"""Start the full-screen ``ostack-agent`` chat (openai-compat).

:func:`run_tui` does the setup of the line-based chat
(:func:`ostack_agent.agent_app.run_chat`) before the screen opens: the
provider must be ``openai-compat``, the provider key and ``base_url`` are
collected with :func:`~ostack_agent.agent_app.agent_secrets`, then
:func:`~ostack_agent.agent_app.setup_agent` runs the agent preflight, builds
the provider and the :class:`~ostack_agent.agent.skills.SkillLibrary`. Any
failure prints the same fixed message on stderr as the line-based chat and
returns 1; the application is then never built and the provider never
called. Preflight warnings go to stderr before the screen opens.

On success one :class:`~ostack_agent.tui.controller.ChatController` is made
and handed with the status bar text
(:func:`~ostack_agent.tui.view.status_line`: platform, cloud, provider,
model; cleaned, redacted, scrubbed of the key and ``base_url``, one line)
to ``app_runner`` (default :func:`ostack_agent.tui.app.run_app`, looked up
at call time). Its exit code (0 or 130) is returned. Ctrl-C outside the
application exits 130 with the fixed ``interrupted`` line; an exception of
the application exits 1 with a fixed line naming only its type.

Importing this module never needs the optional UI library
(:mod:`ostack_agent.tui.app` imports it inside its functions only).
"""

import time
from datetime import datetime
from typing import Callable, Mapping, Optional

from ostack_agent import agent_app
from ostack_agent.agent_app import (
    ERROR_EXIT,
    INTERRUPTED,
    INTERRUPTED_EXIT,
    NOT_OPENAI_COMPAT,
    PROG,
    PROVIDER_NAME,
    AgentPreflightFn,
    Console,
    OutputFailed,
    ProviderFactory,
    Writer,
    agent_secrets,
    resolve_defaults,
    setup_agent,
)
from ostack_agent.config import Config
from ostack_agent.tui import app as tui_app
from ostack_agent.tui.app import tui_available
from ostack_agent.tui.controller import ChatController
from ostack_agent.tui.view import status_line

__all__ = ["APP_FAILED", "AppRunner", "run_tui", "tui_available"]

APP_FAILED = f"{PROG}: the full-screen chat failed ({{name}})"

AppRunner = Callable[[ChatController, str], int]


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
) -> int:
    """Full-screen chat with the agent loop; return the exit code (see module doc).

    Defaults as in :func:`ostack_agent.agent_app.run_chat`; ``err`` is the
    stderr writer of the setup messages, ``app_runner(controller, status)``
    runs the application.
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
        controller = ChatController(provider, skills, agent_cfg, cfg, secrets, clock=clock, now=now)
        status = status_line(cfg.platform, cfg.cloud, PROVIDER_NAME, agent_cfg.model, secrets)
        runner = app_runner if app_runner is not None else tui_app.run_app
        try:
            code = runner(controller, status)
        except (KeyboardInterrupt, OutputFailed):
            raise
        except Exception as exc:  # never a traceback or exception text
            console.err(APP_FAILED.format(name=type(exc).__name__))
            return ERROR_EXIT
    except KeyboardInterrupt:
        console.err_quietly(INTERRUPTED)
        return INTERRUPTED_EXIT
    except OutputFailed:
        return ERROR_EXIT
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return ERROR_EXIT
