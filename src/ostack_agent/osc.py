"""Run one read-only python-openstackclient command (``ostack os``).

:func:`run_openstack` runs one guarded read command. Two paths, chosen by
``config.yaml``:

- ``openstack_cli`` not set and an ``inprocess`` runner given (``ostack os``
  always gives :func:`ostack_agent.osc_inprocess.run_inprocess`): the
  command runs in-process behind the read-only HTTP guard of the
  keystoneauth1 Session; no binary is resolved and no child is started;
- ``openstack_cli`` set (or no ``inprocess`` runner): the ``openstack``
  binary runs as a child process. That path is NOT covered by the HTTP
  guard; the argv guard below protects it, and it is refused for an admin
  credential (``role_check``: an ``admin`` role in the token, or roles that
  cannot be verified, fail closed).

Both paths share the argv guard, the format option and ``cloud`` checks,
the failure classification and the strict JSON parsing with redaction.
:func:`resolve_openstack` finds the binary of the subprocess path.

Resolution, done once per call and never through ``PATH``/``shutil.which``:

- ``openstack_cli`` in ``config.yaml`` (an absolute path) wins; its
  directory must not be writable by other;
- otherwise ``<venv bin>/openstack``, the console script installed next to
  ``ostack`` by the ``[osc]`` extra (``pip install 'ostack-agent[osc]'``).

The result must be a regular file the current user can execute. When the
path is a symlink, the directory of its final target must not be writable by
group, other or the current user (a planted target could replace the
binary), and the resolved target is returned. Any failure raises
:class:`OscUnavailable` with one static line that never contains a path or
a config value.

Running the subprocess path (:func:`run_openstack`): the argv is checked by
:func:`ostack_agent.readonly.check_openstack_argv` first, the binary is
resolved again on every call, ``-f json`` is always appended (format options
in the argv are rejected), the child gets an allowlisted environment with
``OS_CLOUD`` from the config, and the JSON output is parsed strictly and
redacted. Every error is one short static or redacted line.

Only the standard library is used (``subprocess`` only inside the default
runner), all file system calls and both runners are injectable for tests, and
neither the agent application modules, the launcher nor
``osc_inprocess`` (which imports this module) are imported
(tests/test_osc.py checks the imports).
"""

import json
import math
import os
import re
import stat
import sys
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence

from ostack_agent.config import Config
from ostack_agent.normalize import clean_line
from ostack_agent.output import truncate
from ostack_agent.readonly import check_openstack_argv
from ostack_agent.redact import redact_obj

OPENSTACK_BIN = "openstack"
UNAVAILABLE_MESSAGE = (
    "openstack CLI not available: install the [osc] extra "
    "(pip install 'ostack-agent[osc]') or set openstack_cli in config.yaml"
)
_WRITABLE_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH


class OscError(Exception):
    """An ``openstack`` run failed; ``str()`` is one short, redacted line."""


class OscUnavailable(OscError):
    """The ``openstack`` binary cannot be used; ``str()`` is a static line."""

    def __init__(self) -> None:
        super().__init__(UNAVAILABLE_MESSAGE)


def default_venv_bin() -> str:
    """Directory of the running interpreter (the venv ``bin`` holding ``ostack``).

    Same rule as ``launcher.default_venv_bin`` (kept equal by a test; read
    tool modules do not import the launcher). No ``realpath``: in a venv
    ``sys.executable`` is a symlink into the venv ``bin``.
    """
    return os.path.dirname(sys.executable)


def _target_dir_is_safe(
    target: str,
    stat_fn: Callable[[str], os.stat_result],
    access_fn: Callable[[str, int], bool],
) -> bool:
    directory = os.path.dirname(target)
    st = stat_fn(directory)
    if not stat.S_ISDIR(st.st_mode) or st.st_mode & _WRITABLE_BY_OTHERS:
        return False
    return not access_fn(directory, os.W_OK)


def resolve_openstack(
    cfg: Config,
    *,
    venv_bin: Optional[str] = None,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
    access_fn: Callable[[str, int], bool] = os.access,
    realpath_fn: Callable[[str], str] = os.path.realpath,
) -> str:
    """Absolute path of a usable ``openstack`` binary; raise :class:`OscUnavailable`."""
    configured = cfg.openstack_cli is not None
    if configured:
        path = cfg.openstack_cli
    else:
        path = os.path.join(default_venv_bin() if venv_bin is None else venv_bin, OPENSTACK_BIN)
    try:
        if not isinstance(path, str) or not os.path.isabs(path) or "\x00" in path:
            raise OscUnavailable()
        # A configured binary in a world-writable directory (e.g. /tmp, even
        # with the sticky bit) could be swapped by any local user.
        if configured and stat_fn(os.path.dirname(path)).st_mode & stat.S_IWOTH:
            raise OscUnavailable()
        if stat.S_ISLNK(lstat_fn(path).st_mode):
            path = realpath_fn(path)
            if not os.path.isabs(path) or not _target_dir_is_safe(path, stat_fn, access_fn):
                raise OscUnavailable()
        if not stat.S_ISREG(stat_fn(path).st_mode):
            raise OscUnavailable()
        if not access_fn(path, os.X_OK):
            raise OscUnavailable()
    except (OSError, ValueError):
        raise OscUnavailable() from None
    return path


# --------------------------------------------------------------------------
# Running openstack (read-only)
# --------------------------------------------------------------------------

OSC_TIMEOUT = 60
MAX_STDOUT_BYTES = 4 * 1024 * 1024
MAX_STDERR_BYTES = 4096
MAX_ERROR_LEN = 200

CHILD_PATH = "/usr/bin:/bin"
CHILD_LANG = "C.UTF-8"
# Working directory of the child; see run_subprocess.
CHILD_CWD = "/"
# Proxy settings copied from the parent environment when present. Plain
# http_proxy is not copied: API endpoints are expected to use TLS.
PROXY_ENV = ("https_proxy", "HTTPS_PROXY", "no_proxy", "NO_PROXY")

NO_CLOUD_MESSAGE = "openstack: set cloud (the reader cloud name) in config.yaml"
FORMAT_OPTION_MESSAGE = "openstack: output format is fixed to json; drop -f/--format"
TIMEOUT_MESSAGE = f"openstack timed out after {OSC_TIMEOUT}s"
NOT_FOUND_BINARY_MESSAGE = "openstack CLI could not be found"
START_FAILED_MESSAGE = "openstack CLI could not be started"
TOO_LARGE_MESSAGE = "openstack output is too large (over 4 MiB)"
BAD_JSON_MESSAGE = "openstack output is not valid JSON"
FORBIDDEN_MESSAGE = (
    "403: policy denies this for the reader role \u2014 ask an operator with admin to run it"
)
NOT_FOUND_MESSAGE = "404: not found \u2014 check the name or ID (list the resource first)"
ADMIN_CLI_REFUSED_MESSAGE = (
    "openstack_cli is refused for an admin credential (the HTTP guard cannot protect "
    "a child process); remove openstack_cli from config.yaml"
)
ROLE_UNVERIFIED_MESSAGE = "cannot verify the credential role; openstack_cli refused"
# Role that refuses the subprocess path (compared lower-case, exactly).
ADMIN_ROLE = "admin"

_FORMAT_LONG = "--format"
_FORBIDDEN_RE = re.compile(r"\b403\b|\bforbidden\b|\bpolicy\b", re.IGNORECASE)
# "No server with a name or ID of 'x' exists.", "No Flavor found for x",
# "Could not find resource x", "Not Found (HTTP 404)".
_NOT_FOUND_RE = re.compile(
    r"\b404\b|\bno\b.{0,200}?\b(?:found|exists)\b|\bcould not find\b", re.IGNORECASE
)
# OSC error text may suggest global options (``--os-cloud``) that the guard
# rejects; they are masked so the hint never steers towards them.
_OS_OPTION_RE = re.compile(r"--os-[\w-]*", re.IGNORECASE)
# A hint that points at admin credentials or clouds.yaml (which may hold
# them) is dropped entirely: the agent must never be steered towards using
# more privileged credentials than the reader cloud.
_ADMIN_HINT_RE = re.compile(
    r"clouds\.ya?ml|\badmin[\W_]*(?:credential|cloud|user|password|token|role|account)",
    re.IGNORECASE,
)


class RunResult(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: bytes


Runner = Callable[[List[str], Dict[str, str]], RunResult]
# In-process runner: (args without "openstack", cloud, region) -> RunResult;
# osc_inprocess.run_inprocess.
InprocessRunner = Callable[[List[str], Optional[str], Optional[str]], RunResult]
# Role check of the subprocess path: config -> role names of the reader
# cloud's token (cli.osc_role_check, ReadOnlyCloud.current_role_names).
RoleCheck = Callable[[Config], Sequence[str]]


def run_subprocess(argv: List[str], env: Dict[str, str]) -> RunResult:
    """Default runner: argv list, no shell, no stdin, fixed timeout, cwd ``/``.

    The working directory is pinned to ``/``: openstacksdk reads
    ``./clouds.yaml`` and ``./secure.yaml`` from the current directory before
    the user's config, so an operator's (or a planted) file in whatever
    directory ``ostack`` was started from must never choose the cloud or its
    credentials.

    A timeout is raised as :class:`TimeoutError`; ``FileNotFoundError`` and
    other ``OSError`` propagate (turned into static lines by the caller).
    """
    # Imported here so subprocess is used nowhere else in this module.
    import subprocess  # nosec B404  # guarded openstack argv list without a shell

    try:
        proc = subprocess.run(  # noqa: S603  # nosec B603
            argv,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=OSC_TIMEOUT,
            check=False,
            env=env,
            cwd=CHILD_CWD,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("openstack timed out") from None
    return RunResult(proc.returncode, proc.stdout or b"", proc.stderr or b"")


def child_env(cfg: Config, environ: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """Environment of the ``openstack`` child, built from an allowlist only.

    Nothing else from the parent is inherited, so ``OS_PASSWORD``,
    ``OS_TOKEN``, ``OS_AUTH_URL``, ``OS_CLIENT_CONFIG_FILE``, another
    ``OS_CLOUD`` ... never reach the child; the cloud always comes from the
    config.
    """
    parent = os.environ if environ is None else environ
    env: Dict[str, str] = {}
    home = parent.get("HOME")
    if home:
        env["HOME"] = home
    env["PATH"] = CHILD_PATH
    env["LANG"] = CHILD_LANG
    env["OS_CLOUD"] = cfg.cloud or ""
    if cfg.region:
        env["OS_REGION_NAME"] = cfg.region
    for name in PROXY_ENV:
        value = parent.get(name)
        if value:
            env[name] = value
    return env


def _is_format_option(arg: str) -> bool:
    if arg.startswith("--"):
        name = arg.split("=", 1)[0].lower()
        return name.startswith(_FORMAT_LONG) or (len(name) >= 3 and _FORMAT_LONG.startswith(name))
    if not arg.startswith("-"):
        return False
    # Short cluster: value-less flags until "-c" (its value follows) or "-f".
    for char in arg[1:]:
        if char in "cC":
            return False
        if char in "fF":
            return True
    return False


def _classify_failure(returncode: int, stderr: bytes) -> str:
    text = stderr[-MAX_STDERR_BYTES:].decode("utf-8", errors="replace")
    if _FORBIDDEN_RE.search(text):
        return FORBIDDEN_MESSAGE
    if _NOT_FOUND_RE.search(text):
        return NOT_FOUND_MESSAGE
    lines = [line for line in text.splitlines() if line.strip()]
    # Clean and check the whole line before truncating, so a cut cannot
    # hide a banned hint ("clouds.ya...").
    hint = clean_line(lines[-1], MAX_STDERR_BYTES) if lines else ""
    hint = _OS_OPTION_RE.sub("<option>", hint)
    if _ADMIN_HINT_RE.search(hint):
        hint = ""
    message = f"openstack failed (exit {returncode})" + (f": {hint}" if hint else "")
    return truncate(message, MAX_ERROR_LEN)


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-standard JSON constant")


def _finite_float(text: str) -> float:
    # "1e999" parses to inf; only finite numbers are valid JSON data here.
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite JSON number")
    return value


def _parse_output(stdout: bytes) -> Any:
    if len(stdout) > MAX_STDOUT_BYTES:
        raise OscError(TOO_LARGE_MESSAGE)
    try:
        data = json.loads(
            stdout.decode("utf-8"), parse_constant=_reject_constant, parse_float=_finite_float
        )
    except (ValueError, RecursionError):
        raise OscError(BAD_JSON_MESSAGE) from None
    if not isinstance(data, (list, dict)):
        raise OscError(BAD_JSON_MESSAGE)
    try:
        return redact_obj(data)
    except RecursionError:
        raise OscError(BAD_JSON_MESSAGE) from None


def run_openstack(
    cfg: Config,
    args: Sequence[str],
    *,
    runner: Runner = run_subprocess,
    resolve: Callable[[Config], str] = resolve_openstack,
    inprocess: Optional[InprocessRunner] = None,
    role_check: Optional[RoleCheck] = None,
) -> Any:
    """Run one read-only ``openstack`` command; return its redacted JSON data.

    ``args`` is the argv without ``openstack``. Order: the read-only guard
    (:class:`ostack_agent.readonly.ReadOnlyViolation` propagates), format
    options rejected, ``cloud`` required; nothing runs before these checks.
    Then, when ``openstack_cli`` is not set and ``inprocess`` is given,
    ``inprocess(args, cloud, region)`` runs the command in-process (its
    :class:`ReadOnlyViolation`/:class:`OscError` propagate unchanged; no
    binary is resolved). Otherwise the binary is resolved again (no cache)
    and ``[<binary>, *args, "-f", "json"]`` is run with :func:`child_env`;
    when ``role_check`` is given it runs first on that path only (see
    :func:`check_subprocess_role`), before the binary is resolved. Both
    results go through the same failure classification and JSON parsing.
    Failures raise :class:`OscError` with one line.
    """
    check_openstack_argv(args)
    tokens = list(args)
    # Guard the exact list that is run (args may be a one-shot iterable).
    check_openstack_argv(tokens)
    if any(_is_format_option(arg) for arg in tokens):
        raise OscError(FORMAT_OPTION_MESSAGE)
    if not cfg.cloud:
        raise OscError(NO_CLOUD_MESSAGE)
    if cfg.openstack_cli is None and inprocess is not None:
        result = inprocess(list(tokens), cfg.cloud, cfg.region)
    else:
        if role_check is not None:
            check_subprocess_role(cfg, role_check)
        result = _run_binary(cfg, tokens, runner, resolve)
    return _result_data(result)


def check_subprocess_role(cfg: Config, role_check: RoleCheck) -> None:
    """Refuse the subprocess path for an admin credential; fail closed.

    The HTTP guard cannot protect a child process, so the ``openstack``
    binary only runs with a credential whose token has no ``admin`` role
    (implied roles are in the token). :class:`OscError` with
    :data:`ADMIN_CLI_REFUSED_MESSAGE` when it has; with
    :data:`ROLE_UNVERIFIED_MESSAGE` when the roles cannot be read (any
    error of ``role_check``, a result that is not a list/tuple of strings,
    or no role at all). Neither message echoes a detail.
    """
    try:
        roles = role_check(cfg)
        valid = isinstance(roles, (list, tuple)) and all(isinstance(r, str) for r in roles)
        names = {role.strip().lower() for role in roles} if valid else set()
    except Exception:  # fail closed on any role check failure, never echo it
        raise OscError(ROLE_UNVERIFIED_MESSAGE) from None
    names.discard("")
    if not names:
        raise OscError(ROLE_UNVERIFIED_MESSAGE)
    if ADMIN_ROLE in names:
        raise OscError(ADMIN_CLI_REFUSED_MESSAGE)


def _run_binary(
    cfg: Config, tokens: List[str], runner: Runner, resolve: Callable[[Config], str]
) -> RunResult:
    binary = resolve(cfg)
    argv = [binary, *tokens, "-f", "json"]
    try:
        return runner(argv, child_env(cfg))
    except TimeoutError:
        raise OscError(TIMEOUT_MESSAGE) from None
    except FileNotFoundError:
        raise OscError(NOT_FOUND_BINARY_MESSAGE) from None
    except (OSError, ValueError):
        raise OscError(START_FAILED_MESSAGE) from None


def _result_data(result: RunResult) -> Any:
    """Redacted JSON data of a run; :class:`OscError` for a failed run."""
    if result.returncode != 0:
        raise OscError(_classify_failure(result.returncode, result.stderr or b""))
    return _parse_output(result.stdout or b"")
