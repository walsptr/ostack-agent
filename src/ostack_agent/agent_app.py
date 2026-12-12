"""``ostack-agent ask`` and ``chat`` through the in-process agent loop.

When ``config.yaml`` has ``agent: provider: openai-compat``,
``ostack-agent ask QUESTION`` and ``ostack-agent [chat]`` do not start
``claude``: they run bounded turns of
:func:`ostack_agent.agent.loop.run_turn` with the
:class:`~ostack_agent.providers.openai_compat.OpenAICompatProvider`, the
in-process ``ostack`` tool and the shipped skills. With ``agent: provider:
claude-code``, ``ostack-agent ask`` runs one ``claude -p --output-format
stream-json --verbose`` process through :mod:`ostack_agent.claude_runner`
(:func:`run_ask_claude_code`, below) and renders its stream the same way;
``ostack-agent [chat]`` with ``claude-code`` is a line-based chat whose
turns are turns of one :class:`~ostack_agent.claude_runner.ClaudeCodeSession`
(:func:`run_chat_claude_code`). Without
an ``agent:`` section or with an invalid ``config.yaml`` the launcher path
of ``ostack ask`` / ``ostack chat`` runs unchanged (``agent_cli``).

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

``chat`` (both providers) first writes the launch banner on stderr, once,
before the first prompt (:func:`chat_banner`: the lines of
:func:`ostack_agent.tui.banner.banner_lines` with the redacted
:func:`ostack_agent.tui.view.status_line`, :data:`LINE_TIPS` and the width
of the stderr terminal, :data:`BANNER_FALLBACK_COLUMNS` when unknown); its
:data:`LINE_TIPS` line is the one tips line of the chat. stdout never gets
it, ``ask`` and ``eval`` never print it. The status line shows the
configured ``agent.model``; a claude-code chat without one shows the fixed
:data:`CLAUDE_MODEL_CHOSEN` (as ``ostack-agent status``). Right after the status
line it has one ``credential:`` line (:func:`credential_line` of
:func:`chat_credential_role`): the role class of the cloud credential from
ONE call of :data:`credential_probe` per chat (default
:func:`ostack_agent.doctor.probe_credential_role`: the child
``<venv bin>/ostack info credential --json`` of ``doctor``, timeout
:data:`ostack_agent.doctor.BANNER_CREDENTIAL_TIMEOUT`), shown only as the fixed
:data:`CREDENTIAL_ADMIN` (``admin``), ``credential: <class>`` (``member``,
``reader``, ``unknown``) or :data:`CREDENTIAL_UNREADABLE` (no answer); the
chat goes on in every case. The full-screen chat (:mod:`ostack_agent.tui.run`)
shows the same line in its banner, from one call of
:func:`chat_credential_role` after its setup. The same class is set on the
chat's :class:`~ostack_agent.audit.AuditSession` before the first question,
so every ``question`` record of the chat has it (``credential``, M5.5
R4-e7b; ``null`` when the probe had no answer). No other command runs the
probe (``ask`` records ``credential`` ``null``).

``chat`` reads one line at a time (prompt ``> `` on stderr only). The
conversation (``TurnResult.messages`` of the last turn plus the new
question) is kept in memory only; it is refused, never trimmed, above
:data:`MAX_CHAT_MESSAGES` messages or :data:`MAX_CHAT_CHARS` characters.
Slash commands: ``/help``, ``/clear``, ``/export [FILE.md]``, ``/model
[NAME]``, ``/exit``, ``/quit``.

``/model`` prints the active model and the allowlist
(:meth:`AgentConfig.available_models`: ``agent.model``, then
``agent.models``, computed once when the chat starts and unchanged by a
switch). ``/model NAME`` with a listed NAME builds a new provider
through the same factory, ``agent:`` section and key variable with only the
model replaced; the conversation is kept and the ``/export`` header follows
the active model. Any other NAME gets one fixed line (never echoed) and
builds nothing.

``/export`` writes the current conversation (the context of the next turn)
as markdown through :func:`ostack_agent.export.write_export` (new file only,
mode 0600, never overwritten, last path component never a symlink). The
document is :func:`render_markdown` output (system prompt omitted, redacted)
with the provider key and ``base_url`` replaced as well; its header holds
only provider, model, export time and platform. Without a path the file is
``ostack-agent-YYYYMMDDTHHMMSSZ.md`` (UTC) in the current directory; a path
is never echoed and only a leading ``~/`` is expanded. An export error
prints a fixed message and the session goes on.

``ask`` with ``claude-code``: the full launcher preflight (``claude`` on
``PATH``, profile hash, no ``settings.local.json``, never root or
``stack``) runs before any process; the environment is
:func:`ostack_agent.launcher.launch_env` (no OpenStack secret variables)
plus, when ``ostack-agent login`` stored a provider token
(:func:`load_provider_token`), ``CLAUDE_CODE_OAUTH_TOKEN`` set to it (never
in argv; the process environment of ``ostack-agent`` is not changed). The
stored token is also a scrubbed secret of every line shown and of
``/export``. A stored token that cannot be read (unsafe file, no home)
prints :data:`PROVIDER_TOKEN_UNUSABLE` and ``claude`` is not started.
The tools are run by the Claude CLI under ``runtime/claude-settings.json``,
not by the in-process allowlist; this module only displays them. stderr:
one header ``provider: claude-code, model: <model>`` (never the session id
or the cwd), per tool use one line ``> <command>`` (``Bash``) or ``> <tool>
<input summary>`` and per result one line ``  exit ok|error, N lines``.
Absolute paths under the deploy root or ``$HOME`` in the input summary of
a non-``Bash`` tool are shown as ``./...`` and ``~/...``.
stdout: the answer text once, after the run, cleaned and redacted as a
whole. ``--json``: ``text``, ``stop_reason`` (``done``/``error``/
``timeout``), ``steps`` (``num_turns`` of the result) and ``usage``. The
stderr of ``claude`` is discarded by the runner.

``chat`` with ``claude-code``: the same preflight and environment, once
before the first prompt, and one session per chat. The first turn runs
without ``--resume``, every later one resumes the session id of the last
turn that completed (a failed, timed out or interrupted turn, or one whose
``result`` is an error, keeps the previous id). Each turn is rendered like
``ask`` (the header only once per chat). Slash commands: ``/help``,
``/clear`` (forget the session id and the shown history: the next turn
starts a new conversation), ``/export [FILE.md]``, ``/model`` (static:
the model reported by ``claude`` or ``-`` and a fixed line that the Claude
CLI chooses it; no process is started), ``/exit``, ``/quit``. After a turn
in which the model reported by ``claude`` is first known or differs from
the one last shown, one :data:`MODEL_LINE` (cleaned, redacted, path
aliases applied) is written on stderr; the same model again writes
nothing. The spinner of a turn is stopped before its answer is printed.
``/export`` writes what the chat showed, with the same file and path rules
as above: per turn the question, each tool call (the parser's cleaned,
redacted input summary), each tool result (``status: ok|error`` and the
parser's redacted, capped output), the answer as printed and, for a turn
that stopped, the fixed note ``turn stopped (<reason>)``. The deploy root
and ``$HOME`` are written as ``.`` and ``~`` in every field. Never the
session id, the cwd, the ``init`` tool list or the stderr of ``claude``. A
turn interrupted with Ctrl-C is not recorded; above the chat limits the
oldest whole turns are left out (counted as omitted). The header model is
the one ``claude`` reported (``-`` before the first turn).
:func:`setup_claude_session` (preflight, environment, one
:class:`ClosableClaudeSession`) is shared with the full-screen claude-code
chat (``run_tui_claude_code`` in ``tui/run.py``), which closes the
session on every exit path.

Audit log (openai-compat ``ask`` and line ``chat``, M5.4 item 1b): one
:class:`~ostack_agent.audit.AuditSession` per ``ask`` process and per chat
(one random session id, kept across ``/clear`` and ``/model``) on the
``audit`` argument or :func:`new_audit_log`. Each question that is sent is
written as a ``question`` record (provider, active model) before the
provider is asked; each answered tool call as a ``tool`` record
(:func:`audit_argv`, exit code, duration), never its output. Fail-closed: a
question whose record cannot be written is not sent (:data:`AUDIT_QUESTION_FAILED`;
``ask`` exits 1, chat goes on), a failed ``tool`` record stops the turn
(:data:`AUDIT_TOOL_FAILED`, ``error``). ``eval`` never writes it. The
pairing of tool calls and outputs is :class:`AuditToolRecorder`, shared
with the full-screen openai-compat chat (``tui/run.py``,
``tui/controller.py``, M5.4 item 1c), which gets :class:`AuditLog`,
:class:`AuditSession` and :class:`AuditError` from this module.

claude-code ``ask`` and line ``chat`` (M5.4 item 1d) use the same rules:
one session per process/chat (provider ``claude-code``); the question is
recorded after the preflight and before ``claude`` is started (model: the
one ``claude`` reported, else ``agent.model`` or null). ``claude`` runs its
tools itself, so each tool result is recorded afterwards by
:class:`ClaudeAuditRecorder` (:func:`claude_audit_argv`, exit 0/1 from
``is_error``, duration); a failed record closes the stream (``claude`` is
ended and reaped) and stops the turn (``error``). The full-screen
claude-code chat (``tui/run.py``, ``tui/claude_controller.py``, M5.4 item
1e) reuses :class:`ClaudeAuditRecorder` with the same rules.

Exit codes of ``ask``: 0 when the turn is done; 1 when it stopped otherwise
(``max_steps``, ``timeout``, ``error``) with one fixed stderr line, and for
preflight, config and provider setup errors; 2 for an invalid question
(never echoed); 130 on Ctrl-C (no traceback). ``chat``: 0 on EOF,
``/exit`` or ``/quit``; 1 for setup or output errors; 130 on Ctrl-C while
waiting for input (Ctrl-C during a turn drops that turn only).

With ``claude-code``, ``agent_cli`` runs ``ask`` and ``chat`` inside
:class:`ostack_agent.exit_signals.ExitSignals`: a SIGHUP (terminal or SSH
connection closed) or SIGTERM arrives as
:class:`~ostack_agent.exit_signals.SignalInterrupt`, takes the Ctrl-C path
(``claude`` and its process group are ended and reaped, ``interrupted`` on
stderr, written quietly) and ends ``ask`` and the whole ``chat`` with
``128 + signum`` (129, 143).

``ostack-agent eval [NAME ...] [--dir DIR] [--json] [--report]``
(:func:`run_eval_command`, ``openai-compat`` only) runs fixture scenarios
(``<DIR>/<NAME>/scenario.json``, default ``tests/fixtures/eval``) through
:func:`ostack_agent.agent.evaluate.run_eval`: every tool call is answered
from the scenario recordings, no ``ostack`` command is ever run. The file
is read by :func:`read_scenario` (``O_NOFOLLOW`` directory and file,
``O_NONBLOCK``, regular file only, byte cap before strict UTF-8 decoding);
every problem is one fixed line that never shows the path or the file.
stdout: per scenario ``PASS|FAIL <name> | steps N | tool calls N | evidence
real R fake F | stop <reason>`` and its fixed reasons, then ``eval: P/T
passed``; ``--report`` adds the redacted report, ``--json`` prints one
object instead. Exit codes: 0 all passed, 1 a failure or setup error, 2
invalid name or more than :data:`MAX_EVAL_SCENARIOS` scenarios, 130 on
Ctrl-C.

Import direction: only ``agent_cli`` imports this module; no read tool
module, nothing in ``agent/`` and nothing in ``providers/`` may import it.
This module is the only importer of :mod:`ostack_agent.claude_runner`; it
starts no process itself.
"""

import contextlib
import json
import os
import re
import shlex
import stat
import sys
import threading
import time
import unicodedata
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import typer

from ostack_agent import __version__, claude_runner, cli, doctor, launcher, provider_token
from ostack_agent.agent.evaluate import (
    MAX_SCENARIO_CHARS,
    NAME_PATTERN,
    EvalResult,
    Scenario,
    ScenarioError,
    parse_scenario,
    run_eval,
)
from ostack_agent.agent.loop import (
    STOP_DONE,
    STOP_ERROR,
    STOP_TIMEOUT,
    ToolOutput,
    TurnResult,
    run_turn,
)
from ostack_agent.agent.prompt import build_messages
from ostack_agent.agent.provider import (
    LOAD_SKILL_TOOL_NAME,
    OSTACK_TOOL_NAME,
    READ_REFERENCE_TOOL_NAME,
    ROLE_ASSISTANT,
    ROLE_SYSTEM,
    ROLE_TOOL,
    ROLE_USER,
    Message,
    Provider,
    ProviderError,
    TextDelta,
    ToolCall,
    Usage,
)
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.agent.transcript import DEFAULT_TITLE, clean_text, render_markdown
from ostack_agent.audit import AuditError, AuditLog, AuditSession, credential_class
from ostack_agent.config import AgentConfig, Config, ConfigError, load_config
from ostack_agent.exit_signals import SignalInterrupt
from ostack_agent.export import ExportError, write_export
from ostack_agent.providers.claude_code import (
    BASH_TOOL_NAME,
    NOTICE_LOGIN,
    NOTICE_PROVIDER_ERROR,
    NOTICE_USAGE_LIMIT,
    STREAM_ENDED_EARLY,
    ProviderNotice,
    ResultInfo,
    SessionInfo,
    ToolResultView,
    ToolUseView,
)
from ostack_agent.providers.claude_code import PROVIDER_NAME as CLAUDE_CODE_PROVIDER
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
EXPORT_COMMAND = "/export"
MODEL_COMMAND = "/model"
# The longest accepted /export path (characters).
MAX_EXPORT_PATH_CHARS = 4096
EXPORT_DEFAULT_NAME = PROG + "-{stamp}.md"
CHAT_HELP = (
    "commands:",
    "  /help             show this help",
    "  /clear            start a new conversation (the history is dropped)",
    "  /export [FILE.md] write the conversation to a new markdown file (mode 0600,",
    "                    never overwritten; default ostack-agent-<UTC time>.md here)",
    "  /model [NAME]     show the model and the configured ones (agent.model,",
    "                    agent.models), or use NAME from now on (history kept)",
    "  /exit             leave (also /quit or Ctrl-D)",
    "anything else is sent to the agent as a question",
)

CLAUDE_CHAT_HELP = (
    "commands:",
    "  /help             show this help",
    "  /clear            start a new conversation (the session is not resumed)",
    "  /export [FILE.md] write what was shown (tool calls, redacted tool output,",
    "                    answers) to a new markdown file (mode 0600, never",
    "                    overwritten; default ostack-agent-<UTC time>.md here)",
    "  /model            show the model reported by claude (chosen by the Claude",
    "                    CLI; it cannot be changed here)",
    "  /exit             leave (also /quit or Ctrl-D)",
    "anything else is sent to the agent as a question",
)

NOT_OPENAI_COMPAT = f"{PROG}: agent.provider is not {PROVIDER_NAME}"
NOT_CLAUDE_CODE = f"{PROG}: agent.provider is not {CLAUDE_CODE_PROVIDER}"
CLAUDE_RUN_ERROR = "claude-code: the run ended with an error ({subtype})"
# The neutral messages that replace a message of the Claude CLI itself
# (ProviderNotice): fixed ASCII, never the CLI text, a CLI command, a plan,
# a reset time, a URL or a credential.
PROVIDER_LOGIN_MESSAGE = (
    f"{PROG}: provider login is missing or no longer valid; "
    f"run '{PROG} login' (check with '{PROG} status')"
)
PROVIDER_USAGE_LIMIT_MESSAGE = (
    f"{PROG}: provider usage limit reached; try again later or contact the account owner"
)
PROVIDER_ERROR_MESSAGE = f"{PROG}: the provider returned an error; try again later"
NOTICE_MESSAGES = {
    NOTICE_LOGIN: PROVIDER_LOGIN_MESSAGE,
    NOTICE_USAGE_LIMIT: PROVIDER_USAGE_LIMIT_MESSAGE,
    NOTICE_PROVIDER_ERROR: PROVIDER_ERROR_MESSAGE,
}
# The fixed message of a cancelled claude-code turn (for the full-screen chat,
# which must not import the runner itself).
CLAUDE_CANCELLED = claude_runner.CANCELLED
# Environment variable of claude that carries the token stored by
# `ostack-agent login` (claude-code path only; never in argv).
OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105  # nosec B105  # an env variable name
PROVIDER_TOKEN_UNUSABLE = (
    f"{PROG}: the stored provider token cannot be used; "
    f"run '{PROG} logout' and '{PROG} login' again"
)
DROPPED_ENV_NOTICE = (
    "WARNING: not passing {names} to claude; "
    "ostack reads the credential from clouds.yaml (OS_CLOUD)"
)
SKILLS_UNUSABLE = f"{PROG}: the skills directory cannot be used"
TURN_NOT_STARTED = f"{PROG}: cannot start the turn ({{name}})"
TURN_STOPPED = f"{PROG}: turn stopped ({{reason}})"
INTERRUPTED = f"{PROG}: interrupted"
# Fail-closed audit (M5.4 item 1b): fixed lines, never a path or error text.
AUDIT_QUESTION_FAILED = f"{PROG}: audit log unavailable; question not sent"
AUDIT_TOOL_FAILED = f"{PROG}: audit log unavailable; turn stopped"
# The stop message of a claude-code turn ended by a failed ``tool`` record.
AUDIT_STOP_MESSAGE = "audit log unavailable"
# The tips line of the line-based chat banner: the one tips line of the chat.
LINE_TIPS = "/help for commands, /exit to leave"
# The banner width when the width of the stderr terminal is unknown.
BANNER_FALLBACK_COLUMNS = 80
# The credential line of the line-based chat banner (M5.5 R4-e5b): the role
# class from credential_probe; nothing of the probe's child is ever shown.
CREDENTIAL_ADMIN = "credential: admin (read-only enforced by ostack-agent)"
CREDENTIAL_CLASS = "credential: {role}"
CREDENTIAL_UNREADABLE = "credential: unknown (run 'ostack-agent doctor')"
CREDENTIAL_PLAIN_CLASSES = ("member", "reader", "unknown")
UNKNOWN_COMMAND = f"{PROG}: unknown command (type /help)"
# /model: the active model, the allowlist (agent.model + agent.models) and
# the fixed messages. A refused argument is never echoed.
MODEL_LINE = "model: {model}"
MODELS_LINE = "available: {models}"
MODEL_SET = f"{PROG}: model set to {{model}}"
UNKNOWN_MODEL = f"{PROG}: unknown model (type /model to list)"
# The model value of a claude-code chat banner (and of ``ostack-agent
# status``) when agent.model is not set: claude chooses it.
CLAUDE_MODEL_CHOSEN = "chosen by the Claude CLI"
CLAUDE_MODEL_FIXED = f"{PROG}: the model is chosen by the Claude CLI and cannot be changed here"
# The longest printed model list (agent.models holds at most 16 names of at
# most 128 characters).
MAX_MODELS_LINE_CHARS = 2400
CONVERSATION_TOO_LONG = f"{PROG}: conversation too long; use /clear"
CONVERSATION_CLEARED = f"{PROG}: conversation cleared"
INPUT_UNREADABLE = f"{PROG}: cannot read input"
NOTHING_TO_EXPORT = f"{PROG}: nothing to export"
EXPORT_BAD_PATH = f"{PROG}: export: invalid file name"
EXPORT_FAILED = f"{PROG}: export: cannot write file"
EXPORTED = f"{PROG}: transcript exported ({{count}} messages)"
# `/copy FILE.md` of the full-screen chat (tui.controller.copy_answer).
COPY_BAD_PATH = f"{PROG}: copy: invalid file name"
COPY_FAILED = f"{PROG}: copy: cannot write file"
COPIED_FILE = f"{PROG}: last answer copied to a new file ({{count}} lines)"
COPY_PREFIX = f"{PROG}: copy: "
EXPORT_ERROR_PREFIX = "export: "
SESSION_NOT_STARTED = f"{PROG}: cannot start the session ({{name}})"
SESSION_CLOSED = "claude-code: the session is closed"
UNKNOWN_TOOL_LINE = "> (unknown tool)"
INVALID_ARGUMENTS = "(invalid arguments)"
# `ostack-agent ask`: the prefix of a progress line on stderr (assistant
# text that was followed by a tool call or tool use, so not the answer).
PROGRESS_PREFIX = "  ... "
# claude-code /export: the argument key of a recorded tool call, the first
# line of a recorded tool result and the note of a turn that stopped.
CLAUDE_EXPORT_INPUT_KEY = "input"
CLAUDE_EXPORT_STATUS = "status: {status}\n"
CLAUDE_EXPORT_STOPPED = "turn stopped ({reason})"

Writer = Callable[[str], None]
LineReader = Callable[[str], str]
Clock = Callable[[], datetime]
ProviderFactory = Callable[[AgentConfig, Mapping[str, str]], Provider]
ModelProvider = Callable[[str], Provider]
AgentPreflightFn = Callable[[Optional[str], Optional[str]], launcher.AgentPreflight]
ClaudePreflightFn = Callable[[Optional[str], Optional[str]], launcher.Preflight]

# Dependency injection points of the claude-code path, looked up at call
# time. tests/conftest.py replaces claude_popen with one that fails hard, so
# no test ever starts a real claude; nothing else should replace them.
claude_preflight: ClaudePreflightFn = launcher.preflight
claude_popen: Optional[Callable[..., Any]] = None


def default_credential_probe() -> Optional[str]:
    """The role class of the cloud credential (:func:`doctor.probe_credential_role`)."""
    return doctor.probe_credential_role()


# The credential probe of the chat banners, called once per chat and
# looked up at call time; tests/conftest.py replaces it with one that runs
# no process.
credential_probe: Callable[[], Optional[str]] = default_credential_probe


def credential_line(role: Optional[str]) -> str:
    """The fixed banner line of a role class; anything but a known class is unreadable."""
    if role == "admin":
        return CREDENTIAL_ADMIN
    if isinstance(role, str) and role in CREDENTIAL_PLAIN_CLASSES:
        return CREDENTIAL_CLASS.format(role=role)
    return CREDENTIAL_UNREADABLE


def chat_credential_role() -> Optional[str]:
    """The role class from one call of :data:`credential_probe`, or None.

    Only exactly one of :data:`ostack_agent.audit.CREDENTIAL_CLASSES` is
    returned; anything else, or a probe that raises (other than
    ``KeyboardInterrupt``), is None: the chat always goes on. The chat makes
    both its banner line (:func:`credential_line`) and the ``credential`` of
    its audit session from this one value.
    """
    try:
        role = credential_probe()
    except Exception:  # the probe must never stop the chat
        return None
    return credential_class(role)


def load_provider_token() -> Optional[str]:
    """The token stored by ``ostack-agent login``, None when there is none.

    Raises :class:`ostack_agent.provider_token.TokenError` (fixed message)
    when a stored token cannot be read safely. Only the claude-code path
    calls it (looked up at call time; tests/conftest.py replaces it).
    """
    return provider_token.load_token()


def new_audit_log() -> AuditLog:
    """The default audit log of ``ask``/``chat`` (looked up at call time;
    tests/conftest.py replaces it with one under a temporary home)."""
    return AuditLog()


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


def audit_argv(call: ToolCall) -> List[Any]:
    """The ``argv`` of the audit ``tool`` record of one tool call.

    ``["ostack", *argv]`` for ``ostack`` with arguments exactly
    ``{"argv": [...]}``, ``[name, value]`` for ``load_skill``/
    ``read_reference`` with their single string argument, else ``[name]``
    (invalid arguments or unknown tool: no value). The audit module redacts
    and caps every element.
    """
    if call.name == OSTACK_TOOL_NAME:
        argv = _single_str(call.arguments, "argv")
        if isinstance(argv, list):
            return [OSTACK_TOOL_NAME, *argv]
    elif call.name in (LOAD_SKILL_TOOL_NAME, READ_REFERENCE_TOOL_NAME):
        key = "name" if call.name == LOAD_SKILL_TOOL_NAME else "path"
        value = _single_str(call.arguments, key)
        if type(value) is str:
            return [call.name, value]
    return [call.name]


def audit_question(console: "Console", audit: AuditSession, model: Any, question: str) -> bool:
    """Write the ``question`` record; False (one fixed stderr line) when it fails."""
    try:
        audit.question(model, question)
    except AuditError:
        console.err(AUDIT_QUESTION_FAILED)
        return False
    return True


class AuditToolRecorder:
    """Pairs the tool calls of one turn with their outputs for the audit log.

    Give every ``on_event`` event of one turn to :meth:`on_event` (after it
    was shown). Each :class:`ToolOutput` of a seen :class:`ToolCall` is
    written as one ``tool`` record (:func:`audit_argv`, the exit code and
    the duration; never the output). The duration is measured with
    ``clock`` (the clock of the turn) up to the output, from the later of
    the call event and the previous event of the turn: the calls of one
    step run one after the other once the step has streamed, so a call
    never counts the stream tail or the calls before it. A call without an
    output (turn cancelled) is never written. A failed write calls
    ``on_failure()`` and raises the :class:`AuditError` again, so the loop
    stops the turn (``error``) and runs no further tool. One recorder per
    turn, used by one thread.
    """

    def __init__(
        self,
        session: AuditSession,
        clock: Callable[[], float],
        on_failure: Callable[[], None],
    ) -> None:
        self._session = session
        self._clock = clock
        self._on_failure = on_failure
        # Tool calls seen but not answered yet, in order: (id, argv).
        self._started: List[Tuple[str, List[Any]]] = []
        # Clock reading at the end of the last event handled.
        self._last_event = 0.0

    def on_event(self, event: Any) -> None:
        """Note a tool call, or write the record of a tool output (see class doc)."""
        if isinstance(event, ToolCall):
            self._started.append((event.id, audit_argv(event)))
        elif isinstance(event, ToolOutput):
            self._record(event)
        self._last_event = self._clock()

    def _record(self, output: ToolOutput) -> None:
        ids = [call_id for call_id, _argv in self._started]
        if output.tool_call_id not in ids:
            return
        _call_id, argv = self._started.pop(ids.index(output.tool_call_id))
        try:
            self._session.tool(argv, output.exit_code, self._clock() - self._last_event)
        except AuditError:
            self._on_failure()
            raise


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


def progress_line(text: str, secrets: Sequence[str] = ()) -> str:
    """The stderr line of one progress text ("" when it is blank after cleaning).

    The text is cleaned, redacted and cut by :func:`display_line` so the
    whole line, prefix included, is at most :data:`MAX_LINE_CHARS` long.
    """
    shown = display_line(text, MAX_LINE_CHARS - len(PROGRESS_PREFIX), secrets)
    return PROGRESS_PREFIX + shown if shown.strip() else ""


def tool_output_line(output: ToolOutput) -> str:
    """The stderr line of one tool result: exit code and line count only."""
    count = len(output.output.splitlines()) if isinstance(output.output, str) else 0
    return f"  exit_code {int(output.exit_code)}, {count} lines"


def agent_secrets(agent_cfg: AgentConfig, environ: Mapping[str, str]) -> List[str]:
    """The values replaced with ``***`` in every output: provider key and ``base_url``.

    The key is the value of ``agent.api_key_env`` in ``environ`` (skipped
    when shorter than :data:`MIN_SCRUB_CHARS`); longest first.
    """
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


class OutputFailed(Exception):
    """Writing to stdout or stderr failed (for example a broken pipe).

    Raised by :class:`Console`; the callers end the command with exit code 1.
    """


class Console:
    """The two output streams with the last-layer scrub and failure tracking.

    :attr:`spinner` (line-mode chat only, set for one turn by
    :func:`turn_spinner`): every write first erases the spinner line, under
    the same lock as its redraw.
    """

    def __init__(self, out: Writer, err: Writer, secrets: Sequence[str]) -> None:
        self._out = out
        self._err = err
        self.secrets: Tuple[str, ...] = tuple(secrets)
        self.failed = False
        # A tui.line_spinner.LineSpinner (not imported here: lazy import only).
        self.spinner: Optional[Any] = None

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
        except OutputFailed:
            pass

    def _write(self, writer: Writer, text: str) -> None:
        if self.failed:
            raise OutputFailed()
        spinner = self.spinner
        try:
            if spinner is None:
                writer(_scrub(text, self.secrets))
            else:
                with spinner.hold():
                    writer(_scrub(text, self.secrets))
        except OSError:
            # BrokenPipeError and other write errors: never a traceback.
            self.failed = True
            raise OutputFailed() from None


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


def write_stderr(text: str) -> None:
    """Default stderr writer: one line; on a write error stderr is silenced, then re-raised."""
    try:
        typer.echo(text, err=True, color=False)
    except OSError:
        _silence(sys.stderr)
        raise


Columns = Callable[[], int]


def stderr_columns() -> int:
    """Width of the terminal on stderr; :data:`BANNER_FALLBACK_COLUMNS` when unknown."""
    try:
        return os.get_terminal_size(sys.stderr.fileno()).columns
    except (AttributeError, ValueError, OSError):  # no stderr, closed, not a terminal
        return BANNER_FALLBACK_COLUMNS


# Makes the tui.line_spinner.LineSpinner of one turn, or None.
SpinnerFactory = Callable[[], Optional[Any]]


def _raw_stderr(text: str) -> None:
    """Spinner writer: ``text`` on stderr as is (no newline), flushed."""
    sys.stderr.write(text)
    sys.stderr.flush()


def _stderr_isatty() -> bool:
    return sys.stderr.isatty()


def default_line_spinner() -> Optional[Any]:
    """The spinner of a line-mode chat turn: stderr on a terminal, ``TERM`` not dumb."""
    # Imported here only: the line-based chat is the one user of tui.line_spinner.
    from ostack_agent.tui.line_spinner import make_line_spinner

    return make_line_spinner(_raw_stderr, stderr_columns, isatty=_stderr_isatty, environ=os.environ)


def _spinner_factory(
    spinner_factory: Optional[SpinnerFactory], err: Optional[Writer]
) -> Optional[SpinnerFactory]:
    """The given factory; else the default one only with the default stderr writer."""
    if spinner_factory is not None:
        return spinner_factory
    return default_line_spinner if err is None else None


@contextlib.contextmanager
def turn_spinner(console: Console, factory: Optional[SpinnerFactory]) -> Iterator[None]:
    """Show a spinner on stderr during one chat turn (when ``factory`` makes one).

    Started on entry, stopped and erased on every exit (also exceptions);
    :attr:`Console.spinner` is set only in between.
    """
    spinner = factory() if factory is not None else None
    if spinner is None:
        yield
        return
    console.spinner = spinner
    try:
        spinner.start()
        yield
    finally:
        spinner.stop()
        console.spinner = None


def end_turn_spinner(console: Console) -> None:
    """Stop and erase the spinner of the running turn now (no-op without one).

    :func:`turn_spinner` stops it again on exit (``stop`` is idempotent).
    """
    spinner, console.spinner = console.spinner, None
    if spinner is not None:
        spinner.stop()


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
        raise OutputFailed() from None
    line = sys.stdin.readline(MAX_INPUT_CHARS)
    if line == "":
        raise EOFError
    if not line.endswith("\n") and len(line) >= MAX_INPUT_CHARS:
        while True:
            rest = sys.stdin.readline(MAX_INPUT_CHARS)
            if rest == "" or rest.endswith("\n"):
                break
    return line.rstrip("\r\n")


def _read_input(console: Console, read_line: LineReader) -> Tuple[Optional[str], int]:
    """One chat input line, or ``(None, exit code)`` at EOF or on a read error."""
    try:
        line = read_line(CHAT_PROMPT)
    except EOFError:
        return None, OK_EXIT
    except (OSError, UnicodeDecodeError):
        console.err_quietly(INPUT_UNREADABLE)
        return None, ERROR_EXIT
    if not isinstance(line, str):
        console.err(INPUT_UNREADABLE)
        return None, ERROR_EXIT
    return line, OK_EXIT


def _error_line(console: Console, exc: BaseException) -> str:
    return f"{PROG}: " + console.line(str(exc), limit=MAX_LINE_CHARS * 2)


def answer_text(raw: str) -> str:
    """The answer as printed: cleaned, then redacted as a whole; blank -> ""."""
    text = redact_text(clean_text(raw)).strip("\n")
    return text if text.strip() else ""


def _answer(result: TurnResult) -> str:
    return answer_text(result.text)


def setup_agent(
    cfg: Config,
    agent_cfg: AgentConfig,
    allow_user: Optional[str],
    environ: Mapping[str, str],
    console: Console,
    provider_factory: ProviderFactory,
    preflight: AgentPreflightFn,
    *,
    header: bool = True,
) -> Optional[Tuple[Provider, SkillLibrary]]:
    """Preflight, provider and skills, then the header; None on failure.

    Every failure writes one fixed (scrubbed) line to ``console.err``;
    nothing is sent to the provider. ``header=False`` leaves out the
    ``provider: ..., model: ...`` line (the full-screen chat shows a status
    bar instead).
    """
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

    if header:
        console.err(f"provider: {PROVIDER_NAME}, model: " + console.line(agent_cfg.model or ""))
    return provider, skills


def _turn(
    console: Console,
    provider: Provider,
    skills: SkillLibrary,
    agent_cfg: AgentConfig,
    messages: Sequence[Message],
    clock: Callable[[], float],
    progress: bool = False,
    audit: Optional[AuditSession] = None,
) -> TurnResult:
    """One turn with the tool lines on stderr (TypeError/ValueError if not started).

    With ``progress`` (``ask`` only) the text of a step that is followed by
    a tool call is printed on stderr as one :func:`progress_line` before
    the first tool call line of that step; the text of the last step (the
    answer) is never printed here.

    With ``audit`` every tool call that gets a :class:`ToolOutput` is
    written as one ``tool`` record by an :class:`AuditToolRecorder` with
    the same ``clock``. A failed write prints :data:`AUDIT_TOOL_FAILED` and
    raises in the callback, so the loop stops the turn (``error``) and runs
    no further tool.
    """
    pending: List[str] = []
    recorder = (
        None
        if audit is None
        else AuditToolRecorder(audit, clock, lambda: console.err(AUDIT_TOOL_FAILED))
    )

    def flush() -> None:
        if pending:
            line = progress_line("".join(pending), console.secrets)
            del pending[:]
            if line:
                console.err(line)

    def on_event(event: Any) -> None:
        if isinstance(event, ToolCall):
            flush()
            console.err(tool_call_line(event, console.secrets))
        elif isinstance(event, ToolOutput):
            flush()
            console.err(tool_output_line(event))
        elif progress and isinstance(event, TextDelta):
            # Kept until the step shows whether it calls a tool.
            pending.append(event.text)
        # Otherwise TextDelta is not printed live; the answer is redacted at the end.
        if recorder is not None:
            recorder.on_event(event)

    return run_turn(
        provider,
        messages,
        max_steps=agent_cfg.max_steps,
        timeout_s=agent_cfg.timeout_s,
        clock=clock,
        on_event=on_event,
        skills=skills,
    )


def _report_stop(console: Console, result: TurnResult) -> None:
    """The fixed stderr line of a turn that did not finish (nothing when done)."""
    if result.stop_reason == STOP_DONE:
        return
    line = TURN_STOPPED.format(reason=result.stop_reason)
    if result.error:
        line += ": " + console.line(result.error)
    console.err(line)


def resolve_defaults(
    provider_factory: Optional[ProviderFactory],
    preflight: Optional[AgentPreflightFn],
    environ: Optional[Mapping[str, str]],
) -> Tuple[ProviderFactory, AgentPreflightFn, Mapping[str, str]]:
    """The defaults of the openai-compat setup for every argument that is None.

    ``OpenAICompatProvider.from_config``, :func:`launcher.agent_preflight`
    and ``os.environ``, looked up at call time so tests can replace them.
    """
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
    audit: Optional[AuditLog] = None,
) -> int:
    """Answer one question with the agent loop; return the exit code.

    ``provider_factory`` defaults to ``OpenAICompatProvider.from_config``,
    ``preflight`` to :func:`ostack_agent.launcher.agent_preflight`,
    ``out``/``err`` to stdout/stderr and ``audit`` to :func:`new_audit_log`
    (all looked up at call time, so tests can replace them). The question
    is written to the audit log (one new session id) before it is sent; when
    that fails nothing is sent and the exit code is 1.
    """
    provider_factory, preflight, environ = resolve_defaults(provider_factory, preflight, environ)
    console = Console(_stdout if out is None else out, write_stderr if err is None else err, ())
    try:
        problem = cli.question_problem(question)
        if problem is not None:
            console.err(f"{PROG} ask: {problem}")
            return USAGE_EXIT
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != PROVIDER_NAME:
            console.err(NOT_OPENAI_COMPAT)
            return ERROR_EXIT
        console.secrets = tuple(agent_secrets(agent_cfg, environ))
        session = AuditSession(audit if audit is not None else new_audit_log(), PROVIDER_NAME)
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
            session,
        )
    except KeyboardInterrupt:
        console.err_quietly(INTERRUPTED)
        return INTERRUPTED_EXIT
    except OutputFailed:
        return ERROR_EXIT
    return ERROR_EXIT if console.failed else code


def _ask(
    cfg: Config,
    agent_cfg: AgentConfig,
    question: str,
    json_out: bool,
    allow_user: Optional[str],
    environ: Mapping[str, str],
    console: Console,
    provider_factory: ProviderFactory,
    preflight: AgentPreflightFn,
    clock: Callable[[], float],
    audit: AuditSession,
) -> int:
    ready = setup_agent(cfg, agent_cfg, allow_user, environ, console, provider_factory, preflight)
    if ready is None:
        return ERROR_EXIT
    provider, skills = ready
    if not audit_question(console, audit, agent_cfg.model, question):
        return ERROR_EXIT
    try:
        result = _turn(
            console,
            provider,
            skills,
            agent_cfg,
            build_messages(question),
            clock,
            progress=True,
            audit=audit,
        )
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


def claude_code_config() -> Optional[Config]:
    """The config when ``ostack-agent ask`` uses the claude-code session, else None.

    None also for an invalid ``config.yaml`` (the launcher path of ``ostack
    ask`` then reports the error).
    """
    try:
        cfg = load_config()
    except ConfigError:
        return None
    if cfg.agent is None or cfg.agent.provider != CLAUDE_CODE_PROVIDER:
        return None
    return cfg


PathAliases = Tuple[Tuple[str, str], ...]


def path_aliases(deploy_root: Optional[str], home: Optional[str]) -> PathAliases:
    """``(prefix, alias)`` pairs for tool lines: deploy root -> ``.``, home -> ``~``.

    The deploy root comes first (it is usually under the home directory).
    Empty, relative and ``/`` prefixes are skipped.
    """
    aliases: List[Tuple[str, str]] = []
    for prefix, alias in ((deploy_root, "."), (home, "~")):
        if not isinstance(prefix, str):
            continue
        prefix = prefix.rstrip("/")
        if prefix.startswith("/") and all(prefix != known for known, _ in aliases):
            aliases.append((prefix, alias))
    return tuple(aliases)


# A path prefix is replaced only where a path starts (not after a word
# character, ".", "/" or "-") and where it ends a path component (so
# /x/home/op and /home/op2 are left alone).
_PREFIX_START = r"(?<![\w./-])"
_PREFIX_END = r"(?![^/\s\"'`,;:)}\]])"


def alias_paths(text: str, aliases: PathAliases) -> str:
    """``text`` with each alias prefix (:func:`path_aliases`) replaced."""
    for prefix, alias in aliases:
        text = re.sub(_PREFIX_START + re.escape(prefix) + _PREFIX_END, alias, text)
    return text


def tool_use_line(view: ToolUseView, secrets: Sequence[str] = (), aliases: PathAliases = ()) -> str:
    """The stderr line of one tool use run by ``claude`` (display only).

    ``Bash`` shows its command (``> ostack info server ...``); any other
    tool shows its name and its JSON input summary, with the ``aliases``
    (:func:`path_aliases`) applied to absolute paths.
    """
    if view.name == BASH_TOOL_NAME:
        shown = view.summary
    else:
        shown = f"{view.name} {alias_paths(view.summary, aliases)}"
    return display_line(f"> {shown}", secrets=secrets)


def tool_result_line(view: ToolResultView) -> str:
    """The stderr line of one tool result: ok/error and line count only."""
    count = len(view.output.splitlines()) if isinstance(view.output, str) else 0
    return f"  exit {'error' if view.is_error else 'ok'}, {count} lines"


def chat_banner(
    console: Console,
    columns: Optional[Columns],
    cfg: Config,
    provider: str,
    model: Optional[str],
    secrets: Sequence[str] = (),
    aliases: PathAliases = (),
    credential: Optional[str] = None,
) -> None:
    """Write the launch banner of the line-based chat on stderr (see module doc).

    The status is :func:`ostack_agent.tui.view.status_line` (cleaned,
    redacted, ``secrets`` replaced) with the ``aliases`` applied; ``columns``
    (default :func:`stderr_columns`) gives the width, any failure of it the
    fallback width. ``credential`` (a fixed line of :func:`credential_line`)
    is written right after the status line; None writes no such line.
    """
    # Imported here only: tui.view imports this module, and tui.banner is the
    # one pure banner shared with the full-screen chat.
    from ostack_agent.tui.banner import banner_lines
    from ostack_agent.tui.view import status_line

    try:
        width = (stderr_columns if columns is None else columns)()
    except Exception:  # a broken width source must never stop the chat
        width = BANNER_FALLBACK_COLUMNS
    status = alias_paths(status_line(cfg.platform, cfg.cloud, provider, model, secrets), aliases)
    for line in banner_lines(__version__, status, width, LINE_TIPS, credential):
        console.err(line)


def interrupted_exit(exc: KeyboardInterrupt) -> int:
    """130 for Ctrl-C; ``128 + signum`` for a SIGHUP/SIGTERM turned into an interrupt."""
    return exc.exit_code if isinstance(exc, SignalInterrupt) else INTERRUPTED_EXIT


def run_ask_claude_code(
    cfg: Config,
    question: str,
    *,
    json_out: bool = False,
    allow_user: Optional[str] = None,
    out: Optional[Writer] = None,
    err: Optional[Writer] = None,
    preflight: Optional[ClaudePreflightFn] = None,
    popen: Optional[Callable[..., Any]] = None,
    clock: Callable[[], float] = time.monotonic,
    audit: Optional[AuditLog] = None,
) -> int:
    """Answer one question through one ``claude`` stream-json run; return the exit code.

    ``preflight`` defaults to :data:`claude_preflight` (the full
    :func:`ostack_agent.launcher.preflight`), ``popen`` to
    :data:`claude_popen` (the runner's default process starter when None),
    ``out``/``err`` to stdout/stderr and ``audit`` to :func:`new_audit_log`,
    all looked up at call time. The question is written to the audit log
    (one new session id) before ``claude`` is started; when that fails
    nothing is started and the exit code is 1. ``clock`` measures the tool
    durations of the audit log.
    """
    if preflight is None:
        preflight = claude_preflight
    if popen is None:
        popen = claude_popen
    console = Console(_stdout if out is None else out, write_stderr if err is None else err, ())
    try:
        problem = cli.question_problem(question)
        if problem is not None:
            console.err(f"{PROG} ask: {problem}")
            return USAGE_EXIT
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != CLAUDE_CODE_PROVIDER:
            console.err(NOT_CLAUDE_CODE)
            return ERROR_EXIT
        session = AuditSession(
            audit if audit is not None else new_audit_log(), CLAUDE_CODE_PROVIDER
        )
        code = _ask_claude_code(
            cfg,
            agent_cfg,
            question,
            json_out,
            allow_user,
            console,
            preflight,
            popen,
            clock,
            session,
        )
    except KeyboardInterrupt as exc:
        # The stream is closed by contextlib.closing: claude is reaped.
        console.err_quietly(INTERRUPTED)
        return interrupted_exit(exc)
    except OutputFailed:
        return ERROR_EXIT
    return ERROR_EXIT if console.failed else code


class ClaudeTurn:
    """What one ``claude`` run reported (the answer is shown only at the end).

    :meth:`add` collects the stream items (the line-based chat and the
    full-screen chat share it): the answer texts, the summed usage, the
    ``result`` and, for ``/export``, each tool use and result as
    :class:`Message` items (only the summary and output already cleaned,
    redacted and capped by the parser, with the deploy root and ``$HOME``
    aliased by :func:`path_aliases`, for every tool).
    """

    def __init__(self) -> None:
        self.texts: List[str] = []
        # Index in ``texts`` of the first text after the last tool use.
        self.final_start = 0
        self.usage = Usage()
        self.result: Optional[ResultInfo] = None
        self.error: Optional[str] = None
        # The neutral message of the first ProviderNotice (None without one).
        self.notice: Optional[str] = None
        # /export: the tool calls and results as shown.
        self.tools: List[Message] = []

    def add(self, item: Any, aliases: PathAliases) -> None:
        """Record one stream item (:class:`SessionInfo` and others are ignored).

        After a :class:`ProviderNotice` no text or tool item is recorded:
        nothing of that run is an answer.
        """
        if isinstance(item, ProviderNotice):
            if self.notice is None:
                self.notice = NOTICE_MESSAGES.get(item.kind, PROVIDER_ERROR_MESSAGE)
        elif self.notice is not None and isinstance(item, (ToolUseView, ToolResultView, TextDelta)):
            return
        elif isinstance(item, ToolUseView):
            self.tools.append(claude_tool_call_message(item, aliases))
            self.final_start = len(self.texts)
        elif isinstance(item, ToolResultView):
            self.tools.append(claude_tool_result_message(item, aliases))
        elif isinstance(item, TextDelta):
            self.texts.append(item.text)
        elif isinstance(item, Usage):
            self.usage = self.usage + item
        elif isinstance(item, ResultInfo):
            self.result = item

    def raw_answer(self) -> str:
        """The answer texts joined as the line-based chat joins them."""
        return "\n\n".join(self.texts)

    def progress_texts(self) -> List[str]:
        """The texts received since the last tool use (not yet known to be the answer)."""
        return self.texts[self.final_start :]

    def final_answer(self) -> str:
        """The answer of ``ask``: the texts after the last tool use, joined.

        Without any tool use this is :meth:`raw_answer`. When no text
        follows the last tool use, the last text received is the answer
        (it is never lost); without any text it is "".
        """
        tail = self.progress_texts()
        if tail:
            return "\n\n".join(tail)
        return self.texts[-1] if self.texts else ""

    def stop(self) -> Tuple[str, Optional[str]]:
        """Stop reason and its fixed message (None when done).

        A timeout or a cancel keeps its own message; otherwise the neutral
        message of a :class:`ProviderNotice` wins over every other error
        (exit status, error ``result``, stream ended early).
        """
        if self.error in (claude_runner.TIMED_OUT, claude_runner.CANCELLED):
            reason = STOP_TIMEOUT if self.error == claude_runner.TIMED_OUT else STOP_ERROR
            return reason, self.error
        if self.notice is not None:
            return STOP_ERROR, self.notice
        if self.error is not None:
            reason = STOP_TIMEOUT if self.error == claude_runner.TIMED_OUT else STOP_ERROR
            return reason, self.error
        if self.result is None:
            return STOP_ERROR, STREAM_ENDED_EARLY
        if self.result.is_error:
            return STOP_ERROR, CLAUDE_RUN_ERROR.format(subtype=self.result.subtype)
        return STOP_DONE, None

    def messages(
        self, question: str, text: str, stop_reason: str, aliases: PathAliases
    ) -> List[Message]:
        """The ``/export`` messages of this turn.

        The question, the tool calls and results as recorded, ``text`` (the
        answer as shown) and, for a turn that stopped, the fixed note
        ``turn stopped (<reason>)`` (never the raw error output); paths
        aliased.
        """
        messages = [Message(role=ROLE_USER, content=alias_paths(question, aliases))]
        messages.extend(self.tools)
        if text:
            messages.append(Message(role=ROLE_ASSISTANT, content=alias_paths(text, aliases)))
        if stop_reason != STOP_DONE:
            note = CLAUDE_EXPORT_STOPPED.format(reason=stop_reason)
            messages.append(Message(role=ROLE_ASSISTANT, content=note))
        return messages


def claude_tool_call_message(view: ToolUseView, aliases: PathAliases) -> Message:
    """The ``/export`` message of one tool use (summary only, paths aliased)."""
    summary = alias_paths(view.summary, aliases)
    call = ToolCall(id=view.id, name=view.name, arguments={CLAUDE_EXPORT_INPUT_KEY: summary})
    return Message(role=ROLE_ASSISTANT, content="", tool_calls=(call,))


def claude_tool_result_message(view: ToolResultView, aliases: PathAliases) -> Message:
    """The ``/export`` message of one tool result (status line + output, aliased)."""
    status = CLAUDE_EXPORT_STATUS.format(status="error" if view.is_error else "ok")
    return Message(
        role=ROLE_TOOL,
        content=status + alias_paths(view.output, aliases),
        tool_call_id=view.tool_use_id,
    )


def stops_turn(item: Any) -> bool:
    """True for a ``result`` that is an error or a message of the CLI itself.

    The chat stops the turn there (nothing after a :class:`ProviderNotice`
    is shown).
    """
    return isinstance(item, ProviderNotice) or (isinstance(item, ResultInfo) and item.is_error)


def claude_audit_argv(view: ToolUseView) -> List[Any]:
    """The ``argv`` of the audit ``tool`` record of one tool use run by ``claude``.

    For ``Bash`` the tokens of its command (``shlex.split`` of the parser's
    cleaned, redacted summary) when that split works and gives at least one
    token; otherwise ``[name, summary]``. The audit module redacts and caps
    every element again.
    """
    if view.name == BASH_TOOL_NAME:
        try:
            tokens = shlex.split(view.summary)
        except ValueError:
            tokens = []
        if tokens:
            return list(tokens)
    return [view.name, view.summary]


class ClaudeAuditRecorder:
    """Pairs the tool uses of one ``claude`` turn with their results for the audit log.

    Give every stream item of one turn to :meth:`on_item` (after it was
    shown). Each :class:`ToolResultView` of a seen :class:`ToolUseView`
    (matched by id, first in first out) is written as one ``tool`` record:
    :func:`claude_audit_argv`, exit 0 (``is_error`` False) or 1 (True; the
    stream does not carry an exit code) and the duration, never the output.
    The duration is measured with ``clock`` up to the result, from the
    later of the tool use and the previous result of the turn (the CLI
    runs the tools of one message one after the other). A tool use without
    a result (turn stopped) is never written, and nothing after a
    :class:`ProviderNotice` (as :meth:`ClaudeTurn.add`). A failed write
    calls ``on_failure()`` and raises the :class:`AuditError` again, so the
    caller closes the stream (``claude`` is ended and reaped) and runs no
    further tool. One recorder per turn, used by one thread.
    """

    def __init__(
        self,
        session: AuditSession,
        clock: Callable[[], float],
        on_failure: Callable[[], None],
    ) -> None:
        self._session = session
        self._clock = clock
        self._on_failure = on_failure
        # Tool uses seen but not answered yet, in order: (id, argv, clock reading).
        self._started: List[Tuple[str, List[Any], float]] = []
        # Clock reading at the last result written.
        self._last_result: Optional[float] = None
        self._stopped = False

    def on_item(self, item: Any) -> None:
        """Note a tool use, or write the record of a tool result (see class doc)."""
        if self._stopped:
            return
        if isinstance(item, ProviderNotice):
            self._stopped = True
        elif isinstance(item, ToolUseView):
            self._started.append((item.id, claude_audit_argv(item), self._clock()))
        elif isinstance(item, ToolResultView):
            self._record(item)

    def _record(self, result: ToolResultView) -> None:
        ids = [use_id for use_id, _argv, _start in self._started]
        if result.tool_use_id not in ids:
            return
        _use_id, argv, start = self._started.pop(ids.index(result.tool_use_id))
        now = self._clock()
        if self._last_result is not None:
            start = max(start, self._last_result)
        self._last_result = now
        try:
            self._session.tool(argv, 1 if result.is_error else 0, now - start)
        except AuditError:
            self._on_failure()
            raise


class _ClaudeRenderer:
    """Prints the stream items of ``claude`` runs on stderr (one per ask/chat).

    The ``provider: ..., model: ...`` header is printed for the first
    :class:`SessionInfo` only, so a chat shows it once; :attr:`model` keeps
    the cleaned model name of the last one (None until then). Everything
    else is collected by :meth:`ClaudeTurn.add`.
    """

    def __init__(self, console: Console, aliases: PathAliases, progress: bool = False) -> None:
        self.console = console
        self.aliases = aliases
        # ``ask`` only: texts followed by a tool use go to stderr as progress lines.
        self.progress = progress
        self.header_shown = False
        self.model: Optional[str] = None

    def render(
        self,
        stream: Any,
        turn: ClaudeTurn,
        stop_on_error_result: bool = False,
        audit: Optional[ClaudeAuditRecorder] = None,
    ) -> None:
        """Print ``stream`` on stderr and collect the rest into ``turn``.

        With ``stop_on_error_result`` the iteration stops at a ``result``
        that is an error or a :class:`ProviderNotice`, so the caller's
        ``close()`` ends the turn early and the session keeps the id of the
        last turn that completed. ``audit`` gets every item after it was
        shown; its :class:`AuditError` stops the iteration (raised to the
        caller, which closes the stream).
        """
        console = self.console
        for item in stream:
            if isinstance(item, SessionInfo):
                # Never the session id or the cwd.
                self.model = console.line(item.model)
                if not self.header_shown:
                    console.err(f"provider: {CLAUDE_CODE_PROVIDER}, model: " + self.model)
                    self.header_shown = True
            elif isinstance(item, ToolUseView):
                if self.progress:
                    for text in turn.progress_texts():
                        line = progress_line(text, console.secrets)
                        if line:
                            console.err(line)
                console.err(tool_use_line(item, console.secrets, self.aliases))
            elif isinstance(item, ToolResultView):
                console.err(tool_result_line(item))
            turn.add(item, self.aliases)
            if audit is not None:
                audit.on_item(item)
            if stop_on_error_result and stops_turn(item):
                return


def claude_audit_recorder(
    console: Console, audit: Optional[AuditSession], clock: Callable[[], float]
) -> Optional[ClaudeAuditRecorder]:
    """The audit recorder of one claude-code turn (None without ``audit``).

    A failed ``tool`` record prints :data:`AUDIT_TOOL_FAILED`.
    """
    if audit is None:
        return None
    return ClaudeAuditRecorder(audit, clock, lambda: console.err(AUDIT_TOOL_FAILED))


def _render_audited(
    renderer: _ClaudeRenderer,
    stream: Any,
    turn: ClaudeTurn,
    recorder: Optional[ClaudeAuditRecorder],
    stop_on_error_result: bool = False,
) -> None:
    """Render one turn; runner/parser errors and a failed audit record stop it.

    Call inside ``contextlib.closing(stream)``: the stream is then closed
    (``claude`` ended and reaped) and the turn stops with ``error``.
    """
    try:
        renderer.render(stream, turn, stop_on_error_result=stop_on_error_result, audit=recorder)
    except ProviderError as exc:
        # Fixed messages of the runner and the parser (no output, no path).
        turn.error = str(exc)
    except AuditError:
        # AUDIT_TOOL_FAILED was printed by the recorder; no further item is read.
        turn.error = AUDIT_STOP_MESSAGE


def _claude_prepare(
    cfg: Config,
    allow_user: Optional[str],
    console: Console,
    preflight: ClaudePreflightFn,
) -> Optional[Tuple[launcher.Preflight, Mapping[str, str]]]:
    """Full launcher preflight and the clean ``claude`` environment; None on failure.

    With a stored provider token the environment carries it as
    :data:`OAUTH_TOKEN_ENV` and ``console.secrets``
    gains it (callers pass ``console.secrets`` on to every display).
    """
    try:
        pre = preflight(cfg.deploy_root, allow_user)
    except launcher.LaunchError as exc:
        console.err(_error_line(console, exc))
        return None
    for warning in pre.warnings:
        console.err(console.line(warning, limit=MAX_LINE_CHARS * 2))
    dropped = launcher.secret_env_names(os.environ)
    if dropped:
        # Names only, never values (same notice as `ostack ask`).
        console.err(DROPPED_ENV_NOTICE.format(names=", ".join(dropped)))
    try:
        token = load_provider_token()
    except provider_token.TokenError:
        # Fail closed: never fall back to another login silently.
        console.err(PROVIDER_TOKEN_UNUSABLE)
        return None
    env = launcher.launch_env(os.environ)
    if token is not None:
        # Only in the environment of claude, never in argv; scrubbed from
        # every line shown and from /export.
        env[OAUTH_TOKEN_ENV] = token
        console.secrets = console.secrets + (token,)
    return pre, env


def _renderer(console: Console, pre: launcher.Preflight, progress: bool = False) -> _ClaudeRenderer:
    aliases = path_aliases(pre.deploy_root, os.path.expanduser("~"))
    return _ClaudeRenderer(console, aliases, progress=progress)


def _print_claude_answer(
    console: Console, turn: ClaudeTurn, final_only: bool = False
) -> Tuple[str, str]:
    """Print the answer (if any) and the stop line (if any).

    ``final_only`` (``ask``) prints :meth:`ClaudeTurn.final_answer`
    instead of every text of the turn. Return the stop reason and the
    answer exactly as printed ("" if none).
    """
    stop_reason, message = turn.stop()
    text = answer_text(turn.final_answer() if final_only else turn.raw_answer())
    if text:
        console.out(text)
    if message is not None:
        console.err(TURN_STOPPED.format(reason=stop_reason) + ": " + console.line(message))
    return stop_reason, text


def _ask_claude_code(
    cfg: Config,
    agent_cfg: AgentConfig,
    question: str,
    json_out: bool,
    allow_user: Optional[str],
    console: Console,
    preflight: ClaudePreflightFn,
    popen: Optional[Callable[..., Any]],
    clock: Callable[[], float],
    audit: AuditSession,
) -> int:
    ready = _claude_prepare(cfg, allow_user, console, preflight)
    if ready is None:
        return ERROR_EXIT
    pre, env = ready
    renderer = _renderer(console, pre, progress=True)
    if not audit_question(console, audit, renderer.model or agent_cfg.model, question):
        return ERROR_EXIT
    extra = {} if popen is None else {"popen": popen}
    try:
        stream = claude_runner.run_stream(
            pre,
            question.encode("utf-8"),
            env,
            resume=None,
            timeout_s=agent_cfg.timeout_s,
            **extra,
        )
    except (TypeError, ValueError) as exc:
        console.err(TURN_NOT_STARTED.format(name=type(exc).__name__))
        return ERROR_EXIT

    turn = ClaudeTurn()
    with contextlib.closing(stream):
        _render_audited(renderer, stream, turn, claude_audit_recorder(console, audit, clock))

    if not json_out:
        stop_reason, _text = _print_claude_answer(console, turn, final_only=True)
        return OK_EXIT if stop_reason == STOP_DONE else ERROR_EXIT
    stop_reason, message = turn.stop()
    record: Dict[str, Any] = {
        "text": answer_text(turn.final_answer()),
        "stop_reason": stop_reason,
        "steps": turn.result.num_turns if turn.result is not None else 0,
        "usage": {
            "input_tokens": turn.usage.input_tokens,
            "output_tokens": turn.usage.output_tokens,
        },
    }
    if turn.notice is not None:
        # Only for a message of the CLI itself: the fixed neutral message.
        record["error"] = turn.notice
    console.out(json.dumps(record))
    if message is not None:
        console.err(TURN_STOPPED.format(reason=stop_reason) + ": " + console.line(message))
    return OK_EXIT if stop_reason == STOP_DONE else ERROR_EXIT


def run_chat_claude_code(
    cfg: Config,
    *,
    allow_user: Optional[str] = None,
    read_line: Optional[LineReader] = None,
    out: Optional[Writer] = None,
    err: Optional[Writer] = None,
    preflight: Optional[ClaudePreflightFn] = None,
    popen: Optional[Callable[..., Any]] = None,
    now: Optional[Clock] = None,
    columns: Optional[Columns] = None,
    spinner_factory: Optional[SpinnerFactory] = None,
    clock: Callable[[], float] = time.monotonic,
    audit: Optional[AuditLog] = None,
) -> int:
    """Line-based chat through one :class:`ClaudeCodeSession`; return the exit code.

    The full launcher preflight and the environment are made once, before
    the first prompt; each question is one session turn (resumed after the
    first completed one). ``now`` is the wall clock of ``/export``;
    ``columns`` the banner width (default :func:`stderr_columns`);
    ``spinner_factory`` as in :func:`run_chat`. ``audit`` (default
    :func:`new_audit_log`) gets one session id for the whole chat; each
    question is recorded before its turn starts (a failed record: the
    question is not sent and the chat goes on). Defaults as in
    :func:`run_ask_claude_code` and :func:`run_chat`.
    """
    spinner = _spinner_factory(spinner_factory, err)
    if preflight is None:
        preflight = claude_preflight
    if popen is None:
        popen = claude_popen
    if read_line is None:
        read_line = _read_line
    console = Console(_stdout if out is None else out, write_stderr if err is None else err, ())
    try:
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != CLAUDE_CODE_PROVIDER:
            console.err(NOT_CLAUDE_CODE)
            return ERROR_EXIT
        audit_session = AuditSession(
            audit if audit is not None else new_audit_log(), CLAUDE_CODE_PROVIDER
        )
        ready = setup_claude_session(cfg, agent_cfg, allow_user, console, preflight, popen)
        if ready is None:
            return ERROR_EXIT
        session, aliases = ready
        role = chat_credential_role()
        audit_session.credential = role
        chat_banner(
            console,
            columns,
            cfg,
            CLAUDE_CODE_PROVIDER,
            agent_cfg.model or CLAUDE_MODEL_CHOSEN,
            console.secrets,
            aliases,
            credential=credential_line(role),
        )
        exporter = Exporter(
            console,
            cfg,
            agent_cfg,
            now if now is not None else utc_now,
            provider=CLAUDE_CODE_PROVIDER,
        )
        renderer = _ClaudeRenderer(console, aliases)
        return _claude_chat_loop(
            console,
            session,
            renderer,
            read_line,
            exporter,
            spinner,
            audit=audit_session,
            model=agent_cfg.model,
            clock=clock,
        )
    except KeyboardInterrupt as exc:
        console.err_quietly(INTERRUPTED)
        return interrupted_exit(exc)
    except OutputFailed:
        return ERROR_EXIT


class ClosableClaudeSession:
    """A :class:`~ostack_agent.claude_runner.ClaudeCodeSession` that can be closed.

    :meth:`turn` and :meth:`reset` are those of the session; every turn gets
    a cancel event (the caller's or a new one). :meth:`close` sets the event
    of the last turn (the runner's watchdog then ends the ``claude`` process
    group; the turn's iterator reaps it when it is read or closed) and makes
    every later :meth:`turn` raise ``RuntimeError`` with
    :data:`SESSION_CLOSED`. :meth:`close` is idempotent and never raises.
    """

    def __init__(self, session: "claude_runner.ClaudeCodeSession") -> None:
        self._session = session
        self._lock = threading.Lock()
        self._closed = False
        self._cancel: Optional[threading.Event] = None

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def turn(self, question: str, *, cancel: Optional[threading.Event] = None) -> Any:
        """One session turn (see ``ClaudeCodeSession.turn``); refused once closed."""
        event = threading.Event() if cancel is None else cancel
        # Under the lock: close() never misses a turn that is starting.
        with self._lock:
            if self._closed:
                raise RuntimeError(SESSION_CLOSED)
            stream = self._session.turn(question, cancel=event)
            self._cancel = event
        return stream

    def reset(self) -> None:
        """Forget the session id (``RuntimeError`` while a turn is running)."""
        self._session.reset()

    def close(self) -> None:
        """Stop the running turn (if any) and refuse every later turn."""
        with self._lock:
            self._closed = True
            event, self._cancel = self._cancel, None
        if event is not None:
            event.set()


def setup_claude_session(
    cfg: Config,
    agent_cfg: AgentConfig,
    allow_user: Optional[str],
    console: Console,
    preflight: ClaudePreflightFn,
    popen: Optional[Callable[..., Any]],
) -> Optional[Tuple[ClosableClaudeSession, PathAliases]]:
    """Preflight, environment and the session of a claude-code chat; None on failure.

    The full launcher preflight runs once (its warnings and the notice of
    the dropped environment names go to ``console.err``), then one
    :class:`~ostack_agent.claude_runner.ClaudeCodeSession` is made with
    :func:`ostack_agent.launcher.launch_env` (plus the stored provider
    token, see :func:`_claude_prepare`; ``console.secrets`` then holds it).
    Failures print the fixed message of the line-based chat. Returns the session (as
    :class:`ClosableClaudeSession`) and the path aliases of the deploy root
    and ``$HOME``. Starts no process.
    """
    ready = _claude_prepare(cfg, allow_user, console, preflight)
    if ready is None:
        return None
    pre, env = ready
    extra = {} if popen is None else {"popen": popen}
    try:
        session = claude_runner.ClaudeCodeSession(pre, env, timeout_s=agent_cfg.timeout_s, **extra)
    except (TypeError, ValueError) as exc:
        console.err(SESSION_NOT_STARTED.format(name=type(exc).__name__))
        return None
    aliases = path_aliases(pre.deploy_root, os.path.expanduser("~"))
    return ClosableClaudeSession(session), aliases


def _claude_chat_turn(
    session: ClosableClaudeSession,
    renderer: _ClaudeRenderer,
    question: str,
    recorder: Optional[ClaudeAuditRecorder] = None,
) -> List[Message]:
    """One session turn, rendered; return its messages for ``/export``.

    ``ValueError``/``RuntimeError`` (fixed messages) if not started. The
    messages are the question, the tool calls and results as recorded by
    the renderer, the answer as printed and, for a turn that stopped, the
    fixed note ``turn stopped (<reason>)`` (never the raw error output).
    ``recorder`` writes the audit ``tool`` records; a failed one stops the
    turn (``error``).
    """
    stream = session.turn(question)
    turn = ClaudeTurn()
    # closing(): on Ctrl-C, an output error or a failed audit record claude
    # is killed and reaped and the session keeps its id.
    with contextlib.closing(stream):
        _render_audited(renderer, stream, turn, recorder, stop_on_error_result=True)
    # The line-chat spinner (if any) ends before the answer is printed.
    end_turn_spinner(renderer.console)
    stop_reason, text = _print_claude_answer(renderer.console, turn)
    return turn.messages(question, text, stop_reason, renderer.aliases)


class ShownHistory:
    """What the claude-code chat showed, by turn, for ``/export`` only.

    Not the model context (that is the Claude session). Above
    :data:`MAX_CHAT_MESSAGES` messages or :data:`MAX_CHAT_CHARS` characters
    the oldest whole turns are dropped and their messages counted in
    :attr:`omitted`.
    """

    def __init__(self) -> None:
        self._turns: List[List[Message]] = []
        self.omitted = 0

    def messages(self) -> List[Message]:
        return [message for turn in self._turns for message in turn]

    def add(self, messages: Sequence[Message]) -> None:
        self._turns.append(list(messages))
        while self._turns and conversation_too_long(self.messages()):
            self.omitted += len(self._turns.pop(0))

    def clear(self) -> None:
        self._turns = []
        self.omitted = 0


def note_claude_model(
    console: Console, renderer: _ClaudeRenderer, shown: Optional[str]
) -> Optional[str]:
    """Write :data:`MODEL_LINE` when ``claude`` reported a model other than ``shown``.

    The model is the renderer's cleaned, redacted value with the path
    aliases applied; nothing is written while it is unknown or unchanged.
    Return the model now shown.
    """
    model = renderer.model
    if not model:
        return shown
    model = alias_paths(model, renderer.aliases)
    if model != shown:
        console.err(MODEL_LINE.format(model=model))
    return model


def _claude_chat_loop(
    console: Console,
    session: ClosableClaudeSession,
    renderer: _ClaudeRenderer,
    read_line: LineReader,
    exporter: "Exporter",
    spinner: Optional[SpinnerFactory] = None,
    audit: Optional[AuditSession] = None,
    model: Optional[str] = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """The prompt loop of the line-based claude-code chat.

    With ``audit`` each question is recorded (with the model ``claude``
    reported, else ``model``) before its turn starts; a failed record
    skips the turn (not in the ``/export`` history). Every tool result of
    a turn is recorded as one ``tool`` record (:class:`ClaudeAuditRecorder`).
    After each turn the model ``claude`` reported is shown once when new
    (:func:`note_claude_model`).
    """
    history = ShownHistory()
    shown_model: Optional[str] = None
    while True:
        line, code = _read_input(console, read_line)
        if line is None:
            return code
        text = line.strip()
        if not text:
            continue
        if text.startswith("/"):
            if text in EXIT_COMMANDS:
                return OK_EXIT
            if text == HELP_COMMAND:
                for help_line in CLAUDE_CHAT_HELP:
                    console.err(help_line)
            elif text == CLEAR_COMMAND:
                session.reset()  # never during a turn: every turn is closed
                history.clear()
                console.err(CONVERSATION_CLEARED)
            elif text == EXPORT_COMMAND or text.startswith(EXPORT_COMMAND + " "):
                exporter.model = renderer.model or ""
                exporter.export(
                    history.messages(),
                    text[len(EXPORT_COMMAND) + 1 :].strip(),
                    omitted=history.omitted,
                )
            elif is_model_command(text):
                # Static: claude chooses its model; nothing is started.
                console.err(MODEL_LINE.format(model=renderer.model or "-"))
                console.err(CLAUDE_MODEL_FIXED)
            else:
                console.err(UNKNOWN_COMMAND)
            continue
        problem = cli.question_problem(text)
        if problem is not None:
            console.err(f"{PROG} chat: {problem}")
            continue
        if audit is not None and not audit_question(console, audit, renderer.model or model, text):
            continue
        try:
            with turn_spinner(console, spinner):
                recorder = claude_audit_recorder(console, audit, clock)
                messages = _claude_chat_turn(session, renderer, text, recorder)
        except SignalInterrupt:
            raise  # hangup/terminate: claude is reaped, the chat ends
        except KeyboardInterrupt:
            # claude is reaped (closing); the session id is unchanged and the
            # turn is not recorded for /export.
            console.err(INTERRUPTED)
            shown_model = note_claude_model(console, renderer, shown_model)
            continue
        except (ValueError, RuntimeError) as exc:
            # Fixed runner messages; the question is never echoed.
            console.err(TURN_NOT_STARTED.format(name=type(exc).__name__))
            continue
        if console.failed:
            return ERROR_EXIT
        history.add(messages)
        shown_model = note_claude_model(console, renderer, shown_model)


def utc_now() -> datetime:
    """The current UTC time (default wall clock of ``/export``)."""
    return datetime.now(timezone.utc)


def export_path_problem(path: str) -> Optional[str]:
    """Why ``path`` (an ``/export`` argument) is refused, or None."""
    if len(path) > MAX_EXPORT_PATH_CHARS:
        return "too long"
    if any(unicodedata.category(char) in ("Cc", "Cf", "Cs") for char in path):
        return "control character"
    return None


def copy_to_file(text: str, path: str) -> str:
    """``/copy FILE.md`` of the full-screen chat: ``text`` to a new file; the one note.

    The path rules and the file writer of ``/export``
    (:func:`export_path_problem`, only a leading ``~/`` expanded,
    :func:`~ostack_agent.export.write_export`: ``.md`` only, new file, no
    symlink followed, mode 0600). ``text`` is already redacted by the
    caller (the shown answer). The note is fixed text: never the path, the
    text or an exception text. Never raises.
    """
    if not isinstance(text, str) or not isinstance(path, str) or not path:
        return COPY_BAD_PATH
    if export_path_problem(path) is not None:
        return COPY_BAD_PATH
    if path.startswith("~/"):
        # Only the home prefix: no environment variables, no globbing.
        path = os.path.expanduser(path)
    try:
        write_export(path, text + "\n")
    except ExportError as exc:
        # Fixed messages of the export module, under the /copy prefix.
        message = str(exc)
        if message.startswith(EXPORT_ERROR_PREFIX):
            return COPY_PREFIX + message[len(EXPORT_ERROR_PREFIX) :]
        return COPY_FAILED
    except (OSError, ValueError, TypeError):
        return COPY_FAILED
    return COPIED_FILE.format(count=len(text.split("\n")))


class Exporter:
    """``/export``: render the conversation and write it to a new file.

    ``provider`` and :attr:`model` go into the header (``model`` starts as
    the configured one; the claude-code chat sets the model reported by
    ``claude``).
    """

    def __init__(
        self,
        console: Console,
        cfg: Config,
        agent_cfg: AgentConfig,
        now: Clock,
        provider: str = PROVIDER_NAME,
    ):
        self._console = console
        self._platform = cfg.platform if isinstance(cfg.platform, str) else ""
        self._provider = provider
        self.model = agent_cfg.model if isinstance(agent_cfg.model, str) else ""
        self._now = now

    def export(self, history: Optional[Sequence[Message]], path: str, omitted: int = 0) -> None:
        """Write ``history`` to ``path`` (default name when empty); never raises ExportError.

        ``omitted`` earlier messages (already dropped by the caller) are
        counted in the ``... N earlier messages omitted`` line.
        """
        console = self._console
        if not history:
            console.err(NOTHING_TO_EXPORT)
            return
        if export_path_problem(path) is not None:
            console.err(EXPORT_BAD_PATH)
            return
        stamp = self._now()
        stamp = (
            stamp.replace(tzinfo=timezone.utc)
            if stamp.tzinfo is None
            else stamp.astimezone(timezone.utc)
        )
        if not path:
            path = EXPORT_DEFAULT_NAME.format(stamp=stamp.strftime("%Y%m%dT%H%M%SZ"))
        elif path.startswith("~/"):
            # Only the home prefix: no environment variables, no globbing.
            path = os.path.expanduser(path)
        meta = {
            "platform": self._platform,
            "provider": self._provider,
            "model": self.model,
            "exported_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        document = render_markdown(history, title=DEFAULT_TITLE, meta=meta, omitted=omitted)
        # The same last layer as the console: provider key and base_url.
        document = _scrub(document, console.secrets)
        try:
            write_export(path, document)
        except ExportError as exc:
            # Fixed messages of the export module; the path is never echoed.
            message = str(exc)
            console.err(f"{PROG}: {message}" if message.startswith("export: ") else EXPORT_FAILED)
            return
        count = sum(1 for message in history if message.role != ROLE_SYSTEM)
        console.err(EXPORTED.format(count=count))


def is_model_command(text: str) -> bool:
    """True for ``/model`` alone or followed by a space (``text`` is stripped)."""
    return text == MODEL_COMMAND or text.startswith(MODEL_COMMAND + " ")


def model_argument(text: str) -> str:
    """The stripped NAME of a ``/model NAME`` line (empty for ``/model``)."""
    return text[len(MODEL_COMMAND) + 1 :].strip()


def model_provider_for(
    agent_cfg: AgentConfig, environ: Mapping[str, str], provider_factory: ProviderFactory
) -> ModelProvider:
    """``name -> provider``: the same factory, ``agent:`` section and key
    environment variable, only the model replaced."""

    def build(name: str) -> Provider:
        return provider_factory(replace(agent_cfg, model=name), environ)

    return build


def model_lines(
    console: Console, agent_cfg: AgentConfig, allowed: Optional[Sequence[str]] = None
) -> List[str]:
    """The two ``/model`` lines: the active model and the allowlist.

    ``allowed`` is the allowlist fixed when the chat started (default: the
    :meth:`AgentConfig.available_models` of ``agent_cfg``).
    """
    if allowed is None:
        allowed = agent_cfg.available_models()
    models = ", ".join(allowed)
    return [
        MODEL_LINE.format(model=console.line(agent_cfg.model or "-")),
        MODELS_LINE.format(models=console.line(models or "-", MAX_MODELS_LINE_CHARS)),
    ]


def model_command(
    console: Console,
    agent_cfg: AgentConfig,
    name: str,
    model_provider: Optional[ModelProvider],
    allowed: Optional[Sequence[str]] = None,
) -> Optional[Tuple[Provider, AgentConfig]]:
    """Handle ``/model [NAME]``; the new provider and section, or None (unchanged).

    ``allowed`` is the allowlist computed once when the chat started (default:
    :meth:`AgentConfig.available_models` of ``agent_cfg``); a chat passes the
    same tuple on every call, so a switch never shrinks it and the first model
    stays selectable. Only a listed NAME is used; any other argument gets the
    fixed :data:`UNKNOWN_MODEL` line (never echoed) and builds nothing.
    """
    if allowed is None:
        allowed = agent_cfg.available_models()
    if not name:
        for text in model_lines(console, agent_cfg, allowed):
            console.err(text)
        return None
    if model_provider is None or name not in allowed:
        console.err(UNKNOWN_MODEL)
        return None
    try:
        provider = model_provider(name)
    except (ProviderError, ConfigError, ValueError, TypeError) as exc:
        # Fixed messages (an environment variable name at most).
        console.err(_error_line(console, exc))
        return None
    console.err(MODEL_SET.format(model=console.line(name)))
    return provider, replace(agent_cfg, model=name)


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
    now: Optional[Clock] = None,
    columns: Optional[Columns] = None,
    spinner_factory: Optional[SpinnerFactory] = None,
    audit: Optional[AuditLog] = None,
) -> int:
    """Line-based chat with the agent loop; return the exit code.

    ``read_line(prompt)`` returns one input line and raises ``EOFError`` at
    the end of input; the default (looked up at call time) writes
    ``prompt`` to stderr and reads stdin. ``now`` is the wall clock of
    ``/export`` (default: the current UTC time), ``columns`` the banner width
    (default :func:`stderr_columns`). ``spinner_factory()`` makes the
    spinner of one turn or None (default: :func:`default_line_spinner` with
    the default stderr writer, none with an injected ``err``). ``audit``
    (default :func:`new_audit_log`) gets one session id for the whole chat
    (kept across ``/clear`` and ``/model``); a question whose record cannot
    be written is not sent and the chat goes on. Other defaults as in
    :func:`run_ask`.
    """
    spinner = _spinner_factory(spinner_factory, err)
    provider_factory, preflight, environ = resolve_defaults(provider_factory, preflight, environ)
    if read_line is None:
        read_line = _read_line
    console = Console(_stdout if out is None else out, write_stderr if err is None else err, ())
    try:
        agent_cfg = cfg.agent
        if agent_cfg is None or agent_cfg.provider != PROVIDER_NAME:
            console.err(NOT_OPENAI_COMPAT)
            return ERROR_EXIT
        console.secrets = tuple(agent_secrets(agent_cfg, environ))
        session = AuditSession(audit if audit is not None else new_audit_log(), PROVIDER_NAME)
        ready = setup_agent(
            cfg, agent_cfg, allow_user, environ, console, provider_factory, preflight
        )
        if ready is None:
            return ERROR_EXIT
        provider, skills = ready
        role = chat_credential_role()
        session.credential = role
        chat_banner(
            console,
            columns,
            cfg,
            PROVIDER_NAME,
            agent_cfg.model,
            console.secrets,
            credential=credential_line(role),
        )
        exporter = Exporter(console, cfg, agent_cfg, now if now is not None else utc_now)
        return _chat_loop(
            console,
            provider,
            skills,
            agent_cfg,
            read_line,
            clock,
            exporter,
            model_provider_for(agent_cfg, environ, provider_factory),
            spinner,
            session,
        )
    except KeyboardInterrupt:
        console.err_quietly(INTERRUPTED)
        return INTERRUPTED_EXIT
    except OutputFailed:
        return ERROR_EXIT


def _chat_loop(
    console: Console,
    provider: Provider,
    skills: SkillLibrary,
    agent_cfg: AgentConfig,
    read_line: LineReader,
    clock: Callable[[], float],
    exporter: "Exporter",
    model_provider: Optional[ModelProvider] = None,
    spinner: Optional[SpinnerFactory] = None,
    audit: Optional[AuditSession] = None,
) -> int:
    """The line-based openai-compat chat; ``model_provider(name)`` builds the
    provider for ``/model NAME`` (None: ``/model`` only lists). With
    ``audit`` each question is recorded (with the active model) before its
    turn and each tool call during it; a failed question record skips the
    turn."""
    # None: no conversation yet (the next turn starts with build_messages).
    history: Optional[List[Message]] = None
    # The /model allowlist is fixed for the session: a switch replaces only
    # the active model, never the list (the first model stays selectable).
    allowed = agent_cfg.available_models()
    while True:
        line, code = _read_input(console, read_line)
        if line is None:
            return code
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
            elif text == EXPORT_COMMAND or text.startswith(EXPORT_COMMAND + " "):
                exporter.export(history, text[len(EXPORT_COMMAND) + 1 :].strip())
            elif is_model_command(text):
                switched = model_command(
                    console, agent_cfg, model_argument(text), model_provider, allowed
                )
                if switched is not None:
                    # The history is kept: the next turn continues it.
                    provider, agent_cfg = switched
                    exporter.model = agent_cfg.model or ""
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
            if audit is not None and not audit_question(console, audit, agent_cfg.model, text):
                continue
            with turn_spinner(console, spinner):
                result = _turn(console, provider, skills, agent_cfg, messages, clock, audit=audit)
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


# --------------------------------------------------------------------------
# `ostack-agent eval`: replay fixture scenarios through the agent loop
# --------------------------------------------------------------------------

# Relative to the current directory: the scenarios live in a repo checkout
# (a deployed copy has no tests/).
EVAL_DEFAULT_DIR = os.path.join("tests", "fixtures", "eval")
EVAL_SCENARIO_FILE = "scenario.json"
MAX_EVAL_SCENARIOS = 32
# UTF-8 needs at most 4 bytes per character: a file above this many bytes
# can never be a valid scenario, so it is refused before decoding.
MAX_SCENARIO_BYTES = MAX_SCENARIO_CHARS * 4
_READ_CHUNK = 64 * 1024
EVAL_NOT_RUN = "not_run"

EVAL_NOT_OPENAI_COMPAT = f"{PROG} eval: needs 'agent: provider: {PROVIDER_NAME}' in config.yaml"
EVAL_CLAUDE_CODE = (
    f"{PROG} eval: agent.provider {CLAUDE_CODE_PROVIDER} is not supported"
    " (its tools are run by the Claude CLI and cannot be replayed)"
)
EVAL_CONFIG_ERROR = f"{PROG} eval: config.yaml: {{error}}"
EVAL_BAD_NAME = f"{PROG} eval: invalid scenario name (allowed: {NAME_PATTERN})"
EVAL_TOO_MANY = f"{PROG} eval: more than {MAX_EVAL_SCENARIOS} scenarios"
EVAL_NO_SCENARIOS = f"{PROG} eval: no scenarios found (directory missing, unreadable or empty)"
EVAL_SUMMARY = "eval: {passed}/{total} passed"
EVAL_LINE = (
    "{verdict} {name} | steps {steps} | tool calls {calls} | evidence real {real}"
    " fake {fake} | stop {stop}"
)

# Fixed reasons of a scenario that could not be read: never the path or
# any part of the file.
EVAL_READ_MISSING = "eval: the scenario directory or file does not exist"
EVAL_READ_NOT_DIR = "eval: the scenario directory is not a directory (symlinks are refused)"
EVAL_READ_NOT_FILE = "eval: scenario.json is not a regular file (symlinks are refused)"
EVAL_READ_FAILED = "eval: scenario.json cannot be read"
EVAL_READ_TOO_LARGE = f"eval: scenario.json is larger than {MAX_SCENARIO_BYTES} bytes"
EVAL_READ_NOT_UTF8 = "eval: scenario.json is not valid UTF-8"
EVAL_NAME_MISMATCH = "eval: the scenario name does not match its directory name"
EVAL_NOT_STARTED = "eval: the agent turn could not be started"

_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | _O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | _O_CLOEXEC


def valid_scenario_name(name: Any) -> bool:
    """True when ``name`` matches :data:`evaluate.NAME_PATTERN`."""
    return isinstance(name, str) and re.fullmatch(NAME_PATTERN, name) is not None


def _read_capped(fd: int, limit: int) -> bytes:
    """At most ``limit + 1`` bytes of ``fd`` (one more shows the file is too large)."""
    chunks: List[bytes] = []
    total = 0
    while total <= limit:
        chunk = os.read(fd, min(_READ_CHUNK, limit + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def read_scenario(directory: str, name: str) -> Tuple[Optional[Scenario], Optional[str]]:
    """Read and parse ``<directory>/<name>/scenario.json``.

    Returns ``(scenario, None)`` or ``(None, fixed reason)``; the reason
    never holds the path or any part of the file. ``name`` must already
    match :data:`NAME_PATTERN`. The ``name`` directory and the file are
    opened with ``O_NOFOLLOW`` (a symlink is refused), the file with
    ``O_NONBLOCK`` (a FIFO never blocks) and must be a regular file; at most
    :data:`MAX_SCENARIO_BYTES` bytes are accepted, decoded as strict UTF-8
    and parsed by :func:`parse_scenario`.
    """
    if not valid_scenario_name(name):
        return None, EVAL_BAD_NAME
    try:
        dir_fd = os.open(os.path.join(directory, name), _DIR_FLAGS)
    except FileNotFoundError:
        return None, EVAL_READ_MISSING
    except OSError:
        # ELOOP (symlink), ENOTDIR (a file), EACCES, ...
        return None, EVAL_READ_NOT_DIR
    try:
        try:
            fd = os.open(EVAL_SCENARIO_FILE, _FILE_FLAGS, dir_fd=dir_fd)
        except FileNotFoundError:
            return None, EVAL_READ_MISSING
        except OSError:
            return None, EVAL_READ_NOT_FILE
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None, EVAL_READ_NOT_FILE
            data = _read_capped(fd, MAX_SCENARIO_BYTES)
        except OSError:
            return None, EVAL_READ_FAILED
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    if len(data) > MAX_SCENARIO_BYTES:
        return None, EVAL_READ_TOO_LARGE
    try:
        text = data.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None, EVAL_READ_NOT_UTF8
    try:
        scenario = parse_scenario(text)
    except ScenarioError as exc:
        return None, str(exc)  # a fixed message (see evaluate.ScenarioError)
    if scenario.name != name:
        return None, EVAL_NAME_MISMATCH
    return scenario, None


def list_scenarios(directory: str) -> Optional[List[str]]:
    """Names of the scenario entries of ``directory`` (sorted), None if unreadable.

    Every entry whose name matches :data:`NAME_PATTERN` and that is a
    directory or a symlink (refused later by :func:`read_scenario`, so it
    shows up as a failure instead of being skipped silently).
    """
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return None
    names = []
    for entry in entries:
        if not valid_scenario_name(entry.name):
            continue
        try:
            if entry.is_symlink() or entry.is_dir(follow_symlinks=False):
                names.append(entry.name)
        except OSError:
            continue
    return sorted(names)


def _not_run(name: str, reason: str) -> Dict[str, Any]:
    return {
        "name": name,
        "passed": False,
        "stop_reason": EVAL_NOT_RUN,
        "steps": 0,
        "tool_calls": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "missing_headings": [],
        "root_cause_ok": False,
        "evidence_real": 0,
        "evidence_fake": 0,
        "reasons": [reason],
        "report": "",
    }


def _eval_record(result: EvalResult) -> Dict[str, Any]:
    score = result.score
    return {
        "name": result.name,
        "passed": bool(result.passed),
        "stop_reason": result.stop_reason,
        "steps": result.steps,
        "tool_calls": result.tool_calls,
        "usage": {
            "input_tokens": result.usage.input_tokens,
            "output_tokens": result.usage.output_tokens,
        },
        "missing_headings": list(score.missing_headings),
        "root_cause_ok": bool(score.root_cause_ok),
        "evidence_real": score.evidence_real,
        "evidence_fake": score.evidence_fake,
        "reasons": list(score.reasons),
        # Cleaned of escape/control characters and redacted again.
        "report": answer_text(result.report),
    }


def _print_eval_record(console: Console, record: Dict[str, Any], show_report: bool) -> None:
    console.out(
        EVAL_LINE.format(
            verdict="PASS" if record["passed"] else "FAIL",
            name=record["name"],
            steps=record["steps"],
            calls=record["tool_calls"],
            real=record["evidence_real"],
            fake=record["evidence_fake"],
            stop=record["stop_reason"],
        )
    )
    for reason in record["reasons"]:
        console.out("  - " + reason)
    if show_report and record["report"]:
        console.out(record["report"])


def _eval_names(
    console: Console, names: Sequence[str], directory: str
) -> Tuple[Optional[List[str]], int]:
    """The scenario names to run, or ``(None, exit code)`` after one fixed line."""
    if names:
        # Duplicates run once, in the given order.
        chosen = list(dict.fromkeys(names))
    else:
        found = list_scenarios(directory)
        if not found:
            console.err(EVAL_NO_SCENARIOS)
            return None, ERROR_EXIT
        chosen = found
    if len(chosen) > MAX_EVAL_SCENARIOS:
        console.err(EVAL_TOO_MANY)
        return None, USAGE_EXIT
    return chosen, OK_EXIT


def run_eval_command(
    names: Sequence[str],
    *,
    scenario_dir: str = EVAL_DEFAULT_DIR,
    json_out: bool = False,
    show_report: bool = False,
    allow_user: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    out: Optional[Writer] = None,
    err: Optional[Writer] = None,
    provider_factory: Optional[ProviderFactory] = None,
    preflight: Optional[AgentPreflightFn] = None,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """``ostack-agent eval``: run fixture scenarios and print their scores.

    Only ``agent: provider: openai-compat``. Every tool call is answered by
    :class:`~ostack_agent.agent.evaluate.ReplayRunner` (never a real
    ``ostack`` command). Exit codes: 0 when every scenario passed, 1 when
    one failed or could not be read and for config/setup errors, 2 for an
    invalid name or too many scenarios, 130 on Ctrl-C. Defaults as in
    :func:`run_ask`.
    """
    provider_factory, preflight, environ = resolve_defaults(provider_factory, preflight, environ)
    console = Console(_stdout if out is None else out, write_stderr if err is None else err, ())
    try:
        if not isinstance(names, (list, tuple)) or not all(valid_scenario_name(n) for n in names):
            console.err(EVAL_BAD_NAME)  # the name is never echoed
            return USAGE_EXIT
        try:
            cfg = load_config()
        except ConfigError as exc:
            console.err(EVAL_CONFIG_ERROR.format(error=console.line(str(exc))))
            return ERROR_EXIT
        agent_cfg = cfg.agent
        if agent_cfg is not None and agent_cfg.provider == CLAUDE_CODE_PROVIDER:
            console.err(EVAL_CLAUDE_CODE)
            return ERROR_EXIT
        if agent_cfg is None or agent_cfg.provider != PROVIDER_NAME:
            console.err(EVAL_NOT_OPENAI_COMPAT)
            return ERROR_EXIT
        console.secrets = tuple(agent_secrets(agent_cfg, environ))
        chosen, code = _eval_names(console, list(names), scenario_dir)
        if chosen is None:
            return code
        ready = setup_agent(
            cfg, agent_cfg, allow_user, environ, console, provider_factory, preflight
        )
        if ready is None:
            return ERROR_EXIT
        provider, skills = ready
        records = []
        for name in chosen:
            record = _eval_one(console, scenario_dir, name, provider, skills, agent_cfg, clock)
            records.append(record)
            if not json_out:
                _print_eval_record(console, record, show_report)
        passed = sum(1 for r in records if r["passed"])
        if json_out:
            console.out(json.dumps({"results": records, "passed": passed, "total": len(records)}))
        else:
            console.out(EVAL_SUMMARY.format(passed=passed, total=len(records)))
        code = OK_EXIT if passed == len(records) else ERROR_EXIT
    except KeyboardInterrupt:
        console.err_quietly(INTERRUPTED)
        return INTERRUPTED_EXIT
    except OutputFailed:
        return ERROR_EXIT
    return ERROR_EXIT if console.failed else code


def _eval_one(
    console: Console,
    directory: str,
    name: str,
    provider: Provider,
    skills: SkillLibrary,
    agent_cfg: AgentConfig,
    clock: Callable[[], float],
) -> Dict[str, Any]:
    """Read, run and score one scenario; the JSON record of its result."""
    scenario, problem = read_scenario(directory, name)
    if scenario is None:
        return _not_run(name, problem or EVAL_READ_FAILED)
    try:
        result = run_eval(
            scenario,
            provider,
            max_steps=agent_cfg.max_steps,
            timeout_s=agent_cfg.timeout_s,
            clock=clock,
            skills=skills,
        )
    except (TypeError, ValueError):
        return _not_run(name, EVAL_NOT_STARTED)
    if result.stop_reason != STOP_DONE:
        # The provider error text (scrubbed and redacted), on stderr only.
        line = TURN_STOPPED.format(reason=result.stop_reason)
        if result.error:
            line += ": " + console.line(result.error)
        console.err(line)
    return _eval_record(result)
