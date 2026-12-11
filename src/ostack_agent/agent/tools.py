"""The ``ostack(argv)`` tool of the agent, executed in-process.

:func:`run_ostack` runs one read-only ``ostack`` command (the same click
command as the ``ostack`` console script, :data:`ostack_agent.cli.app`)
inside the current process and returns its exit code and output. There is
no shell and the tool itself starts no child process: argv goes straight to
the click parser.

Security properties:

- argv is validated before anything runs (:func:`validate_argv`): a list or
  tuple of 1..:data:`MAX_ARGS` ``str`` items of 1..:data:`MAX_ARG_LEN`
  characters; ``argv[0]`` is exactly one of :data:`ALLOWED_SUBCOMMANDS` (so
  no global option such as ``--version`` and never ``chat``/``ask``); the
  tokens ``chat``/``ask`` are refused at any position (no nested agent);
  Unicode control/format/separator characters and shell metacharacters are
  refused even though no shell is involved (defense in depth). A refusal
  returns exit code 2 with a fixed message that never echoes the argv.
- the read-only guarantees of the commands themselves (``readonly`` guard,
  argument validation, output limits) still apply unchanged. ``os`` runs
  one python-openstackclient command only through
  :func:`ostack_agent.osc.run_openstack` (argv guard first), exactly like
  ``ostack os``: by default in-process behind the read-only HTTP guard
  (:func:`ostack_agent.osc_inprocess.run_inprocess`, no child process), or,
  when ``openstack_cli`` is set in ``config.yaml``, that binary as a child
  process (fixed environment, timeout; refused for an admin credential or
  when the token roles cannot be verified); the argv checks above apply to
  it too.
- stdin is empty while the command runs; stdout and stderr are captured.
- the process never exits: ``SystemExit`` (click usage errors, ``typer.Exit``)
  becomes the exit code the ``ostack`` CLI would return; any other exception
  becomes exit code 1 with a fixed message naming only the exception type
  (never its text or a traceback). A ``KeyboardInterrupt`` during the
  command is turned into an exit code by typer/click (130 or 1), like the CLI.
- the output is stdout followed by stderr (each as written, joined by one
  newline when needed), redacted again with
  :func:`ostack_agent.redact.redact_text` and then capped at
  :data:`MAX_OUTPUT_LINES` lines and :data:`MAX_OUTPUT_CHARS` characters
  (marker included).

The standard streams are process-global, so calls are serialized with a
lock; :func:`run_ostack` is meant for the agent loop, not for parallel use.
"""

import contextlib
import io
import sys
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any, Optional, Sequence, Tuple

import typer.main

from ostack_agent import cli
from ostack_agent.readonly import ReadOnlyViolation
from ostack_agent.redact import redact_text

# The only ``ostack`` subcommands the agent may run (the read-only tools the
# skills use). ``os`` is the guarded openstack CLI: its (resource, action)
# pairs and options are checked by the ``readonly`` guard inside the command.
# ``chat``/``ask`` start an agent and are never allowed.
ALLOWED_SUBCOMMANDS: Tuple[str, ...] = (
    "detect",
    "info",
    "events",
    "logs",
    "cp-health",
    "node",
    "os",
)
# Tokens refused at any argv position (no nested agent session).
FORBIDDEN_TOKENS = frozenset(("chat", "ask"))
MAX_ARGS = 16
MAX_ARG_LEN = 256
MAX_OUTPUT_LINES = 200
MAX_OUTPUT_CHARS = 16000

USAGE_EXIT = 2
ERROR_EXIT = 1
PROG_NAME = "ostack"
TRUNCATED_MARKER = "... output truncated"

# Shell metacharacters (and glob characters) refused in every argv item.
SHELL_METACHARACTERS = frozenset(";&|$`<>\\(){}'\"!*?")
# Unicode categories refused in every argv item: control, format (zero-width,
# bidi overrides), line/paragraph separators and lone surrogates.
FORBIDDEN_CATEGORIES = frozenset(("Cc", "Cf", "Zl", "Zp", "Cs"))

# Fixed refusal messages: none of them includes any part of the argv. Every one
# starts with REFUSED_PREFIX (the TUI shows such a tool result as denied).
REFUSED_PREFIX = "ostack tool: refused"
REFUSED_TYPE = f"{REFUSED_PREFIX}: argv must be a list of strings"
REFUSED_COUNT = f"{REFUSED_PREFIX}: argv must have 1 to {MAX_ARGS} items"
REFUSED_LENGTH = f"{REFUSED_PREFIX}: each argument must have 1 to {MAX_ARG_LEN} characters"
REFUSED_SUBCOMMAND = f"{REFUSED_PREFIX}: the first argument must be one of: " + ", ".join(
    ALLOWED_SUBCOMMANDS
)
REFUSED_AGENT = f"{REFUSED_PREFIX}: chat and ask cannot be run from the agent"
REFUSED_CONTROL = f"{REFUSED_PREFIX}: control or invisible characters are not allowed"
REFUSED_METACHAR = f"{REFUSED_PREFIX}: shell metacharacters are not allowed"
GUARD_REFUSED = f"{REFUSED_PREFIX} by the read-only guard"
INTERNAL_ERROR = "ostack tool: internal error ({name})"

_RUN_LOCK = threading.Lock()


@dataclass(frozen=True)
class ToolResult:
    """Exit code and (redacted, capped) output of one tool call."""

    exit_code: int
    output: str


def validate_argv(argv: Any) -> Optional[str]:
    """Return a fixed refusal message for an invalid ``argv``, else ``None``."""
    if not isinstance(argv, (list, tuple)):
        return REFUSED_TYPE
    if any(type(item) is not str for item in argv):
        return REFUSED_TYPE
    if not 1 <= len(argv) <= MAX_ARGS:
        return REFUSED_COUNT
    if any(not 1 <= len(item) <= MAX_ARG_LEN for item in argv):
        return REFUSED_LENGTH
    for item in argv:
        if any(unicodedata.category(ch) in FORBIDDEN_CATEGORIES for ch in item):
            return REFUSED_CONTROL
        if any(ch in SHELL_METACHARACTERS for ch in item):
            return REFUSED_METACHAR
    if any(item in FORBIDDEN_TOKENS for item in argv):
        return REFUSED_AGENT
    if argv[0] not in ALLOWED_SUBCOMMANDS:
        return REFUSED_SUBCOMMAND
    return None


def _exit_code(code: Any) -> int:
    """Map a ``SystemExit.code`` to the process exit status Python would use."""
    if code is None:
        return 0
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    # sys.exit("message") exits 1; the message itself is never reported.
    return ERROR_EXIT


def _combine(stdout: str, stderr: str) -> str:
    """stdout then stderr, separated by exactly one newline when both are set."""
    if stdout and stderr and not stdout.endswith("\n"):
        return stdout + "\n" + stderr
    return stdout + stderr


def cap_output(text: str) -> str:
    """Cap ``text`` at :data:`MAX_OUTPUT_LINES` lines / :data:`MAX_OUTPUT_CHARS` chars.

    When anything is cut, the last line is :data:`TRUNCATED_MARKER`; the
    marker counts towards both limits.
    """
    lines = text.rstrip("\n").splitlines()
    truncated = len(lines) > MAX_OUTPUT_LINES
    if truncated:
        lines = lines[: MAX_OUTPUT_LINES - 1]
    body = "\n".join(lines)
    room = MAX_OUTPUT_CHARS - (len(TRUNCATED_MARKER) + 1)
    if truncated or len(body) > MAX_OUTPUT_CHARS:
        body = body[:room]
        return body + "\n" + TRUNCATED_MARKER if body else TRUNCATED_MARKER
    return body


def _invoke(argv: Sequence[str]) -> Tuple[int, str, str]:
    """Run the ``ostack`` click command in-process; return (code, stdout, stderr)."""
    out = io.StringIO()
    err = io.StringIO()
    command = typer.main.get_command(cli.app)
    saved_stdin = sys.stdin
    code = 0
    try:
        sys.stdin = io.StringIO("")
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                # Standalone mode, exactly like the console script: click
                # prints usage errors on stderr and raises SystemExit with
                # the CLI exit code, which is caught below.
                command.main(args=list(argv), prog_name=PROG_NAME, standalone_mode=True)
            except SystemExit as exc:
                code = _exit_code(exc.code)
            except ReadOnlyViolation:
                print(GUARD_REFUSED, file=sys.stderr)
                code = ERROR_EXIT
            except Exception as exc:  # any bug must not end the agent session
                print(INTERNAL_ERROR.format(name=type(exc).__name__), file=sys.stderr)
                code = ERROR_EXIT
    finally:
        sys.stdin = saved_stdin
    return code, out.getvalue(), err.getvalue()


def run_ostack(argv: Sequence[str]) -> ToolResult:
    """Run one read-only ``ostack`` command in-process (see module docstring)."""
    # Validate and run one immutable copy, so the caller cannot change the
    # list between the check and the run.
    args = tuple(argv) if isinstance(argv, (list, tuple)) else argv
    refused = validate_argv(args)
    if refused is not None:
        return ToolResult(exit_code=USAGE_EXIT, output=refused)
    with _RUN_LOCK:
        code, stdout, stderr = _invoke(args)
    return ToolResult(exit_code=code, output=cap_output(redact_text(_combine(stdout, stderr))))
