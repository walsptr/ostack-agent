"""``ostack-agent ask`` through the in-process agent loop (``openai-compat``).

When ``config.yaml`` has ``agent: provider: openai-compat``,
``ostack-agent ask QUESTION`` does not start ``claude``: it runs one bounded
turn of :func:`ostack_agent.agent.loop.run_turn` with the
:class:`~ostack_agent.providers.openai_compat.OpenAICompatProvider`, the
in-process ``ostack`` tool and the shipped skills. Without an ``agent:``
section, with ``provider: claude-code`` or with an invalid ``config.yaml``
the launcher path of ``ostack ask`` runs unchanged (``agent_cli``).

Output (line based, no TUI):

- stderr: preflight warnings, one header ``provider: openai-compat, model:
  <model>`` (``base_url`` is never printed), then per tool call one line
  ``> ostack <argv...>`` (or ``> load_skill <name>`` / ``> read_reference
  <path>``) and one line ``  exit_code N, M lines``. Tool output itself is
  not printed. Every line is cleaned of escape and control characters,
  redacted, made one line and capped at :data:`MAX_LINE_CHARS` characters.
- stdout: the answer text once, after the turn (cleaned, then redacted as a
  whole, so a multi-line secret such as a PEM block is never split across
  streamed pieces); with ``--json`` one object with exactly ``text``,
  ``stop_reason``, ``steps`` and ``usage``.
- as a last layer every printed line has the provider key (the value of
  ``agent.api_key_env``) and the full ``base_url`` replaced.

Exit codes: 0 when the turn is done; 1 when it stopped otherwise
(``max_steps``, ``timeout``, ``error``) with one fixed stderr line, and for
preflight, config and provider setup errors; 2 for an invalid question
(never echoed); 130 on Ctrl-C (no traceback).

Import direction: only ``agent_cli`` imports this module; no read tool
module, nothing in ``agent/`` and nothing in ``providers/`` may import it.
"""

import json
import os
import time
from typing import Any, Callable, List, Mapping, Optional

import typer

from ostack_agent import cli, launcher
from ostack_agent.agent.loop import STOP_DONE, ToolOutput, TurnResult, run_turn
from ostack_agent.agent.prompt import build_messages
from ostack_agent.agent.provider import (
    LOAD_SKILL_TOOL_NAME,
    OSTACK_TOOL_NAME,
    READ_REFERENCE_TOOL_NAME,
    Provider,
    ProviderError,
    ToolCall,
)
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.agent.transcript import clean_text
from ostack_agent.config import AgentConfig, Config, ConfigError, load_config
from ostack_agent.providers.openai_compat import PROVIDER_NAME, OpenAICompatProvider
from ostack_agent.redact import redact_text

PROG = "ostack-agent"
MAX_LINE_CHARS = 200
OK_EXIT = 0
ERROR_EXIT = 1
USAGE_EXIT = 2
INTERRUPTED_EXIT = 130
# Shorter key values are not replaced in the output (they would garble
# ordinary text); real provider keys are much longer.
MIN_SCRUB_CHARS = 6
SCRUBBED = "***"

NOT_OPENAI_COMPAT = f"{PROG}: agent.provider is not {PROVIDER_NAME}"
SKILLS_UNUSABLE = f"{PROG}: the skills directory cannot be used"
TURN_NOT_STARTED = f"{PROG}: cannot start the turn ({{name}})"
TURN_STOPPED = f"{PROG}: turn stopped ({{reason}})"
INTERRUPTED = f"{PROG}: interrupted"
UNKNOWN_TOOL_LINE = "> (unknown tool)"
INVALID_ARGUMENTS = "(invalid arguments)"

Writer = Callable[[str], None]
ProviderFactory = Callable[[AgentConfig, Mapping[str, str]], Provider]
AgentPreflightFn = Callable[[Optional[str], Optional[str]], launcher.AgentPreflight]


def agent_loop_config() -> Optional[Config]:
    """The config when ``ostack-agent ask`` uses the agent loop, else None.

    None also for an invalid ``config.yaml``: the launcher path then reports
    the error exactly like ``ostack ask``.
    """
    try:
        cfg = load_config()
    except ConfigError:
        return None
    if cfg.agent is None or cfg.agent.provider != PROVIDER_NAME:
        return None
    return cfg


def display_line(text: str, limit: int = MAX_LINE_CHARS) -> str:
    """One cleaned, redacted line of at most ``limit`` characters."""
    text = redact_text(clean_text(text))
    # Redact again after joining the lines: the join must not form a secret
    # pattern that the multi-line pass did not see.
    text = redact_text(" ".join(text.split()))
    return text[:limit]


def _single_str(arguments: Any, key: str) -> Optional[Any]:
    if not isinstance(arguments, dict) or list(arguments.keys()) != [key]:
        return None
    return arguments[key]


def tool_call_line(call: ToolCall) -> str:
    """The stderr line of one tool call (never the raw model data)."""
    if call.name == OSTACK_TOOL_NAME:
        argv = _single_str(call.arguments, "argv")
        if isinstance(argv, (list, tuple)) and argv and all(type(a) is str for a in argv):
            shown = " ".join(argv)
        else:
            shown = INVALID_ARGUMENTS
    elif call.name in (LOAD_SKILL_TOOL_NAME, READ_REFERENCE_TOOL_NAME):
        key = "name" if call.name == LOAD_SKILL_TOOL_NAME else "path"
        value = _single_str(call.arguments, key)
        shown = value if type(value) is str and value else INVALID_ARGUMENTS
    else:
        return UNKNOWN_TOOL_LINE
    return display_line(f"> {call.name} {shown}")


def tool_output_line(output: ToolOutput) -> str:
    """The stderr line of one tool result: exit code and line count only."""
    count = len(output.output.splitlines()) if isinstance(output.output, str) else 0
    return f"  exit_code {int(output.exit_code)}, {count} lines"


def _secrets(agent_cfg: AgentConfig, environ: Mapping[str, str]) -> List[str]:
    found: List[str] = []
    if agent_cfg.api_key_env:
        value = environ.get(agent_cfg.api_key_env)
        if isinstance(value, str) and len(value) >= MIN_SCRUB_CHARS:
            found.append(value)
    if agent_cfg.base_url:
        url = agent_cfg.base_url.rstrip("/")
        if len(url) >= MIN_SCRUB_CHARS:
            found.append(url)
    # Longest first, so a key inside the URL is replaced as part of it.
    return sorted(found, key=len, reverse=True)


def _scrubbing(write: Writer, secrets: List[str]) -> Writer:
    def scrubbed(text: str) -> None:
        for secret in secrets:
            text = text.replace(secret, SCRUBBED)
        write(text)

    return scrubbed


def _stdout(text: str) -> None:
    typer.echo(text, color=False)


def _stderr(text: str) -> None:
    typer.echo(text, err=True, color=False)


def _error_line(exc: BaseException) -> str:
    return f"{PROG}: " + display_line(str(exc), limit=MAX_LINE_CHARS * 2)


def _answer(result: TurnResult) -> str:
    return redact_text(clean_text(result.text)).strip("\n")


def run_ask(
    cfg: Config,
    question: str,
    *,
    json_out: bool = False,
    allow_user: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    out: Writer = _stdout,
    err: Writer = _stderr,
    provider_factory: Optional[ProviderFactory] = None,
    preflight: Optional[AgentPreflightFn] = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Answer one question with the agent loop; return the exit code.

    ``provider_factory`` defaults to ``OpenAICompatProvider.from_config`` and
    ``preflight`` to :func:`ostack_agent.launcher.agent_preflight` (both
    looked up at call time, so tests can replace them).
    """
    if provider_factory is None:
        provider_factory = OpenAICompatProvider.from_config
    if preflight is None:
        preflight = launcher.agent_preflight
    problem = cli.question_problem(question)
    if problem is not None:
        err(f"{PROG} ask: {problem}")
        return USAGE_EXIT
    agent_cfg = cfg.agent
    if agent_cfg is None or agent_cfg.provider != PROVIDER_NAME:
        err(NOT_OPENAI_COMPAT)
        return ERROR_EXIT
    if environ is None:
        environ = os.environ
    secrets = _secrets(agent_cfg, environ)
    out = _scrubbing(out, secrets)
    err = _scrubbing(err, secrets)
    try:
        return _run(
            cfg,
            agent_cfg,
            question,
            json_out,
            allow_user,
            environ,
            out,
            err,
            provider_factory,
            preflight,
            clock,
        )
    except KeyboardInterrupt:
        err(INTERRUPTED)
        return INTERRUPTED_EXIT


def _run(
    cfg: Config,
    agent_cfg: AgentConfig,
    question: str,
    json_out: bool,
    allow_user: Optional[str],
    environ: Mapping[str, str],
    out: Writer,
    err: Writer,
    provider_factory: ProviderFactory,
    preflight: AgentPreflightFn,
    clock: Callable[[], float],
) -> int:
    try:
        pre = preflight(cfg.deploy_root, allow_user)
    except launcher.LaunchError as exc:
        err(_error_line(exc))
        return ERROR_EXIT
    for warning in pre.warnings:
        err(display_line(warning, limit=MAX_LINE_CHARS * 2))

    try:
        provider = provider_factory(agent_cfg, environ)
    except (ProviderError, ConfigError, ValueError, TypeError) as exc:
        # Fixed messages (an environment variable name at most, never its
        # value or the base_url); scrubbed again by the writer.
        err(_error_line(exc))
        return ERROR_EXIT
    try:
        skills = SkillLibrary(pre.skills_dir)
    except (TypeError, ValueError):
        err(SKILLS_UNUSABLE)
        return ERROR_EXIT

    err(f"provider: {PROVIDER_NAME}, model: " + display_line(agent_cfg.model or ""))

    def on_event(event: Any) -> None:
        if isinstance(event, ToolCall):
            err(tool_call_line(event))
        elif isinstance(event, ToolOutput):
            err(tool_output_line(event))
        # TextDelta: not printed live; the whole answer is redacted at the end.

    try:
        result = run_turn(
            provider,
            build_messages(question),
            max_steps=agent_cfg.max_steps,
            timeout_s=agent_cfg.timeout_s,
            clock=clock,
            on_event=on_event,
            skills=skills,
        )
    except (TypeError, ValueError) as exc:
        err(TURN_NOT_STARTED.format(name=type(exc).__name__))
        return ERROR_EXIT

    text = _answer(result)
    if json_out:
        out(
            json.dumps(
                {
                    "text": text,
                    "stop_reason": result.stop_reason,
                    "steps": result.steps,
                    "usage": {
                        "input_tokens": result.usage.input_tokens,
                        "output_tokens": result.usage.output_tokens,
                    },
                }
            )
        )
    elif text:
        out(text)
    if result.stop_reason == STOP_DONE:
        return OK_EXIT
    line = TURN_STOPPED.format(reason=result.stop_reason)
    if result.error:
        line += ": " + display_line(result.error)
    err(line)
    return ERROR_EXIT
