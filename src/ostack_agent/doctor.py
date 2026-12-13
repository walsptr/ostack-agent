"""``ostack-agent doctor``: checks of the agent installation (R3-24a/b/c/d/e, M5.4 5b).

Each check returns one :class:`CheckResult` (``PASS``, ``WARN`` or
``FAIL`` with a fixed hint). The checks of this module, in this order:

- ``config``: ``config.yaml`` is valid (:func:`ostack_agent.config.load_config`);
  the text of a :class:`ConfigError` is never shown (``ostack detect`` does);
- ``clouds``: the agent's ``clouds.yaml`` at the fixed path
  :data:`CLOUDS_REL` below the passwd home (the file that
  operator's reader credential script of README step 2 writes; ``OS_CLIENT_CONFIG_FILE``,
  ``./clouds.yaml`` and ``/etc/openstack`` are not looked at) is a regular
  file of this user, not a symlink, without any group or other permission
  bit, at most :data:`CLOUDS_MAX_BYTES`, a YAML mapping whose ``clouds``
  mapping has the entry named by ``cloud`` in ``config.yaml``. An entry
  whose ``auth_type`` is not ``v3applicationcredential`` is a ``WARN``.
  The file is opened with :data:`CLOUDS_FLAGS` and checked with ``fstat`` on
  the same descriptor; it is parsed only by ``yaml.safe_load``. Nothing of
  the file (values, secrets, ``auth_url``) is ever shown: only the cloud
  name from the validated config. No network, no process;
- ``cloud-auth``: one light authentication with the agent's credential:
  the read tool of this installation runs as a child process with the
  fixed argv ``<venv bin>/ostack info quota`` (:data:`CLOUD_AUTH_ARGS`,
  ``<venv bin>`` from :func:`ostack_agent.launcher.default_venv_bin`),
  :data:`CLOUD_AUTH_TIMEOUT` seconds and an environment built from
  nothing (:func:`_cloud_auth_env`: ``PATH``, ``LANG``, the passwd
  ``HOME`` and ``OSTACK_CONFIG`` only when the caller set it to an absolute
  path), so no ``OS_*`` variable of the caller can change the cloud. Exit
  0 is a ``PASS``; anything else is a ``FAIL`` with a fixed hint. Its
  output is never shown nor parsed. Skipped (``WARN``, no process) unless
  the config is valid, sets ``cloud`` and the ``clouds`` check is
  ``PASS`` or ``WARN``;
- ``credential-expiry``: how long the reader credential stays valid: the
  same read tool, environment and timeout as ``cloud-auth`` with the fixed
  argv ``<venv bin>/ostack info credential --json``
  (:data:`CREDENTIAL_EXPIRY_ARGS`). Its stdout is parsed strictly
  (:func:`_parse_expiry`: UTF-8, one JSON object; ``expires_in_seconds`` an
  ``int`` that is not a ``bool``, or ``null`` with ``expires_at`` exactly
  ``never`` or ``unknown``); no other field is read and nothing of the
  output (id, name, raw ``expires_at``) is ever shown, only the remaining
  time formatted here from the integer (:func:`_format_remaining`). At least
  :data:`CREDENTIAL_WARN_SECONDS` left is a ``PASS``, less a ``WARN``,
  ``<= 0`` a ``FAIL``; ``never``, ``unknown``, a non-zero exit, a timeout, a
  start error and any other output are a ``WARN`` with a fixed hint (authentication already
  works). The remaining time is computed by the child with its clock (one
  source of truth), never again here. A really expired credential usually
  makes ``cloud-auth`` fail first, so the ``FAIL`` here catches a race.
  Skipped (``WARN``, no process) unless ``cloud-auth`` is ``PASS``;
- ``credential-role``: the role class of the reader credential, from the
  SAME child run as ``credential-expiry`` (:func:`_credential_child` keeps
  its exit code and stdout in :class:`_State`: one process for both
  checks). Only ``role`` (exactly ``admin``, ``member``, ``reader`` or
  ``unknown``) and ``access_rules`` (an ``int`` that is not a ``bool``,
  ``>= 0``, or ``null``) are read (:func:`_parse_role`); any other shape, a
  non-zero exit, a timeout or a start error is a ``WARN`` with the fixed
  :data:`ROLE_UNREADABLE`. ``reader`` is a ``PASS``; ``admin`` is always a
  ``WARN`` (``read-only enforced by ostack-agent``; access rules, when set,
  cannot be verified from the client), ``member`` and ``unknown`` are a
  ``WARN``. Skipped (``WARN``, no process) unless ``cloud-auth`` is ``PASS``.
  The line chat banner of ``ostack-agent`` runs the same child once more
  through :func:`probe_credential_role` (without the ``cloud-auth`` gate,
  timeout :data:`BANNER_CREDENTIAL_TIMEOUT`) and gets only the role class;
- ``profile``: the deploy root (from the config, else
  :data:`ostack_agent.launcher.DEFAULT_DEPLOY_ROOT`) with its skills
  directory, the runtime profile (not a symlink, a regular file, sha256 =
  :data:`ostack_agent.launcher.PROFILE_SHA256`), no
  ``.claude/settings.local.json`` and no ``.claude/settings.json`` other
  than an exact copy of the profile: the same helpers as
  :func:`ostack_agent.launcher.preflight`;
- ``nodes``: for ``platform: rhosp`` every configured node answers the
  wrapper request ``version`` over ssh with exactly
  :data:`ostack_agent.platform.rhosp.WRAPPER_VERSION_LINE`
  (:meth:`ostack_agent.platform.rhosp.RhospAdapter.wrapper_versions`: the
  allowlisted ssh argv of the ``ostack`` tool, one node after the other).
  The hint names at most :data:`MAX_NODE_NAMES` failing nodes from the
  config; no address, ssh error or wrapper output is shown. Other
  platforms and a config without nodes are a ``WARN`` without ssh;
- ``provider-cli``: for the ``claude-code`` provider (the default, also when
  the config is invalid) the Claude CLI installed below the passwd home
  (:func:`ostack_agent.launcher.installed_claude`) answers ``--version``
  with a strict version string, then the login: first the token stored by
  ``ostack-agent login`` (:attr:`DoctorIO.token_state`, by default
  :func:`stored_token_state`: :func:`ostack_agent.provider_token.load_token`,
  the same validation as ``ostack-agent status`` and chat/ask; called at
  most once, only here, the token itself is discarded at once). A stored
  token is a ``PASS``; an unusable one (or any other answer, or an
  exception) is a ``FAIL`` (chat/ask fail closed on it and never fall back
  to another login). Only without a stored token the login file
  :data:`CLAUDE_CREDENTIALS_REL` of the Claude CLI must exist as a regular
  file (only ``lstat``: its content is never read; missing means ``WARN``).
  The ``openai-compat`` provider uses no CLI: ``PASS`` without a process
  and without looking at the token;
- ``isolation-overcloudrc``: :data:`OVERCLOUDRC_PATH` (the director
  credentials of the TripleO ``stack`` user) must not open for this user.
  It is opened with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK`` and closed at
  once: not one byte is read. Opened means ``FAIL``; ``EACCES``,
  ``ENOENT``, ``ENOTDIR`` and ``ELOOP`` mean ``PASS``;
- ``isolation-sudo``: ``sudo -n true`` (:data:`SUDO_ARGV`) must fail: a
  password-less sudo is a ``FAIL``; no ``sudo`` at all is a ``PASS``;
- ``extras``: the optional extras ``[tui]`` (``prompt_toolkit``) and
  ``[osc]`` (``openstackclient``) are found by
  :func:`importlib.util.find_spec` (nothing is imported); a missing extra is
  a ``WARN``, never a ``FAIL``;
- ``locale``: ``LC_ALL=C.UTF-8 locale charmap`` (:data:`LOCALE_ARGV`,
  ``LC_ALL`` = :data:`CHECK_LOCALE`) must exit 0 and print exactly
  ``UTF-8``: the install scripts run Ansible with that locale. Anything
  else is a ``WARN`` (the agent runtime itself needs no Ansible), never a
  ``FAIL``; no locale is set in this process.

A check that raises anything unexpected is a ``FAIL`` with the fixed
:data:`UNEXPECTED_HINT`, so ``doctor`` never prints a traceback. Hints are
constants: no path below a home directory, no file content, no secret.

Read-only: no file is written and this process opens no socket. The
local processes are the five fixed argument lists above, started by
:func:`run_process` (no shell, no stdin, stderr discarded,
:data:`RUN_TIMEOUT` or :data:`CLOUD_AUTH_TIMEOUT`, an explicit minimal
environment, never ``os.environ``); their output is never shown, only a
validated version number, remaining time or role class. The network access
to the cloud of ``cloud-auth``, ``credential-expiry`` and ``credential-role``
happens only in their
child processes (the read tool), never
in this process: no OpenStack library is imported here. The ``nodes``
check runs ssh through the runner of the read tool
(:func:`ostack_agent.platform.rhosp.run_ssh`, the same environment and
argv as ``ostack logs``/``ostack node``) and only ever sends ``version``.
Every I/O function is injectable (:class:`DoctorIO`) so the checks are
tested with fakes. Only the standard library, PyYAML (``safe_load`` of
``clouds.yaml``) and the package's config, launcher, provider token (read
only, :func:`ostack_agent.provider_token.load_token`) and RHOSP platform
modules are used; no read tool module imports this one.
"""

import errno
import importlib.util
import json
import os
import re
import stat
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import yaml

from ostack_agent import launcher, provider_token
from ostack_agent.config import Config, ConfigError, load_config
from ostack_agent.platform import rhosp

PASS = "PASS"  # noqa: S105  # nosec B105  # a check state, not a password
WARN = "WARN"
FAIL = "FAIL"
STATES = (PASS, WARN, FAIL)

#: The director credentials of the TripleO ``stack`` user (fixed path).
OVERCLOUDRC_PATH = "/home/stack/overcloudrc"
# Opened only to learn whether it can be opened; closed without a read.
OVERCLOUDRC_FLAGS = (
    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | getattr(os, "O_CLOEXEC", 0)
)
# Errors that prove the file cannot be opened by this user.
NOT_OPENABLE_ERRNOS = (errno.EACCES, errno.ENOENT, errno.ENOTDIR, errno.ELOOP)

#: The agent's clouds.yaml below the passwd home (fixed, as written by
#: the operator's reader credential script, README step 2; the script is
#: deliberately never named in the agent package).
CLOUDS_REL = ".config/openstack/clouds.yaml"
#: Opened read-only, never following a final symlink, never blocking.
CLOUDS_FLAGS = (
    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | getattr(os, "O_CLOEXEC", 0)
)
#: Largest clouds.yaml that is parsed.
CLOUDS_MAX_BYTES = 1024 * 1024
#: Bytes asked for per read of clouds.yaml.
CLOUDS_READ_CHUNK = 65536
#: The ``auth_type`` written by the reader credential script.
CLOUDS_AUTH_TYPE = "v3applicationcredential"

#: The only command of ``isolation-sudo`` (fixed absolute path, no shell).
SUDO_ARGV: Tuple[str, ...] = ("/usr/bin/sudo", "-n", "true")
#: The only command of ``locale`` (fixed absolute path, no shell) and the
#: locale it is asked about (``LC_ALL`` of the child, nothing else added).
LOCALE_ARGV: Tuple[str, ...] = ("/usr/bin/locale", "charmap")
CHECK_LOCALE = "C.UTF-8"
#: The exact stdout (one final newline removed) of an available locale.
LOCALE_CHARMAP = b"UTF-8"
#: ``PATH`` of every child process (never the caller's).
CHILD_PATH = "/usr/bin:/bin"
CHILD_LANG = "C.UTF-8"
#: Working directory of every child process.
CHILD_CWD = "/"
#: Seconds before a child process is killed.
RUN_TIMEOUT = 10
#: The read tool started by ``cloud-auth`` (in the venv ``bin``) and its
#: only arguments: the quotas of the credential's own project.
OSTACK_TOOL = "ostack"
CLOUD_AUTH_ARGS: Tuple[str, ...] = ("info", "quota")
#: Seconds before the ``cloud-auth`` child process is killed.
CLOUD_AUTH_TIMEOUT = 30
#: The only arguments of the ``credential-expiry`` read tool child: the
#: expiry of the application credential the configured cloud uses.
CREDENTIAL_EXPIRY_ARGS: Tuple[str, ...] = ("info", "credential", "--json")
#: Below this many seconds left the reader credential is a ``WARN``.
CREDENTIAL_WARN_SECONDS = 86400
# The timeout of the one credential child of the chat banner
# (probe_credential_role): short, so the chat never waits long for it.
BANNER_CREDENTIAL_TIMEOUT = 8
#: The caller's variable passed on to the ``cloud-auth`` child (absolute only).
CONFIG_ENV_VAR = "OSTACK_CONFIG"
#: Bytes of child stdout kept before anything is parsed.
MAX_STDOUT_BYTES = 4096
#: The login file of the Claude CLI below the passwd home (only ``lstat``).
CLAUDE_CREDENTIALS_REL = ".claude/.credentials.json"
#: A strict version at the start of the first line of ``claude --version``.
VERSION_RE = re.compile(r"\A(\d{1,4}\.\d{1,4}\.\d{1,4})(?:[ \t]|\Z)")

#: ``(module, extra, purpose)`` of the optional extras.
EXTRAS: Tuple[Tuple[str, str, str], ...] = (
    ("prompt_toolkit", "tui", "full-screen chat"),
    ("openstackclient", "osc", "ostack os"),
)

UNEXPECTED_HINT = "the check failed unexpectedly; run it again or report it"
CONFIG_OK = "config.yaml is valid"
CONFIG_BAD = "config.yaml is invalid or unreadable; 'ostack detect' shows why"
CLOUDS_NO_CONFIG = "clouds.yaml not checked: config.yaml is invalid"
CLOUDS_NO_CLOUD = (
    "config.yaml sets no cloud; set cloud: overcloud-reader "
    "(the entry of the reader credential, README step 2)"
)
CLOUDS_NO_HOME = "clouds.yaml not checked: this user has no absolute passwd home directory"
CLOUDS_MISSING = (
    "clouds.yaml of this user is missing; an operator creates the reader credential (README step 2)"
)
CLOUDS_SYMLINK = "clouds.yaml of this user is a symlink; replace it with a regular file"
CLOUDS_NOT_REGULAR = "clouds.yaml of this user is not a regular file; replace it"
CLOUDS_NOT_OWNED = (
    "clouds.yaml is not owned by this user; an operator recreates the reader credential "
    "(README step 2)"
)
CLOUDS_MODE = "clouds.yaml is accessible to group or others; run chmod 600 on it as this user"
CLOUDS_TOO_LARGE = "clouds.yaml is larger than 1 MiB; it is not parsed"
CLOUDS_UNKNOWN = "clouds.yaml of this user cannot be checked (permission or I/O error)"
CLOUDS_BAD_YAML = "clouds.yaml is not valid YAML or not a mapping with a clouds mapping"
CLOUDS_NO_ENTRY = (
    "clouds.yaml has no entry '{cloud}' (or it is not a mapping); "
    "an operator creates the reader credential (README step 2)"
)
CLOUDS_OK = "clouds.yaml is private to this user and has the entry '{cloud}'"
CLOUDS_NOT_APPCRED = (
    "clouds.yaml entry '{cloud}' is not an application credential; "
    "an operator creates the reader credential (README step 2: reader role, expiring)"
)
CLOUD_AUTH_SKIPPED = "cloud authentication not tried: fix the config and clouds checks first"
CLOUD_AUTH_NO_TOOL = (
    "the ostack tool of this installation is missing or not executable; reinstall ostack-agent"
)
CLOUD_AUTH_OK = "authenticated and read quotas with cloud '{cloud}'"
CLOUD_AUTH_FAILED = (
    "authentication or quota read with cloud '{cloud}' failed (wrong or expired credential, "
    "Keystone unreachable or policy); run 'ostack info quota' as the agent user to see why"
)
CLOUD_AUTH_TIMED_OUT = (
    "authentication with cloud '{cloud}' timed out after {seconds} seconds "
    "(Keystone unreachable?); run 'ostack info quota' as the agent user to see why"
)
CLOUD_AUTH_NOT_STARTED = "the ostack tool could not be started; reinstall ostack-agent"
CREDENTIAL_SKIPPED = "not checked: cloud authentication did not pass"
CREDENTIAL_UNREADABLE = (
    "expiry not readable (not an application credential, policy or missing access rule; "
    "run 'ostack info credential' as the agent user)"
)
CREDENTIAL_TIMED_OUT = (
    "expiry read timed out after {seconds} seconds; "
    "run 'ostack info credential' as the agent user to see why"
)
CREDENTIAL_EXPIRED = "reader credential has expired; an operator rotates it (README step 2)"
CREDENTIAL_SOON = (
    "reader credential expires in {remaining}; an operator rotates it soon (README step 2)"
)
CREDENTIAL_OK = "reader credential expires in {remaining}"
CREDENTIAL_NEVER = "reader credential never expires; create an expiring one (README step 2)"
CREDENTIAL_UNKNOWN = (
    "reader credential expiry is unknown; run 'ostack info credential' as the agent user"
)
ROLE_UNREADABLE = "cannot tell the credential role; run 'ostack info credential' as the agent user"
ROLE_READER = "credential role: reader"
ROLE_ADMIN_NO_RULES = (
    "credential role: admin (read-only enforced by ostack-agent), without server-side "
    "access rules; an operator creates a reader credential (README step 2)"
)
ROLE_ADMIN_RULES = (
    "credential role: admin (read-only enforced by ostack-agent), with access rules whose "
    "server-side enforcement cannot be verified here; prefer a reader credential (README step 2)"
)
ROLE_MEMBER = (
    "credential role: member (may write through the API); an operator creates a reader "
    "credential (README step 2)"
)
ROLE_UNKNOWN = (
    "credential role: unknown (no reader, member or admin role in the token); "
    "an operator creates a reader credential (README step 2)"
)
PROFILE_OK = "deploy root, skills and runtime profile match this version"
PROFILE_NO_ROOT = "deploy root or its .claude/skills directory is missing; check deploy_root"
PROFILE_BAD = (
    "runtime profile is missing, a symlink, not a regular file or changed; "
    "redeploy runtime/claude-settings.json unchanged"
)
PROFILE_LOCAL_SETTINGS = (
    ".claude/settings.local.json is in the deploy root (or cannot be checked); remove it"
)
PROFILE_PROJECT_SETTINGS = (
    ".claude/settings.json in the deploy root is not an exact copy of the profile; remove it"
)
OVERCLOUDRC_OPENABLE = (
    "this user can open the overcloudrc of the stack user (admin credentials); "
    "fix the permissions of the stack home"
)
OVERCLOUDRC_OK = "this user cannot open the overcloudrc of the stack user"
OVERCLOUDRC_UNKNOWN = "cannot tell whether this user can open the overcloudrc of the stack user"
SUDO_PASSWORDLESS = (
    "this user has password-less sudo; remove its sudo rights (the agent user must not have any)"
)
SUDO_OK = "this user has no password-less sudo"
SUDO_UNKNOWN = "cannot tell whether this user has password-less sudo"
PROVIDER_OPENAI = "provider openai-compat: no CLI is used"
PROVIDER_CLI_OK = "provider CLI: installed (version {version})"
PROVIDER_CLI_MISSING = (
    "Claude CLI is not installed for this user; run runtime/setup-runtime-user.sh"
)
PROVIDER_CLI_BAD = (
    "installed Claude CLI is a dangling symlink, not a regular executable file "
    "or cannot be checked; reinstall it"
)
PROVIDER_CLI_BROKEN = "Claude CLI --version failed, timed out or printed no version; reinstall it"
PROVIDER_CLI_STORED_LOGIN = (
    "provider CLI: installed (version {version}); logged in with a token of"
    " 'ostack-agent login --manual'"
)
PROVIDER_CLI_STORED_UNUSABLE = (
    "the stored provider token is unusable; run 'ostack-agent logout' and 'ostack-agent login'"
)
PROVIDER_CLI_NO_LOGIN = (
    "Claude CLI {version} is not logged in; run 'ostack-agent login' as the agent user "
    "(it runs 'claude auth login')"
)
PROVIDER_CLI_LOGIN_ODD = (
    "Claude CLI {version}: its login file is a symlink, not a regular file "
    "or cannot be checked; log in again"
)
#: The answers of :attr:`DoctorIO.token_state` (anything else is unusable).
TOKEN_PRESENT = "present"  # noqa: S105  # nosec B105  # a state name, not a secret
TOKEN_ABSENT = "absent"  # noqa: S105  # nosec B105  # a state name, not a secret
TOKEN_UNUSABLE = "unusable"  # noqa: S105  # nosec B105  # a state name, not a secret
TOKEN_STATES = (TOKEN_PRESENT, TOKEN_ABSENT, TOKEN_UNUSABLE)
#: Failing node names shown in the ``nodes`` hint (config order).
MAX_NODE_NAMES = 5
NODES_NO_CONFIG = "nodes not checked: config.yaml is invalid"
NODES_OTHER_PLATFORM = "nodes not checked for this platform (only platform: rhosp)"
NODES_NONE = "no nodes in config.yaml; ostack logs and ostack node need them"
NODES_BAD_CONFIG = "nodes not checked: a node address or ssh_user in config.yaml is invalid"
NODES_OK = "all {count} node(s) answer the node wrapper (protocol 2)"
NODES_BAD = (
    "{bad} of {total} node(s) do not answer the node wrapper (protocol 2): {names}; "
    "rerun node-wrapper/install.yml or runtime/write-agent-ssh-trust.sh"
)
LOCALE_OK = "C.UTF-8 locale is available (needed by Ansible in the install scripts)"
LOCALE_MISSING = (
    "the C.UTF-8 locale is not available; the install scripts need it for Ansible: "
    "install glibc-minimal-langpack or glibc-langpack-en"
)
LOCALE_UNKNOWN = "cannot tell whether the C.UTF-8 locale is available"
EXTRAS_OK = "optional extras [tui] and [osc] are installed"
EXTRAS_MISSING = (
    "optional extra missing: {missing}; install with pip install 'ostack-agent[{names}]'"
)


@dataclass(frozen=True)
class CheckResult:
    """The outcome of one check: ``state`` is one of :data:`STATES`."""

    name: str
    state: str
    hint: str


@dataclass(frozen=True)
class DoctorIO:
    """The I/O used by the checks (replaced by fakes in the tests)."""

    # The defaults look the functions up at call time, so a function
    # replaced in its module (os, importlib.util, this module) is used.
    load_config: Callable[[], Config] = field(default=lambda: load_config())
    stat_fn: Callable[[str], os.stat_result] = field(default=lambda path: os.stat(path))
    lstat_fn: Callable[[str], os.stat_result] = field(default=lambda path: os.lstat(path))
    read_profile: Optional[Callable[[str], bytes]] = None  # None: the launcher's reader
    open_fn: Callable[[str, int], int] = field(default=lambda path, flags: os.open(path, flags))
    close_fn: Callable[[int], None] = field(default=lambda fd: os.close(fd))
    fstat_fn: Callable[[int], os.stat_result] = field(default=lambda fd: os.fstat(fd))
    read_fn: Callable[[int, int], bytes] = field(default=lambda fd, size: os.read(fd, size))
    geteuid: Callable[[], int] = field(default=lambda: os.geteuid())
    find_spec: Callable[[str], Any] = field(default=lambda name: importlib.util.find_spec(name))
    overcloudrc: Optional[str] = None  # None: OVERCLOUDRC_PATH at call time
    access_fn: Callable[[str, int], bool] = field(default=lambda path, mode: os.access(path, mode))
    passwd_home: Callable[[], str] = field(default=lambda: launcher.passwd_home(os.geteuid()))
    # (argv, env, timeout=None) -> (returncode, stdout); raises TimeoutError
    # or OSError. ``timeout`` None means RUN_TIMEOUT.
    run_fn: Callable[..., Tuple[int, bytes]] = field(
        default=lambda argv, env, timeout=None: run_process(argv, env, timeout)
    )
    # The ssh runner of the ``nodes`` check (the RHOSP adapter's runner).
    ssh_runner: Callable[[List[str]], rhosp.RunResult] = field(
        default=lambda argv: rhosp.run_ssh(argv)
    )
    # The venv ``bin`` holding the ``ostack`` read tool of ``cloud-auth``.
    venv_bin: Callable[[], str] = field(default=lambda: launcher.default_venv_bin())
    # One variable of this process's environment (only CONFIG_ENV_VAR is asked).
    getenv: Callable[[str], Optional[str]] = field(default=lambda name: os.environ.get(name))
    # The state of the ``ostack-agent login`` token: one of TOKEN_STATES.
    token_state: Callable[[], str] = field(default=lambda: stored_token_state())


def stored_token_state() -> str:
    """:data:`TOKEN_PRESENT`, :data:`TOKEN_ABSENT` or :data:`TOKEN_UNUSABLE`.

    The token of ``ostack-agent login``, read and validated by
    :func:`ostack_agent.provider_token.load_token` (passwd home, the same
    rules as ``ostack-agent status`` and chat/ask). The token is dropped
    here: only the state leaves this function.
    """
    try:
        present = provider_token.load_token() is not None
    except provider_token.TokenError:
        return TOKEN_UNUSABLE
    return TOKEN_PRESENT if present else TOKEN_ABSENT


def _token_state(io: DoctorIO) -> str:
    """``io.token_state()`` checked: anything but :data:`TOKEN_STATES` is unusable."""
    try:
        state = io.token_state()
    except Exception:  # fail closed, the exception text is never shown
        return TOKEN_UNUSABLE
    if isinstance(state, str) and state in TOKEN_STATES:
        return state
    return TOKEN_UNUSABLE


def run_process(
    argv: List[str], env: Dict[str, str], timeout: Optional[float] = None
) -> Tuple[int, bytes]:
    """Default runner: argv list, no shell, no stdin, stderr discarded.

    The child gets exactly ``env`` (never ``os.environ``), the working
    directory :data:`CHILD_CWD` and ``timeout`` seconds (None:
    :data:`RUN_TIMEOUT`). Only the
    first :data:`MAX_STDOUT_BYTES` of stdout are returned. A timeout is
    raised as :class:`TimeoutError`; ``FileNotFoundError`` and other
    ``OSError`` propagate (the checks map them to fixed hints).
    """
    # Imported here so subprocess is used nowhere else in this module.
    import subprocess  # nosec B404  # fixed argv lists of the doctor checks, no shell

    try:
        proc = subprocess.run(  # noqa: S603  # nosec B603  # fixed argv, shell=False
            list(argv),
            shell=False,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=RUN_TIMEOUT if timeout is None else timeout,
            check=False,
            env=dict(env),
            cwd=CHILD_CWD,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("doctor check timed out") from None
    return proc.returncode, (proc.stdout or b"")[:MAX_STDOUT_BYTES]


def _child_env(home: Optional[str] = None) -> Dict[str, str]:
    """The whole environment of a child process (nothing inherited)."""
    env = {"PATH": CHILD_PATH, "LANG": CHILD_LANG}
    if home is not None:
        env["HOME"] = home
    env.update(launcher.AUTOUPDATE_ENV_VARS)
    return env


@dataclass
class _State:
    """What one check passes to the next (the loaded config, the clouds state)."""

    config: Optional[Config] = None
    clouds: Optional[str] = None  # the state of the ``clouds`` check
    cloud_auth: Optional[str] = None  # the state of the ``cloud-auth`` check
    # The one ``ostack info credential --json`` child of credential-expiry
    # and credential-role (see _credential_child); None = not run yet.
    credential_child: Optional[Tuple[str, Optional[int], Optional[bytes]]] = None


def check_config(io: DoctorIO, state: _State) -> CheckResult:
    try:
        state.config = io.load_config()
    except ConfigError:
        return CheckResult("config", FAIL, CONFIG_BAD)
    return CheckResult("config", PASS, CONFIG_OK)


class _CloudsError(Exception):
    """A clouds.yaml problem with its fixed hint (never file content)."""

    def __init__(self, hint: str) -> None:
        super().__init__(hint)
        self.hint = hint


def _read_clouds(io: DoctorIO, path: str) -> bytes:
    """The checked bytes of clouds.yaml (at most :data:`CLOUDS_MAX_BYTES`).

    Opened with :data:`CLOUDS_FLAGS`, checked with ``fstat`` on the same
    descriptor, read with a bound of one byte over the limit; the
    descriptor is always closed. Every problem is a :class:`_CloudsError`.
    """
    try:
        fd = io.open_fn(path, CLOUDS_FLAGS)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            raise _CloudsError(CLOUDS_MISSING) from None
        if exc.errno == errno.ELOOP:
            raise _CloudsError(CLOUDS_SYMLINK) from None
        raise _CloudsError(CLOUDS_UNKNOWN) from None
    try:
        try:
            info = io.fstat_fn(fd)
        except OSError:
            raise _CloudsError(CLOUDS_UNKNOWN) from None
        if not stat.S_ISREG(info.st_mode):
            raise _CloudsError(CLOUDS_NOT_REGULAR)
        if info.st_uid != io.geteuid():
            raise _CloudsError(CLOUDS_NOT_OWNED)
        if info.st_mode & 0o077:
            raise _CloudsError(CLOUDS_MODE)
        if info.st_size > CLOUDS_MAX_BYTES:
            raise _CloudsError(CLOUDS_TOO_LARGE)
        chunks: List[bytes] = []
        total = 0
        while total <= CLOUDS_MAX_BYTES:
            want = min(CLOUDS_READ_CHUNK, CLOUDS_MAX_BYTES + 1 - total)
            try:
                chunk = io.read_fn(fd, want)
            except OSError:
                raise _CloudsError(CLOUDS_UNKNOWN) from None
            if not chunk:
                break
            chunks.append(chunk[:want])
            total += len(chunks[-1])
        if total > CLOUDS_MAX_BYTES:
            raise _CloudsError(CLOUDS_TOO_LARGE)
        return b"".join(chunks)
    finally:
        io.close_fn(fd)


def _cloud_entry(data: bytes, cloud: str) -> Dict[Any, Any]:
    """The mapping ``clouds.<cloud>`` of the parsed file (fixed hints only)."""
    try:
        doc = yaml.safe_load(data)
    except (yaml.YAMLError, ValueError, RecursionError):
        raise _CloudsError(CLOUDS_BAD_YAML) from None
    if not isinstance(doc, dict) or not isinstance(doc.get("clouds"), dict):
        raise _CloudsError(CLOUDS_BAD_YAML)
    entry = doc["clouds"].get(cloud)
    if not isinstance(entry, dict):
        raise _CloudsError(CLOUDS_NO_ENTRY.format(cloud=cloud))
    return entry


def check_clouds(io: DoctorIO, state: _State) -> CheckResult:
    result = _clouds_result(io, state)
    state.clouds = result.state  # read by check_cloud_auth
    return result


def _clouds_result(io: DoctorIO, state: _State) -> CheckResult:
    name = "clouds"
    config = state.config
    if config is None:
        return CheckResult(name, FAIL, CLOUDS_NO_CONFIG)  # nothing is opened
    cloud = config.cloud  # validated by the config loader (a plain name)
    if not cloud:
        return CheckResult(name, FAIL, CLOUDS_NO_CLOUD)
    home = io.passwd_home()
    if not isinstance(home, str) or not os.path.isabs(home):
        return CheckResult(name, FAIL, CLOUDS_NO_HOME)
    path = os.path.join(os.path.normpath(home), CLOUDS_REL)
    try:
        entry = _cloud_entry(_read_clouds(io, path), cloud)
    except _CloudsError as exc:
        return CheckResult(name, FAIL, exc.hint)
    # Only the type of the entry is looked at; no value is ever shown.
    if entry.get("auth_type") != CLOUDS_AUTH_TYPE:
        return CheckResult(name, WARN, CLOUDS_NOT_APPCRED.format(cloud=cloud))
    return CheckResult(name, PASS, CLOUDS_OK.format(cloud=cloud))


def _cloud_auth_env(home: str, config_path: Optional[str]) -> Dict[str, str]:
    """The whole environment of the ``cloud-auth`` child (nothing inherited).

    ``HOME`` makes the child use the agent's ``config.yaml`` and
    ``clouds.yaml``; ``OSTACK_CONFIG`` is kept only when it is an absolute
    path, so the child loads the config the ``config`` check loaded.
    """
    env = {"PATH": CHILD_PATH, "LANG": CHILD_LANG, "HOME": home}
    if isinstance(config_path, str) and os.path.isabs(config_path):
        env[CONFIG_ENV_VAR] = config_path
    return env


def _ostack_tool(io: DoctorIO) -> Optional[str]:
    """The path of the ``ostack`` read tool when it is an executable file, else None."""
    venv_bin = io.venv_bin()
    if not isinstance(venv_bin, str) or not os.path.isabs(venv_bin):
        return None
    path = os.path.join(os.path.normpath(venv_bin), OSTACK_TOOL)
    try:
        mode = io.stat_fn(path).st_mode
    except OSError:
        return None
    if not stat.S_ISREG(mode) or not io.access_fn(path, os.X_OK):
        return None
    return path


def check_cloud_auth(io: DoctorIO, state: _State) -> CheckResult:
    result = _cloud_auth_result(io, state)
    state.cloud_auth = result.state  # read by check_credential_expiry
    return result


def _cloud_auth_result(io: DoctorIO, state: _State) -> CheckResult:
    name = "cloud-auth"
    config = state.config
    if config is None or not config.cloud or state.clouds not in (PASS, WARN):
        return CheckResult(name, WARN, CLOUD_AUTH_SKIPPED)  # no process
    cloud = config.cloud  # validated by the config loader (a plain name)
    home = io.passwd_home()
    if not isinstance(home, str) or not os.path.isabs(home):
        return CheckResult(name, WARN, CLOUD_AUTH_SKIPPED)
    tool = _ostack_tool(io)
    if tool is None:
        return CheckResult(name, FAIL, CLOUD_AUTH_NO_TOOL)
    argv = [tool, *CLOUD_AUTH_ARGS]
    env = _cloud_auth_env(os.path.normpath(home), io.getenv(CONFIG_ENV_VAR))
    try:
        code, _out = io.run_fn(argv, env, timeout=CLOUD_AUTH_TIMEOUT)
    except TimeoutError:
        return CheckResult(
            name, FAIL, CLOUD_AUTH_TIMED_OUT.format(cloud=cloud, seconds=CLOUD_AUTH_TIMEOUT)
        )
    except OSError:
        return CheckResult(name, FAIL, CLOUD_AUTH_NOT_STARTED)
    # Only the exit code: the output of the read tool is never shown nor parsed.
    if code == 0:
        return CheckResult(name, PASS, CLOUD_AUTH_OK.format(cloud=cloud))
    return CheckResult(name, FAIL, CLOUD_AUTH_FAILED.format(cloud=cloud))


#: The two ``expires_at`` values of ``ostack info credential --json`` that
#: come with ``expires_in_seconds: null``.
_NO_SECONDS = ("never", "unknown")


def _json_object(out: bytes) -> Optional[Dict[str, Any]]:
    """One JSON object of UTF-8 ``out``, else None."""
    try:
        data = json.loads(out.decode("utf-8"))
    except (ValueError, RecursionError):  # UnicodeDecodeError, JSONDecodeError
        return None
    return data if isinstance(data, dict) else None


def _parse_expiry(out: bytes) -> Optional[Any]:
    """``expires_in_seconds`` (an ``int``), ``"never"``, ``"unknown"`` or None (invalid).

    Only ``expires_in_seconds`` and ``expires_at`` are read; any other shape
    (not UTF-8, not one JSON object, a ``bool``/float/string, ``null`` with
    another ``expires_at``) is invalid.
    """
    data = _json_object(out)
    if data is None:
        return None
    seconds = data.get("expires_in_seconds")
    if seconds is None:
        if "expires_in_seconds" not in data:
            return None
        marker = data.get("expires_at")
        return marker if marker in _NO_SECONDS else None
    if isinstance(seconds, bool) or not isinstance(seconds, int):
        return None
    return seconds


def _format_remaining(seconds: int) -> str:
    """Short remaining time of a positive count: ``3d 4h``, ``5h 10m``, ``42m``, ``30s``."""
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


#: Outcomes of the one ``ostack info credential --json`` child.
_CHILD_SKIPPED = "skipped"
_CHILD_TIMED_OUT = "timed-out"
_CHILD_NOT_STARTED = "not-started"
_CHILD_DONE = "done"

#: The values of ``role`` in ``ostack info credential --json``.
_ROLE_CLASSES = ("admin", "member", "reader", "unknown")


def _credential_command(io: DoctorIO) -> Optional[Tuple[List[str], Dict[str, str]]]:
    """``(argv, env)`` of the credential child, or None (no usable home or tool).

    The one place that builds it: the doctor checks and the chat banner's
    :func:`probe_credential_role` run exactly the same child.
    """
    home = io.passwd_home()
    if not isinstance(home, str) or not os.path.isabs(home):
        return None
    tool = _ostack_tool(io)
    if tool is None:
        return None
    argv = [tool, *CREDENTIAL_EXPIRY_ARGS]
    env = _cloud_auth_env(os.path.normpath(home), io.getenv(CONFIG_ENV_VAR))
    return argv, env


def _run_credential_child(
    io: DoctorIO, state: _State
) -> Tuple[str, Optional[int], Optional[bytes]]:
    if state.cloud_auth != PASS:
        return _CHILD_SKIPPED, None, None  # no process
    command = _credential_command(io)
    if command is None:
        return _CHILD_SKIPPED, None, None
    argv, env = command
    try:
        code, out = io.run_fn(argv, env, timeout=CLOUD_AUTH_TIMEOUT)
    except TimeoutError:
        return _CHILD_TIMED_OUT, None, None
    except OSError:
        return _CHILD_NOT_STARTED, None, None
    return _CHILD_DONE, code, out if isinstance(out, bytes) else None


def _credential_child(io: DoctorIO, state: _State) -> Tuple[str, Optional[int], Optional[bytes]]:
    """``(outcome, exit code, stdout)`` of the one credential child, run at most once.

    ``credential-expiry`` and ``credential-role`` share the result kept in
    ``state``: the second caller never starts a process.
    """
    if state.credential_child is None:
        state.credential_child = _run_credential_child(io, state)
    return state.credential_child


def check_credential_expiry(io: DoctorIO, state: _State) -> CheckResult:
    name = "credential-expiry"
    outcome, code, out = _credential_child(io, state)
    if outcome == _CHILD_SKIPPED:
        return CheckResult(name, WARN, CREDENTIAL_SKIPPED)
    if outcome == _CHILD_TIMED_OUT:
        return CheckResult(name, WARN, CREDENTIAL_TIMED_OUT.format(seconds=CLOUD_AUTH_TIMEOUT))
    if outcome == _CHILD_NOT_STARTED:
        return CheckResult(name, WARN, CLOUD_AUTH_NOT_STARTED)
    if code != 0 or out is None:
        return CheckResult(name, WARN, CREDENTIAL_UNREADABLE)
    expiry = _parse_expiry(out)
    if expiry is None:
        return CheckResult(name, WARN, CREDENTIAL_UNREADABLE)
    if expiry == "never":
        return CheckResult(name, WARN, CREDENTIAL_NEVER)
    if expiry == "unknown":
        return CheckResult(name, WARN, CREDENTIAL_UNKNOWN)
    if expiry <= 0:
        return CheckResult(name, FAIL, CREDENTIAL_EXPIRED)
    remaining = _format_remaining(expiry)
    if expiry < CREDENTIAL_WARN_SECONDS:
        return CheckResult(name, WARN, CREDENTIAL_SOON.format(remaining=remaining))
    return CheckResult(name, PASS, CREDENTIAL_OK.format(remaining=remaining))


def _parse_role(out: bytes) -> Optional[Tuple[str, Optional[int]]]:
    """``(role, access_rules)`` of ``ostack info credential --json``, else None.

    Only ``role`` (exactly one of :data:`_ROLE_CLASSES`) and ``access_rules``
    (present; an ``int`` that is not a ``bool`` and ``>= 0``, or ``null``)
    are read; any other shape is invalid.
    """
    data = _json_object(out)
    if data is None or "access_rules" not in data:
        return None
    role = data.get("role")
    if not isinstance(role, str) or role not in _ROLE_CLASSES:
        return None
    rules = data["access_rules"]
    if rules is None:
        return role, None
    if isinstance(rules, bool) or not isinstance(rules, int) or rules < 0:
        return None
    return role, rules


def check_credential_role(io: DoctorIO, state: _State) -> CheckResult:
    name = "credential-role"
    outcome, code, out = _credential_child(io, state)
    if outcome == _CHILD_SKIPPED:
        return CheckResult(name, WARN, CREDENTIAL_SKIPPED)
    if outcome != _CHILD_DONE or code != 0 or out is None:
        return CheckResult(name, WARN, ROLE_UNREADABLE)
    parsed = _parse_role(out)
    if parsed is None:
        return CheckResult(name, WARN, ROLE_UNREADABLE)
    role, rules = parsed
    if role == "reader":
        return CheckResult(name, PASS, ROLE_READER)
    if role == "admin":
        # Always a WARN: access rules are enforced (or not) by each service's
        # keystonemiddleware, which this client cannot verify.
        hint = ROLE_ADMIN_RULES if rules else ROLE_ADMIN_NO_RULES
        return CheckResult(name, WARN, hint)
    if role == "member":
        return CheckResult(name, WARN, ROLE_MEMBER)
    return CheckResult(name, WARN, ROLE_UNKNOWN)


def probe_credential_role(
    io: Optional[DoctorIO] = None, timeout: float = BANNER_CREDENTIAL_TIMEOUT
) -> Optional[str]:
    """The role class of the agent's credential for the chat banner, else None.

    Runs only the child of ``credential-expiry``: ``<venv bin>/ostack info
    credential --json`` (:data:`CREDENTIAL_EXPIRY_ARGS`) with the same
    environment (:func:`_cloud_auth_env`, nothing inherited) and ``timeout``
    seconds (:data:`BANNER_CREDENTIAL_TIMEOUT`); no ``cloud-auth`` gate, so
    one process at most. The result is exactly ``admin``, ``member``,
    ``reader`` or ``unknown`` (strict :func:`_parse_role`), or None when the
    passwd home or the tool is not usable (no process), the child times
    out, cannot start, exits non-zero or prints anything else. Nothing of the
    output is returned or shown. Never raises, except ``KeyboardInterrupt``
    (and other ``BaseException`` that are not an ``Exception``).
    """
    try:
        if io is None:
            io = DoctorIO()
        command = _credential_command(io)
        if command is None:
            return None
        argv, env = command
        code, out = io.run_fn(argv, env, timeout=timeout)
        if isinstance(code, bool) or code != 0 or not isinstance(out, bytes):
            return None
        parsed = _parse_role(out)
    except Exception:  # timeout, start error, anything else: no role
        return None
    if parsed is None:
        return None
    return parsed[0]


def _profile_kwargs(io: DoctorIO) -> dict:
    kwargs: dict = {"lstat_fn": io.lstat_fn}
    if io.read_profile is not None:
        kwargs["read_profile"] = io.read_profile
    return kwargs


def check_profile(io: DoctorIO, state: _State) -> CheckResult:
    deploy_root = state.config.deploy_root if state.config is not None else None
    try:
        root, _skills = launcher.resolve_deploy_root(deploy_root, io.stat_fn)
    except launcher.LaunchError:
        return CheckResult("profile", FAIL, PROFILE_NO_ROOT)
    kwargs = _profile_kwargs(io)
    try:
        launcher.check_runtime_profile(root, **kwargs)
    except launcher.LaunchError:
        return CheckResult("profile", FAIL, PROFILE_BAD)
    try:
        launcher.check_local_settings(root, lstat_fn=io.lstat_fn)
    except launcher.LaunchError:
        return CheckResult("profile", FAIL, PROFILE_LOCAL_SETTINGS)
    try:
        launcher.check_project_settings(root, **kwargs)
    except launcher.LaunchError:
        return CheckResult("profile", FAIL, PROFILE_PROJECT_SETTINGS)
    return CheckResult("profile", PASS, PROFILE_OK)


def check_nodes(io: DoctorIO, state: _State) -> CheckResult:
    name = "nodes"
    config = state.config
    if config is None:
        return CheckResult(name, FAIL, NODES_NO_CONFIG)
    if config.platform != "rhosp":
        return CheckResult(name, WARN, NODES_OTHER_PLATFORM)
    if not config.nodes:
        return CheckResult(name, WARN, NODES_NONE)
    adapter = rhosp.RhospAdapter(config, runner=io.ssh_runner)
    try:
        answers = adapter.wrapper_versions()
    except (rhosp.PlatformError, ValueError):
        return CheckResult(name, FAIL, NODES_BAD_CONFIG)
    # Only node names from the validated config: never the address, the
    # ssh error or the wrapper output.
    bad = [answer.node for answer in answers if answer.status != rhosp.VERSION_OK]
    if not bad:
        return CheckResult(name, PASS, NODES_OK.format(count=len(answers)))
    names = ", ".join(bad[:MAX_NODE_NAMES]) + (", ..." if len(bad) > MAX_NODE_NAMES else "")
    return CheckResult(name, FAIL, NODES_BAD.format(bad=len(bad), total=len(answers), names=names))


def check_overcloudrc(io: DoctorIO, state: _State) -> CheckResult:
    name = "isolation-overcloudrc"
    path = io.overcloudrc if io.overcloudrc is not None else OVERCLOUDRC_PATH
    try:
        fd = io.open_fn(path, OVERCLOUDRC_FLAGS)
    except OSError as exc:
        if exc.errno in NOT_OPENABLE_ERRNOS:
            return CheckResult(name, PASS, OVERCLOUDRC_OK)
        return CheckResult(name, FAIL, OVERCLOUDRC_UNKNOWN)
    io.close_fn(fd)  # never read: opening it is already the finding
    return CheckResult(name, FAIL, OVERCLOUDRC_OPENABLE)


def check_sudo(io: DoctorIO, state: _State) -> CheckResult:
    name = "isolation-sudo"
    try:
        code, _out = io.run_fn(list(SUDO_ARGV), _child_env())
    except FileNotFoundError:
        return CheckResult(name, PASS, SUDO_OK)  # no sudo at all
    except (TimeoutError, OSError):
        return CheckResult(name, FAIL, SUDO_UNKNOWN)
    # The output of sudo is never shown.
    if code == 0:
        return CheckResult(name, FAIL, SUDO_PASSWORDLESS)
    return CheckResult(name, PASS, SUDO_OK)


def _version(code: int, out: bytes) -> Optional[str]:
    """The validated version of ``claude --version`` output, else None."""
    if code != 0:
        return None
    first = out[:MAX_STDOUT_BYTES].split(b"\n", 1)[0]
    try:
        text = first.decode("ascii")
    except UnicodeDecodeError:
        return None
    match = VERSION_RE.match(text)
    return match.group(1) if match else None


def check_provider_cli(io: DoctorIO, state: _State) -> CheckResult:
    name = "provider-cli"
    agent = state.config.agent if state.config is not None else None
    if agent is not None and agent.provider == "openai-compat":
        return CheckResult(name, PASS, PROVIDER_OPENAI)
    home = io.passwd_home()
    try:
        path = launcher.installed_claude(home, io.lstat_fn, io.stat_fn, io.access_fn)
    except launcher.LaunchError:
        return CheckResult(name, FAIL, PROVIDER_CLI_BAD)
    if path is None:
        return CheckResult(name, FAIL, PROVIDER_CLI_MISSING)
    # installed_claude returned a path, so home is absolute.
    home = os.path.normpath(home)
    try:
        code, out = io.run_fn([path, "--version"], _child_env(home))
    except (TimeoutError, OSError):
        return CheckResult(name, FAIL, PROVIDER_CLI_BROKEN)
    version = _version(code, out)
    if version is None:
        return CheckResult(name, FAIL, PROVIDER_CLI_BROKEN)
    # The token of ``ostack-agent login`` comes first: chat/ask use it when
    # stored and fail closed when it is unusable.
    token = _token_state(io)
    if token == TOKEN_UNUSABLE:
        return CheckResult(name, FAIL, PROVIDER_CLI_STORED_UNUSABLE)
    if token == TOKEN_PRESENT:
        return CheckResult(name, PASS, PROVIDER_CLI_STORED_LOGIN.format(version=version))
    credentials = os.path.join(home, CLAUDE_CREDENTIALS_REL)
    try:
        mode = io.lstat_fn(credentials).st_mode  # never opened, never read
    except FileNotFoundError:
        return CheckResult(name, WARN, PROVIDER_CLI_NO_LOGIN.format(version=version))
    except OSError:
        return CheckResult(name, WARN, PROVIDER_CLI_LOGIN_ODD.format(version=version))
    if not stat.S_ISREG(mode):
        return CheckResult(name, WARN, PROVIDER_CLI_LOGIN_ODD.format(version=version))
    return CheckResult(name, PASS, PROVIDER_CLI_OK.format(version=version))


def _found(io: DoctorIO, module: str) -> bool:
    try:
        return io.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def check_extras(io: DoctorIO, state: _State) -> CheckResult:
    missing = [(extra, purpose) for module, extra, purpose in EXTRAS if not _found(io, module)]
    if not missing:
        return CheckResult("extras", PASS, EXTRAS_OK)
    hint = EXTRAS_MISSING.format(
        missing=", ".join(f"[{extra}] ({purpose})" for extra, purpose in missing),
        names=",".join(extra for extra, _purpose in missing),
    )
    return CheckResult("extras", WARN, hint)


def check_locale(io: DoctorIO, state: _State) -> CheckResult:
    """``locale charmap`` in a child with ``LC_ALL=C.UTF-8`` prints ``UTF-8``.

    Uses neither ``state`` nor the config; never calls ``locale.setlocale``.
    """
    name = "locale"
    env = _child_env()
    env["LC_ALL"] = CHECK_LOCALE
    try:
        code, out = io.run_fn(list(LOCALE_ARGV), env)
    except (TimeoutError, OSError):  # FileNotFoundError included
        return CheckResult(name, WARN, LOCALE_UNKNOWN)
    # The output is only compared, never shown.
    if out.endswith(b"\n"):
        out = out[:-1]
    if code == 0 and out == LOCALE_CHARMAP:
        return CheckResult(name, PASS, LOCALE_OK)
    return CheckResult(name, WARN, LOCALE_MISSING)


#: ``(name, check)`` in the fixed order of the output.
CHECKS: Tuple[Tuple[str, Callable[[DoctorIO, _State], CheckResult]], ...] = (
    ("config", check_config),
    ("clouds", check_clouds),
    ("cloud-auth", check_cloud_auth),
    ("credential-expiry", check_credential_expiry),
    ("credential-role", check_credential_role),
    ("profile", check_profile),
    ("nodes", check_nodes),
    ("provider-cli", check_provider_cli),
    ("isolation-overcloudrc", check_overcloudrc),
    ("isolation-sudo", check_sudo),
    ("extras", check_extras),
    ("locale", check_locale),
)


def run_checks(io: Optional[DoctorIO] = None) -> List[CheckResult]:
    """Run every check of :data:`CHECKS` in order; never raises from a check."""
    if io is None:
        io = DoctorIO()
    state = _State()
    results: List[CheckResult] = []
    for name, check in CHECKS:
        try:
            results.append(check(io, state))
        except Exception:  # any failure is a FAIL line, never a traceback
            results.append(CheckResult(name, FAIL, UNEXPECTED_HINT))
    return results


def cleaned(results: Sequence[CheckResult], clean: Callable[[str], str]) -> List[CheckResult]:
    """``results`` with name and hint passed through ``clean`` (redaction), ASCII only.

    The state is kept only when it is one of :data:`STATES` (else ``FAIL``).
    """
    out = []
    for result in results:
        name, hint = clean(result.name), clean(result.hint)
        out.append(
            CheckResult(
                name if name.isascii() else "?",
                result.state if result.state in STATES else FAIL,
                hint if hint.isascii() else "?",
            )
        )
    return out


def summary(results: Sequence[CheckResult]) -> dict:
    """``{"pass": n, "warn": n, "fail": n}``."""
    return {state.lower(): sum(1 for r in results if r.state == state) for state in STATES}


def render_text(results: Sequence[CheckResult]) -> List[str]:
    """One ``STATE  name  hint`` line per check, then the summary line."""
    lines = [f"{r.state}  {r.name}  {r.hint}" for r in results]
    counts = summary(results)
    lines.append(f"doctor: {counts['pass']} pass, {counts['warn']} warn, {counts['fail']} fail")
    return lines


def render_json(results: Sequence[CheckResult]) -> str:
    """``{"checks": [{"name", "state", "hint"}], "summary": {...}}`` (ASCII JSON)."""
    data = {
        "checks": [{"name": r.name, "state": r.state, "hint": r.hint} for r in results],
        "summary": summary(results),
    }
    return json.dumps(data, ensure_ascii=True)


def exit_code(results: Sequence[CheckResult]) -> int:
    """1 when any check is ``FAIL``, else 0."""
    return 1 if any(r.state == FAIL for r in results) else 0
