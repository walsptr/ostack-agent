"""``ostack-agent ask`` and ``chat`` through the in-process agent loop.

When ``config.yaml`` has ``agent: provider: openai-compat``,
``ostack-agent ask QUESTION`` and ``ostack-agent [chat]`` do not start
``claude``: they run bounded turns of
:func:`ostack_agent.agent.loop.run_turn` with the
:class:`~ostack_agent.providers.openai_compat.OpenAICompatProvider`, the
in-process ``ostack`` tool and the shipped skills. Without an ``agent:``
section, with ``provider: claude-code`` or with an invalid ``config.yaml``
the launcher path of ``ostack ask`` / ``ostack chat`` runs unchanged
(``agent_cli``).

Output (line based, no TUI), the same for ``ask`` and every ``chat`` turn:

- stderr: preflight warnings, one header ``provider: openai-compat, model:
  <model>`` (``base_url`` is never printed), then per tool call one line
  ``> ostack <argv...>`` (or ``> load_skill <name>`` / ``> read_reference
  <path>``) and one line ``  exit_code N, M lines``. Tool output itself is
  not printed. Every line is cleaned of escape and control characters,
  redacted, made one line, has the provider key and ``base_url`` replaced
  and only then is capped at :data:`MAX_LINE_CHARS` characters (so a key
  across the cut never shows in part).
- stdout: the answer text once, after the turn (cleaned, then redacted as a
  whole, so a multi-line secret such as a PEM block is never split across
  streamed pieces); a blank answer prints nothing. ``ask --json`` prints one
  object with exactly ``text``, ``stop_reason``, ``steps`` and ``usage``.
- as a last layer every printed line has the provider key (the value of
  ``agent.api_key_env``) and the full ``base_url`` replaced.
- a failing write (``BrokenPipeError`` or any ``OSError``) ends the command
  with exit code 1 and no traceback.

``chat`` reads one line at a time (prompt ``> `` on stderr only). The
conversation (``TurnResult.messages`` of the last turn plus the new
question) is kept in memory only; it is refused, never trimmed, above
:data:`MAX_CHAT_MESSAGES` messages or :data:`MAX_CHAT_CHARS` characters.
Slash commands: ``/help``, ``/clear``, ``/exit``, ``/quit``.

Exit codes of ``ask``: 0 when the turn is done; 1 when it stopped otherwise
(``max_steps``, ``timeout``, ``error``) with one fixed stderr line, and for
preflight, config and provider setup errors; 2 for an invalid question
(never echoed); 130 on Ctrl-C (no traceback). ``chat``: 0 on EOF,
``/exit`` or ``/quit``; 1 for setup or output errors; 130 on Ctrl-C while
waiting for input (Ctrl-C during a turn drops that turn only).

Import direction: only ``agent_cli`` imports this module; no read tool
module, nothing in ``agent/`` and nothing in ``providers/`` may import it.
"""

import json
import os
import sys
import time
from typing import Any, Callable, List, Mapping, Optional, Sequence, Tuple

import typer

from ostack_agent import cli, launcher
from ostack_agent.agent.loop import STOP_DONE, ToolOutput, TurnResult, run_turn
from ostack_agent.agent.prompt import build_messages
from ostack_agent.agent.provider import (
    LOAD_SKILL_TOOL_NAME,
    OSTACK_TOOL_NAME,
    READ_REFERENCE_TOOL_NAME,
    ROLE_USER,
    Message,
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

# chat: the conversation is refused (never trimmed) above these limits.
MAX_CHAT_MESSAGES = 400
MAX_CHAT_CHARS = 1_000_000
CHAT_PROMPT = "> "
# One input line is read up to this many characters (the rest of a longer
# line is discarded and the line is refused as too long).
MAX_INPUT_CHARS = cli.MAX_QUESTION_LEN + 1
EXIT_COMMANDS = ("/exit", "/quit")
HELP_COMMAND = "/help"
CLEAR_COMMAND = "/clear"
CHAT_HELP = (
    "commands:",
    "  /help   show this help",
    "  /clear  start a new conversation (the history is dropped)",
    "  /exit   leave (also /quit or Ctrl-D)",
    "anything else is sent to the agent as a question",
)

NOT_OPENAI_COMPAT = f"{PROG}: agent.provider is not {PROVIDER_NAME}"
SKILLS_UNUSABLE = f"{PROG}: the skills directory cannot be used"
TURN_NOT_STARTED = f"{PROG}: cannot start the turn ({{name}})"
TURN_STOPPED = f"{PROG}: turn stopped ({{reason}})"
INTERRUPTED = f"{PROG}: interrupted"
CHAT_READY = f"{PROG}: type /help for commands, /exit to leave"
UNKNOWN_COMMAND = f"{PROG}: unknown command (type /help)"
CONVERSATION_TOO_LONG = f"{PROG}: conversation too long; use /clear"
CONVERSATION_CLEARED = f"{PROG}: conversation cleared"
INPUT_UNREADABLE = f"{PROG}: cannot read input"
UNKNOWN_TOOL_LINE = "> (unknown tool)"
INVALID_ARGUMENTS = "(invalid arguments)"

Writer = Callable[[str], None]
LineReader = Callable[[str], str]
ProviderFactory = Callable[[AgentConfig, Mapping[str, str]], Provider]
AgentPreflightFn = Callable[[Optional[str], Optional[str]], launcher.AgentPreflight]


def agent_loop_config() -> Optional[Config]:
    """The config when ``ostack-agent ask``/``chat`` use the agent loop, else None.

    None also for an invalid ``config.yaml``: the launcher path then reports
    the error exactly like ``ostack ask``/``ostack chat``.
    """
    try:
        cfg = load_config()
    except ConfigError:
        return None
    if cfg.agent is None or cfg.agent.provider != PROVIDER_NAME:
        return None
    return cfg


def _scrub(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, SCRUBBED)
    return text


def display_line(text: str, limit: int = MAX_LINE_CHARS, secrets: Sequence[str] = ()) -> str:
    """One cleaned, redacted line of at most ``limit`` characters.

    ``secrets`` are replaced before the cut, so a secret that crosses the
    limit is never shown in part.
    """
    text = redact_text(clean_text(_scrub(text, secrets)))
    # Redact again after joining the lines: the join must not form a secret
    # pattern that the multi-line pass did not see.
    text = redact_text(" ".join(text.split()))
    return _scrub(text, secrets)[:limit]


def _single_str(arguments: Any, key: str) -> Optional[Any]:
    if not isinstance(arguments, dict) or list(arguments.keys()) != [key]:
        return None
    return arguments[key]


def tool_call_line(call: ToolCall, secrets: Sequence[str] = ()) -> str:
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
    return display_line(f"> {call.name} {shown}", secrets=secrets)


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


class _OutputFailed(Exception):
    """Internal: writing to stdout or stderr failed (for example a broken pipe)."""


class _Console:
    """The two output streams with the last-layer scrub and failure tracking."""

    def __init__(self, out: Writer, err: Writer, secrets: Sequence[str]) -> None:
        self._out = out
        self._err = err
        self.secrets: Tuple[str, ...] = tuple(secrets)
        self.failed = False

    def line(self, text: str, limit: int = MAX_LINE_CHARS) -> str:
        return display_line(text, limit, self.secrets)

    def out(self, text: str) -> None:
        self._write(self._out, text)

    def err(self, text: str) -> None:
        self._write(self._err, text)

    def err_quietly(self, text: str) -> None:
        """Write to stderr, ignoring a failure (used while already exiting)."""
        try:
            self.err(text)
        except _OutputFailed:
            pass

    def _write(self, writer: Writer, text: str) -> None:
        if self.failed:
            raise _OutputFailed()
        try:
            writer(_scrub(text, self.secrets))
        except OSError:
            # BrokenPipeError and other write errors: never a traceback.
            self.failed = True
            raise _OutputFailed() from None


def _silence(stream: Any) -> None:
    """Point the file descriptor of ``stream`` at /dev/null.

    Used after a write to stdout/stderr failed (closed pipe, full disk):
    otherwise the flush at interpreter exit fails again, Python prints an
    "Exception ignored" message and the exit status becomes 120 instead of 1.
    """
    try:
        fd = stream.fileno()
    except (OSError, ValueError, AttributeError):
        return  # not a real file (for example captured output)
    devnull = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull, fd)
    finally:
        os.close(devnull)


def _stdout(text: str) -> None:
    try:
        typer.echo(text, color=False)
    except OSError:
        _silence(sys.stdout)
        raise


def _stderr(text: str) -> None:
    try:
        typer.echo(text, err=True, color=False)
    except OSError:
        _silence(sys.stderr)
        raise


def _read_line(prompt: str) -> str:
    """Default chat input: ``prompt`` on stderr, one line from stdin.

    EOF raises ``EOFError``. A line longer than :data:`MAX_INPUT_CHARS` is
    read only up to that length (the rest of it is discarded), so the
    caller refuses it as too long instead of sending its tail as a question.
    A failing prompt write is an output failure (exit 1), not an input one.
    """
    try:
        sys.stderr.write(prompt)
        sys.stderr.flush()
    except OSError:
        _silence(sys.stderr)
        raise _OutputFailed() from None
    line = sys.stdin.readline(MAX_INPUT_CHARS)
    if line == "":
        raise EOFError
    if not line.endswith("\n") and len(line) >= MAX_INPUT_CHARS:
        while True:
            rest = sys.stdin.readline(MAX_INPUT_CHARS)
            if rest == "" or rest.endswith("\n"):
                break
    return line.rstrip("\r\n")


def _error_line(console: _Console, exc: BaseException) -> str:
    return f"{PROG}: " + console.line(str(exc), limit=MAX_LINE_CHARS * 2)


def _answer(result: TurnResult) -> str:
    text = redact_text(clean_text(result.text)).strip("\n")
    return text if text.strip() else ""


def _setup(
    cfg: Config,
    agent_cfg: AgentConfig,
    allow_user: Optional[str],
    environ: Mapping[str, str],
    console: _Console,
    provider_factory: ProviderFactory,
    preflight: AgentPreflightFn,
) -> Optional[Tuple[Provider, SkillLibrary]]:
    """Preflight, provider and skills, then the header; None on failure."""
    try:
        pre = preflight(cfg.deploy_root, allow_user)
    except launcher.LaunchError as exc:
        console.err(_error_line(console, exc))
        return None
    for warning in pre.warnings:
        console.err(console.line(warning, limit=MAX_LINE_CHARS * 2))

    try:
        provider = provider_factory(agent_cfg, environ)
    except (ProviderError, ConfigError, ValueError, TypeError) as exc:
        # Fixed messages (an environment variable name at most, never its
        # value or the base_url); scrubbed again by the writer.
        console.err(_error_line(console, exc))
        return None
    try:
        skills = SkillLibrary(pre.skills_dir)
    except (TypeError, ValueError):
        console.err(SKILLS_UNUSABLE)
        return None

    console.err(f"provider: {PROVIDER_NAME}, model: " + console.line(agent_cfg.model or ""))
    return provider, skills


def _turn(
    console: _Console,
    provider: Provider,
    skills: SkillLibrary,
    agent_cfg: AgentConfig,
    messages: Sequence[Message],
    clock: Callable[[], float],
) -> TurnResult:
    """One turn with the tool lines on stderr (TypeError/ValueError if not started)."""

    def on_event(event: Any) -> None:
        if isinstance(event, ToolCall):
            console.err(tool_call_line(event, console.secrets))
        elif isinstance(event, ToolOutput):
            console.err(tool_output_line(event))
        # TextDelta: not printed live; the whole answer is redacted at the end.

    return run_turn(
        provider,
        messages,
        max_steps=agent_cfg.max_steps,
        timeout_s=agent_cfg.timeout_s,
        clock=clock,
        on_event=on_event,
        skills=skills,
    )


def _report_stop(console: _Console, result: TurnResult) -> None:
    """The fixed stderr line of a turn that did not finish (nothing when done)."""
    if result.stop_reason == STOP_DONE:
        return
    line = TURN_STOPPED.format(reason=result.stop_reason)
    if result.error:
        line += ": " + console.line(result.error)
    console.err(line)


def _resolve(
    provider_factory: Optional[ProviderFactory],
    preflight: Optional[AgentPreflightFn],
    environ: Optional[Mapping[str, str]],
) -> Tuple[ProviderFactory, AgentPreflightFn, Mapping[str, str]]:
    # Looked up at call time, so tests can replace them.
    return (
        provider_factory if provider_factory is not None else OpenAICompatProvider.from_config,
        preflight if preflight is not None else launcher.agent_preflight,
        environ if environ is not None else os.environ,
    )


def run_ask(
    cfg: Config,
    question: str,
    *,
    json_out: bool = False,
    allow_user: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    out: Optional[Writer] = None,
    err: Optional[Writer] = None,
    provider_factory: Optional[ProviderFactory] = None,
    preflight: Optional[AgentPreflightFn] = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Answer one question with the agent loop; return the exit code.

    ``provider_factory`` defaults to ``OpenAICompatProvider.from_config``,
    ``preflight`` to :func:`ostack_agent.launcher.agent_preflight` and
    ``out``/``err`` to stdout/stderr (all looked up at call time, so tests
    can replace them).
    """
    provider_factory, preflight, environ = _resolve(provider_factory, preflight, environ)
    console = _Console(_stdout if out is None else out, _stderr if err is None else err, ())
    try:
        problem = cli.question_problem(question)
        if problem is not None:
            console.err(f"{PROG} ask: {problem}")
            return USAGE_EXIT
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != PROVIDER_NAME:
            console.err(NOT_OPENAI_COMPAT)
            return ERROR_EXIT
        console.secrets = tuple(_secrets(agent_cfg, environ))
        code = _ask(
            cfg,
            agent_cfg,
            question,
            json_out,
            allow_user,
            environ,
            console,
            provider_factory,
            preflight,
            clock,
        )
    except KeyboardInterrupt:
        console.err_quietly(INTERRUPTED)
        return INTERRUPTED_EXIT
    except _OutputFailed:
        return ERROR_EXIT
    return ERROR_EXIT if console.failed else code


def _ask(
    cfg: Config,
    agent_cfg: AgentConfig,
    question: str,
    json_out: bool,
    allow_user: Optional[str],
    environ: Mapping[str, str],
    console: _Console,
    provider_factory: ProviderFactory,
    preflight: AgentPreflightFn,
    clock: Callable[[], float],
) -> int:
    ready = _setup(cfg, agent_cfg, allow_user, environ, console, provider_factory, preflight)
    if ready is None:
        return ERROR_EXIT
    provider, skills = ready
    try:
        result = _turn(console, provider, skills, agent_cfg, build_messages(question), clock)
    except (TypeError, ValueError) as exc:
        console.err(TURN_NOT_STARTED.format(name=type(exc).__name__))
        return ERROR_EXIT

    text = _answer(result)
    if json_out:
        console.out(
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
        console.out(text)
    _report_stop(console, result)
    return OK_EXIT if result.stop_reason == STOP_DONE else ERROR_EXIT


def conversation_too_long(messages: Sequence[Message]) -> bool:
    """True when ``messages`` exceed :data:`MAX_CHAT_MESSAGES` or :data:`MAX_CHAT_CHARS`."""
    if len(messages) > MAX_CHAT_MESSAGES:
        return True
    total = 0
    for message in messages:
        total += len(message.content)
        for call in message.tool_calls:
            total += len(call.name) + len(repr(call.arguments))
        if total > MAX_CHAT_CHARS:
            return True
    return False


def run_chat(
    cfg: Config,
    *,
    allow_user: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    read_line: Optional[LineReader] = None,
    out: Optional[Writer] = None,
    err: Optional[Writer] = None,
    provider_factory: Optional[ProviderFactory] = None,
    preflight: Optional[AgentPreflightFn] = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """Line-based chat with the agent loop; return the exit code.

    ``read_line(prompt)`` returns one input line and raises ``EOFError`` at
    the end of input; the default (looked up at call time) writes
    ``prompt`` to stderr and reads stdin. Other defaults as in
    :func:`run_ask`.
    """
    provider_factory, preflight, environ = _resolve(provider_factory, preflight, environ)
    if read_line is None:
        read_line = _read_line
    console = _Console(_stdout if out is None else out, _stderr if err is None else err, ())
    try:
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != PROVIDER_NAME:
            console.err(NOT_OPENAI_COMPAT)
            return ERROR_EXIT
        console.secrets = tuple(_secrets(agent_cfg, environ))
        ready = _setup(cfg, agent_cfg, allow_user, environ, console, provider_factory, preflight)
        if ready is None:
            return ERROR_EXIT
        provider, skills = ready
        console.err(CHAT_READY)
        return _chat_loop(console, provider, skills, agent_cfg, read_line, clock)
    except KeyboardInterrupt:
        console.err_quietly(INTERRUPTED)
        return INTERRUPTED_EXIT
    except _OutputFailed:
        return ERROR_EXIT


def _chat_loop(
    console: _Console,
    provider: Provider,
    skills: SkillLibrary,
    agent_cfg: AgentConfig,
    read_line: LineReader,
    clock: Callable[[], float],
) -> int:
    # None: no conversation yet (the next turn starts with build_messages).
    history: Optional[List[Message]] = None
    while True:
        try:
            line = read_line(CHAT_PROMPT)
        except EOFError:
            return OK_EXIT
        except (OSError, UnicodeDecodeError):
            console.err_quietly(INPUT_UNREADABLE)
            return ERROR_EXIT
        if not isinstance(line, str):
            console.err(INPUT_UNREADABLE)
            return ERROR_EXIT
        text = line.strip()
        if not text:
            continue
        if text.startswith("/"):
            if text in EXIT_COMMANDS:
                return OK_EXIT
            if text == HELP_COMMAND:
                for help_line in CHAT_HELP:
                    console.err(help_line)
            elif text == CLEAR_COMMAND:
                history = None
                console.err(CONVERSATION_CLEARED)
            else:
                console.err(UNKNOWN_COMMAND)
            continue
        problem = cli.question_problem(text)
        if problem is not None:
            console.err(f"{PROG} chat: {problem}")
            continue
        if history is None:
            messages = build_messages(text)
        else:
            messages = history + [Message(role=ROLE_USER, content=text)]
        if conversation_too_long(messages):
            console.err(CONVERSATION_TOO_LONG)
            continue
        try:
            result = _turn(console, provider, skills, agent_cfg, messages, clock)
            answer = _answer(result)
            if answer:
                console.out(answer)
            _report_stop(console, result)
        except KeyboardInterrupt:
            # The turn is dropped: the history stays as before the question.
            console.err(INTERRUPTED)
            continue
        except (TypeError, ValueError) as exc:
            console.err(TURN_NOT_STARTED.format(name=type(exc).__name__))
            return ERROR_EXIT
        if console.failed:
            return ERROR_EXIT
        # Every stop reason: the loop guarantees a tool message per tool call.
        history = list(result.messages)
