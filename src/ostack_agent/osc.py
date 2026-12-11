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
  cannot be verified, fail closed). The role check and the child read the
  same ``clouds.yaml`` (and ``secure.yaml``), pinned once per call by
  :func:`pin_clouds_files`.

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

Only the standard library and PyYAML (to check the pinned clouds files) are
used (``subprocess`` only inside the default runner), the binary resolution
file system calls and both runners are injectable for tests, and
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
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    Optional,
    Sequence,
    Tuple,
)

import yaml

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
# Role-neutral: the credential may hold any role (reader, member or admin), so
# the text names no role and suggests no wider access; same text as
# ``api.client.FORBIDDEN_MESSAGE``.
FORBIDDEN_MESSAGE = "403: policy denies this for the current credential (final, not retried)"
NOT_FOUND_MESSAGE = "404: not found \u2014 check the name or ID (list the resource first)"
ADMIN_CLI_REFUSED_MESSAGE = (
    "openstack_cli is refused for an admin credential (the HTTP guard cannot protect "
    "a child process); remove openstack_cli from config.yaml"
)
ROLE_UNVERIFIED_MESSAGE = "cannot verify the credential role; openstack_cli refused"
# Fixed clouds.yaml/secure.yaml search of the subprocess path, first regular
# file wins: <HOME>/.config/openstack, then /etc/openstack. No cwd, no
# OS_CLIENT_CONFIG_FILE/XDG_CONFIG_HOME of the parent.
USER_OPENSTACK_DIR = os.path.join(".config", "openstack")
SITE_OPENSTACK_DIR = "/etc/openstack"
CLOUDS_FILE = "clouds.yaml"
SECURE_FILE = "secure.yaml"
# Secure file pinned when none exists: an empty file, so openstacksdk merges
# nothing and never searches further.
NO_SECURE_FILE = os.devnull
# Largest pinned clouds.yaml/secure.yaml that is read.
MAX_CLOUDS_FILE_BYTES = 1024 * 1024
# Role that refuses the subprocess path (compared lower-case, exactly).
ADMIN_ROLE = "admin"

# Most items a list of ``ostack os`` returns (equal to cli.MAX_LIST_FETCH,
# kept equal by a test; this module does not import cli).
OS_LIST_LIMIT = 500
# List commands whose python-openstackclient command has ``--limit``; when
# the user gives no limit, ``--limit OS_LIST_LIMIT + 1`` is appended so the
# server returns at most one item more than is shown (best effort: OSC or
# the service may still page further; the hard bound is the cut in
# ``cli.os_command``). A fixed table, never derived from the argv.
LIMIT_LIST_COMMANDS: FrozenSet[Tuple[str, ...]] = frozenset(
    {
        ("server", "list"),
        ("flavor", "list"),
        ("image", "list"),
        ("volume", "list"),
        ("volume", "snapshot", "list"),
        ("volume", "backup", "list"),
    }
)
LIMIT_MESSAGE = f"--limit must be between 1 and {OS_LIST_LIMIT}"

# Commands of ``readonly.OPENSTACK_COMMANDS`` that python-openstackclient
# only knows through a plugin: resource prefix -> (pip package, entry point
# name in the PLUGIN_ENTRY_POINT_GROUP group of that package's metadata).
# The entry point names were checked against the published wheels
# (osc-placement 4.9.1, python-octaviaclient 3.15.0, python-heatclient
# 5.3.0). A prefix matches whole command words; the longest prefix wins. A
# fixed table: the package named in PLUGIN_MISSING_MESSAGE only ever comes
# from here, never from the argv.
PLUGIN_ENTRY_POINT_GROUP = "openstack.cli.extension"
PLUGIN_COMMANDS: Tuple[Tuple[str, Tuple[str, str]], ...] = (
    ("resource provider", ("osc-placement", "placement")),
    ("trait", ("osc-placement", "placement")),
    ("loadbalancer", ("python-octaviaclient", "load_balancer")),
    ("stack", ("python-heatclient", "orchestration")),
)
# pip package -> entry point name, derived from PLUGIN_COMMANDS.
PLUGIN_ENTRY_POINTS: Dict[str, str] = {
    package: entry_point for _prefix, (package, entry_point) in PLUGIN_COMMANDS
}
_PLUGIN_MATCH_ORDER: Tuple[Tuple[Tuple[str, ...], str], ...] = tuple(
    sorted(
        ((tuple(prefix.split()), package) for prefix, (package, _ep) in PLUGIN_COMMANDS),
        key=lambda item: (-len(item[0]), item[0]),
    )
)
PLUGIN_MISSING_MESSAGE = "openstack plugin not installed: {package}"


def plugin_for(tokens: Sequence[str]) -> Optional[str]:
    """The pip package of the OSC plugin that provides the command, or None.

    ``tokens`` is an argv that already passed
    :func:`ostack_agent.readonly.check_openstack_argv` (command words
    first). None for a command of python-openstackclient itself (server,
    flavor, volume, network, ...). Pure; the result only comes from
    :data:`PLUGIN_COMMANDS`.
    """
    words = tuple(tokens)
    for prefix, package in _PLUGIN_MATCH_ORDER:
        if words[: len(prefix)] == prefix:
            return package
    return None


def plugin_missing_message(package: str) -> str:
    """The fixed one-line refusal for a missing plugin of the table."""
    if package not in PLUGIN_ENTRY_POINTS:
        raise ValueError("unknown plugin package")
    return PLUGIN_MISSING_MESSAGE.format(package=package)


_LIMIT_LONG = "--limit"
# Shortest abbreviation of --limit that is recognized ("--li").
_LIMIT_MIN_LEN = 4
_LIMIT_VALUE_RE = re.compile(r"[0-9]{1,6}")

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


class CloudsFiles(NamedTuple):
    """The ``clouds.yaml`` and ``secure.yaml`` pinned for the subprocess path."""

    config: str
    secure: str


# Role check of the subprocess path: (config, pinned files) -> role names of
# the reader cloud's token, loaded from those files only (cli.osc_role_check,
# ReadOnlyCloud.current_role_names).
RoleCheck = Callable[[Config, CloudsFiles], Sequence[str]]


def _first_regular_file(
    dirs: Sequence[str], name: str, lstat_fn: Callable[[str], os.stat_result]
) -> Optional[str]:
    for directory in dirs:
        path = os.path.join(directory, name)
        try:
            mode = lstat_fn(path).st_mode
        except FileNotFoundError:
            continue
        # A symlink, directory, FIFO ... is refused, never skipped.
        if not stat.S_ISREG(mode):
            raise OscError(ROLE_UNVERIFIED_MESSAGE)
        return path
    return None


def pin_clouds_files(
    cloud: str,
    environ: Optional[Mapping[str, str]] = None,
    *,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
) -> CloudsFiles:
    """Pin the one ``clouds.yaml`` (and ``secure.yaml``) of the subprocess path.

    Searched in ``<HOME>/.config/openstack`` then ``/etc/openstack`` (``HOME``
    of ``environ``, the value :func:`child_env` hands to the child); the
    first existing entry must be a regular file (not a symlink) that loads
    as a YAML mapping (see :func:`_require_loadable`), and the entry of
    ``cloud`` must not use a vendor profile (see :func:`_check_cloud_entry`).
    The cwd,
    ``OS_CLIENT_CONFIG_FILE``, ``XDG_CONFIG_HOME`` and other ``OS_*`` values
    of the parent play no part. Without ``secure.yaml`` the secure file is
    :data:`NO_SECURE_FILE`. Fail closed: :class:`OscError` with
    :data:`ROLE_UNVERIFIED_MESSAGE` (no path, no detail) when ``HOME`` is
    missing or not absolute, no ``clouds.yaml`` exists, an entry is not a
    regular file, cannot be read or is not a YAML mapping, the cloud entry is
    missing or uses a profile, or a lookup fails.
    """
    parent = os.environ if environ is None else environ
    home = parent.get("HOME")
    if not isinstance(home, str) or not os.path.isabs(home) or "\x00" in home:
        raise OscError(ROLE_UNVERIFIED_MESSAGE)
    dirs = (os.path.join(home, USER_OPENSTACK_DIR), SITE_OPENSTACK_DIR)
    try:
        config = _first_regular_file(dirs, CLOUDS_FILE, lstat_fn)
        secure = _first_regular_file(dirs, SECURE_FILE, lstat_fn)
    except (OSError, ValueError):
        raise OscError(ROLE_UNVERIFIED_MESSAGE) from None
    if config is None:
        raise OscError(ROLE_UNVERIFIED_MESSAGE)
    _check_cloud_entry(_require_loadable(config), cloud, required=True)
    if secure is not None:
        _check_cloud_entry(_require_loadable(secure), cloud, required=False)
    return CloudsFiles(config, NO_SECURE_FILE if secure is None else secure)


def _check_cloud_entry(data: Dict[Any, Any], cloud: str, *, required: bool) -> None:
    """Fail closed unless ``clouds.<cloud>`` is a mapping without a vendor
    profile (``profile`` or legacy ``cloud``): the child merges
    ``clouds-public.yaml`` profiles (which can change the project scope)
    from locations the role check does not read. ``required=False``
    (secure.yaml) also accepts no ``clouds`` section or no entry.
    """
    clouds = data.get("clouds")
    entry = clouds.get(cloud) if isinstance(clouds, dict) else None
    if entry is None and not required and (clouds is None or isinstance(clouds, dict)):
        return
    if not isinstance(entry, dict) or "profile" in entry or "cloud" in entry:
        raise OscError(ROLE_UNVERIFIED_MESSAGE)


def _require_loadable(path: str) -> Dict[Any, Any]:
    """Fail closed unless ``path`` loads as a YAML mapping.

    openstacksdk silently skips an unreadable or invalid file and goes on to
    the next location, which the child would search but the role check does
    not; so a pinned file must be readable (no symlink, regular, at most
    :data:`MAX_CLOUDS_FILE_BYTES`) and parse to a mapping.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CLOUDS_FILE_BYTES:
                raise ValueError("not a usable clouds file")
            raw = os.read(fd, MAX_CLOUDS_FILE_BYTES + 1)
        finally:
            os.close(fd)
        if len(raw) > MAX_CLOUDS_FILE_BYTES:
            raise ValueError("clouds file too large")
        data = yaml.safe_load(raw.decode("utf-8"))
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        raise OscError(ROLE_UNVERIFIED_MESSAGE) from None
    if not isinstance(data, dict):
        raise OscError(ROLE_UNVERIFIED_MESSAGE)
    return data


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


def child_env(
    cfg: Config,
    environ: Optional[Mapping[str, str]] = None,
    clouds: Optional[CloudsFiles] = None,
) -> Dict[str, str]:
    """Environment of the ``openstack`` child, built from an allowlist only.

    Nothing else from the parent is inherited, so ``OS_PASSWORD``,
    ``OS_TOKEN``, ``OS_AUTH_URL``, the parent's ``OS_CLIENT_CONFIG_FILE``,
    another ``OS_CLOUD`` ... never reach the child; the cloud always comes
    from the config. ``clouds`` (the files of :func:`pin_clouds_files`) is
    passed as ``OS_CLIENT_CONFIG_FILE``/``OS_CLIENT_SECURE_FILE``: openstacksdk
    puts those first in its search list, so they win over every other
    location (``/clouds.yaml`` in the cwd included).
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
    if clouds is not None:
        env["OS_CLIENT_CONFIG_FILE"] = clouds.config
        env["OS_CLIENT_SECURE_FILE"] = clouds.secure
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


def _is_limit_option(arg: str) -> bool:
    """``--li``, ``--lim``, ``--limi``, ``--limit`` (any case, ``=value`` too)."""
    if not arg.startswith("--"):
        return False
    name = arg.split("=", 1)[0].lower()
    return len(name) >= _LIMIT_MIN_LEN and _LIMIT_LONG.startswith(name)


def _valid_limit_value(value: Optional[str]) -> bool:
    if value is None or not _LIMIT_VALUE_RE.fullmatch(value):
        return False
    return 1 <= int(value) <= OS_LIST_LIMIT


def check_limit_option(tokens: Sequence[str]) -> bool:
    """Validate the user's limit option; return whether one was given.

    At most one limit option (see :func:`_is_limit_option`), as
    ``--limit N`` or ``--limit=N``, with N an ASCII decimal integer
    1..:data:`OS_LIST_LIMIT`. Anything else raises :class:`OscError` with
    the fixed :data:`LIMIT_MESSAGE` (the value is never echoed).
    """
    positions = [i for i, arg in enumerate(tokens) if _is_limit_option(arg)]
    if not positions:
        return False
    if len(positions) > 1:
        raise OscError(LIMIT_MESSAGE)
    index = positions[0]
    arg = tokens[index]
    if "=" in arg:
        value: Optional[str] = arg.split("=", 1)[1]
    else:
        value = tokens[index + 1] if index + 1 < len(tokens) else None
    if not _valid_limit_value(value):
        raise OscError(LIMIT_MESSAGE)
    return True


def with_default_limit(tokens: List[str], user_limit: bool) -> List[str]:
    """``tokens`` plus ``--limit OS_LIST_LIMIT + 1`` for a command of
    :data:`LIMIT_LIST_COMMANDS` without a user limit; otherwise unchanged."""
    if user_limit:
        return list(tokens)
    for command in LIMIT_LIST_COMMANDS:
        if tuple(tokens[: len(command)]) == command:
            return [*tokens, _LIMIT_LONG, str(OS_LIST_LIMIT + 1)]
    return list(tokens)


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
    environ: Optional[Mapping[str, str]] = None,
) -> Any:
    """Run one read-only ``openstack`` command; return its redacted JSON data.

    ``args`` is the argv without ``openstack``. Order: the read-only guard
    (:class:`ostack_agent.readonly.ReadOnlyViolation` propagates), format
    options rejected, ``cloud`` required, the user's limit option checked
    (:func:`check_limit_option`); nothing runs before these checks. A list
    command of :data:`LIMIT_LIST_COMMANDS` without a user limit gets
    ``--limit OS_LIST_LIMIT + 1`` appended (:func:`with_default_limit`) and
    the result is guarded again.
    Then, when ``openstack_cli`` is not set and ``inprocess`` is given,
    ``inprocess(args, cloud, region)`` runs the command in-process (its
    :class:`ReadOnlyViolation`/:class:`OscError` propagate unchanged; no
    binary is resolved). Otherwise the binary is resolved again (no cache)
    and ``[<binary>, *args, "-f", "json"]`` is run with :func:`child_env`.
    On that path only, and before the binary is resolved: ``role_check`` is
    required (without it the path is refused, fail closed), the
    ``clouds.yaml``/``secure.yaml`` are pinned once by
    :func:`pin_clouds_files` from ``environ`` (default ``os.environ``), and
    the role check (see :func:`check_subprocess_role`) and the child both
    get exactly those files. Both results go through the same failure
    classification and JSON parsing. Failures raise :class:`OscError` with
    one line.
    """
    check_openstack_argv(args)
    tokens = list(args)
    # Guard the exact list that is run (args may be a one-shot iterable).
    check_openstack_argv(tokens)
    if any(_is_format_option(arg) for arg in tokens):
        raise OscError(FORMAT_OPTION_MESSAGE)
    if not cfg.cloud:
        raise OscError(NO_CLOUD_MESSAGE)
    tokens = with_default_limit(tokens, check_limit_option(tokens))
    # Guard the argv that is run, the added limit included.
    check_openstack_argv(tokens)
    if cfg.openstack_cli is None and inprocess is not None:
        result = inprocess(list(tokens), cfg.cloud, cfg.region)
    else:
        if role_check is None:
            raise OscError(ROLE_UNVERIFIED_MESSAGE)
        # One snapshot for the pin and the child, so both see the same HOME.
        parent = dict(os.environ if environ is None else environ)
        clouds = pin_clouds_files(cfg.cloud, parent)
        check_subprocess_role(cfg, role_check, clouds)
        result = _run_binary(cfg, tokens, runner, resolve, child_env(cfg, parent, clouds))
    return _result_data(result)


def check_subprocess_role(cfg: Config, role_check: RoleCheck, clouds: CloudsFiles) -> None:
    """Refuse the subprocess path for an admin credential; fail closed.

    The HTTP guard cannot protect a child process, so the ``openstack``
    binary only runs with a credential whose token has no ``admin`` role
    (implied roles are in the token); ``role_check(cfg, clouds)`` reads the
    cloud from the pinned files only. :class:`OscError` with
    :data:`ADMIN_CLI_REFUSED_MESSAGE` when it has; with
    :data:`ROLE_UNVERIFIED_MESSAGE` when the roles cannot be read (any
    error of ``role_check``, a result that is not a list/tuple of strings,
    or no role at all). Neither message echoes a detail.
    """
    try:
        roles = role_check(cfg, clouds)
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
    cfg: Config,
    tokens: List[str],
    runner: Runner,
    resolve: Callable[[Config], str],
    env: Dict[str, str],
) -> RunResult:
    binary = resolve(cfg)
    argv = [binary, *tokens, "-f", "json"]
    try:
        return runner(argv, env)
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
