"""Operator launcher: preflight checks and fixed argv/env for ``claude``.

``ostack chat`` / ``ostack ask`` (wired in ``cli.py``) start the Claude Code
CLI with the read-only runtime profile ``runtime/claude-settings.json``.
This module only *prepares* that launch; it never runs anything itself.

Security properties:

- argv is built from a fixed list: the absolute ``claude`` path, ``-p`` for
  ``ask``, one ``--settings <profile>``, one ``--append-system-prompt`` with
  the constant :data:`ostack_agent.persona.CLAUDE_CODE_PROMPT` and
  optionally ``--output-format json``. There is no passthrough of free arguments and no environment
  variable is read to add arguments. The ``ask`` question is never an argv
  element (it is sent on stdin by the caller), so a question such as
  ``--dangerously-skip-permissions`` can never become an option.
- the profile must be a regular file (not a symlink) whose sha256 equals
  :data:`PROFILE_SHA256`, the hash of the repository version;
- a ``.claude/settings.local.json`` in the deploy root (which could widen
  the permissions) refuses the launch; so does a ``.claude/settings.json``
  there unless it is a regular file (not a symlink) byte-identical to the
  profile (the documented "copy the profile" alternative);
- a user-level ``~/.claude/settings.json`` only produces a warning (it is
  merged by Claude Code and could allow again what the profile does not),
  and only when it could widen the permissions (:func:`user_settings_risky`)
  or cannot be checked; it is read without following a symlink, capped at
  :data:`MAX_USER_SETTINGS_BYTES`, and its content is never printed;
- OpenStack secrets in the environment (:data:`SECRET_ENV_VARS`) are never
  passed to ``claude``; ``ostack`` reads the credential from clouds.yaml;
- ``claude`` is the installed CLI at :data:`CLAUDE_INSTALL_REL` below the
  passwd home when that path exists (it must then resolve to a regular,
  executable file, else the launch is refused), else the one found on
  ``PATH``; auto-update is disabled (:data:`AUTOUPDATE_ENV_VARS`);
- every launched session carries :data:`SESSION_ENV_MARKER` in its
  environment, and :func:`nested_session_problem` refuses to start an agent
  session when that marker (or ``CLAUDECODE``, set by Claude Code in its
  tool shell) is present, so an agent session cannot start a nested one;
- never as root (euid 0) and not as the TripleO ``stack`` user, which holds
  admin credentials; ``allow_user`` lifts the ``stack`` refusal for one
  exact user name (lab tests only) and never allows root.

:func:`agent_preflight` is the lighter check of the in-process agent path
(``ostack-agent ask`` with the ``openai-compat`` provider): the same user,
deploy root and skills directory checks, without ``claude`` or the profile.

Only the standard library is used, and the read tools (``api/``,
``platform/``, ``normalize``, ...) never import this module. All I/O is
injectable so the checks can be tested without a real ``claude``.
"""

import hashlib
import json
import os
import pwd
import shutil
import stat
import sys
from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional, Tuple

from ostack_agent.persona import CLAUDE_CODE_PROMPT

PROFILE_REL = "runtime/claude-settings.json"
SKILLS_REL = ".claude/skills"
LOCAL_SETTINGS_REL = ".claude/settings.local.json"
PROJECT_SETTINGS_REL = ".claude/settings.json"
USER_SETTINGS_REL = ".claude/settings.json"  # relative to the user's home
# sha256 of runtime/claude-settings.json in this repository version.
# tests/test_launcher.py asserts it matches; update both together.
PROFILE_SHA256 = "783990e05c0c187770e1616124fed14f568f64cf6b3497a59ba8010f1f0f035e"
DEFAULT_DEPLOY_ROOT = "~/ostack-agent"
CLAUDE_BIN = "claude"
# The Claude CLI installed for the user, relative to the passwd home of the
# effective user (never $HOME): runtime/setup-runtime-user.sh and the
# official installer put it here. preflight prefers it over PATH.
CLAUDE_INSTALL_REL = ".local/bin/claude"
# Set in the environment of every launched claude (launch_env), overriding
# any inherited value: the Claude CLI never updates itself in a session.
AUTOUPDATE_ENV_VARS = (("DISABLE_AUTOUPDATER", "1"),)
# Users that may never start the agent. root is refused by euid as well.
REFUSED_USERS = ("root", "stack")
# The profile is a small JSON file; refuse to hash anything much larger.
MAX_PROFILE_BYTES = 1024 * 1024
# ~/.claude/settings.json larger than this only produces the warning.
MAX_USER_SETTINGS_BYTES = 64 * 1024
# Allowlist of inert top-level user settings keys; any other key (hooks,
# apiKeyHelper, env, statusLine, plugins, MCP servers, unknown keys, ...)
# produces the warning.
HARMLESS_USER_SETTINGS_KEYS = ("$schema", "theme", "permissions")


def _is_update_channel(value: object) -> bool:
    return isinstance(value, str) and value in ("stable", "latest")


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


# Inert top-level keys the Claude CLI itself writes, accepted only with a
# value that passes their validator (``autoUpdatesChannel`` has no effect on
# a session: ``DISABLE_AUTOUPDATER=1`` is always set by :func:`launch_env`).
INERT_USER_SETTINGS_VALUES: Tuple[Tuple[str, Callable[[object], bool]], ...] = (
    ("autoUpdatesChannel", _is_update_channel),
    ("spinnerTipsEnabled", _is_bool),
)
# permissions.* subkeys that can only narrow the permissions (values not
# inspected); any subkey not here or in the checks below produces the warning.
HARMLESS_PERMISSION_KEYS = ("deny", "ask")
# permissions.* subkeys accepted only as an empty list.
EMPTY_PERMISSION_LISTS = ("allow", "additionalDirectories")
# permissions.* subkeys accepted only with this exact value.
FIXED_PERMISSION_VALUES = (("defaultMode", "default"), ("disableBypassPermissionsMode", "disable"))
# OpenStack secret variables removed from the environment of ``claude``.
# Only their names are ever reported, never their values.
SECRET_ENV_VARS = (
    "OS_PASSWORD",
    "OS_TOKEN",
    "OS_AUTH_TOKEN",
    "OS_APPLICATION_CREDENTIAL_SECRET",
    "OS_CLIENT_SECRET",
)
# Set to "1" in the environment of every launched agent session (launch_env).
SESSION_ENV_MARKER = "OSTACK_AGENT_SESSION"
# Any of these in the environment (any value, even empty) means "inside an
# agent session": ours, or a Claude Code tool shell (CLAUDECODE).
NESTED_ENV_VARS = (SESSION_ENV_MARKER, "CLAUDECODE")
NESTED_SESSION_MESSAGE = "refusing to start an agent session inside an agent session"


class LaunchError(Exception):
    """A preflight check failed; the message is safe to show (no file content)."""


@dataclass(frozen=True)
class Preflight:
    """Result of a successful :func:`preflight`."""

    claude: str  # absolute path of the claude binary
    profile: str  # absolute path of the runtime profile
    deploy_root: str  # absolute deploy root (cwd for claude)
    # Non-fatal findings (allow_user used, user settings present); the
    # caller prints each on stderr before starting claude.
    warnings: Tuple[str, ...] = ()


@dataclass(frozen=True)
class AgentPreflight:
    """Result of a successful :func:`agent_preflight`."""

    deploy_root: str  # absolute deploy root
    skills_dir: str  # absolute <deploy_root>/.claude/skills
    warnings: Tuple[str, ...] = ()


def default_venv_bin() -> str:
    """Directory of the running interpreter (the venv ``bin`` holding ``ostack``).

    No ``realpath``: in a venv ``sys.executable`` is a symlink into the
    venv ``bin`` and resolving it would skip the venv.
    """
    return os.path.dirname(sys.executable)


def secret_env_names(environ: Mapping[str, str]) -> List[str]:
    """Names (never values) of the :data:`SECRET_ENV_VARS` set in ``environ``."""
    return [name for name in SECRET_ENV_VARS if name in environ]


def child_env_copy(env: object) -> Dict[str, str]:
    """Copy of ``env`` for a child process, checked to map ``str`` to ``str``.

    Shared by every runner that starts ``claude`` (the claude-code process
    runner and the ``claude setup-token`` pty runner): the copy is made once and only the copy is
    checked and used, so a Mapping that answers differently on a later access
    cannot slip a value past the check. ``TypeError`` with a fixed message
    (never a key or value) when ``env`` is not such a mapping. The caller
    refuses the copy when :func:`secret_env_names` of it is not empty.
    """
    if not isinstance(env, Mapping):
        raise TypeError("env must be a mapping")
    clean = dict(env)
    if not all(type(k) is str and type(v) is str for k, v in clean.items()):
        raise TypeError("env must map str to str")
    return clean


def nested_session_problem(environ: Mapping[str, str]) -> Optional[str]:
    """Fixed refusal message when ``environ`` is inside an agent session, else None.

    Only the presence of a :data:`NESTED_ENV_VARS` name counts; the value is
    never read into the message.
    """
    if any(name in environ for name in NESTED_ENV_VARS):
        return NESTED_SESSION_MESSAGE
    return None


def launch_env(environ: Mapping[str, str], venv_bin: Optional[str] = None) -> Dict[str, str]:
    """Copy of ``environ`` for ``claude``.

    ``venv_bin`` is prepended to ``PATH``, every :data:`SECRET_ENV_VARS`
    entry is removed, every :data:`AUTOUPDATE_ENV_VARS` entry is set
    (overriding an inherited value) and :data:`SESSION_ENV_MARKER` is set
    to ``"1"``. ``environ`` itself is not changed.
    """
    if venv_bin is None:
        venv_bin = default_venv_bin()
    env = {k: v for k, v in environ.items() if k not in SECRET_ENV_VARS}
    old_path = env.get("PATH", "")
    env["PATH"] = venv_bin + os.pathsep + old_path if old_path else venv_bin
    for name, value in AUTOUPDATE_ENV_VARS:
        env[name] = value
    env[SESSION_ENV_MARKER] = "1"
    return env


def chat_argv(pre: Preflight) -> List[str]:
    """argv of the interactive session (fixed persona appended)."""
    return [pre.claude, "--settings", pre.profile, "--append-system-prompt", CLAUDE_CODE_PROMPT]


def ask_argv(pre: Preflight, json_out: bool = False) -> List[str]:
    """argv of a one-shot question; the question itself goes on stdin."""
    argv = [
        pre.claude,
        "-p",
        "--settings",
        pre.profile,
        "--append-system-prompt",
        CLAUDE_CODE_PROMPT,
    ]
    if json_out:
        argv += ["--output-format", "json"]
    return argv


def _username(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        raise LaunchError(f"cannot resolve the user name of uid {uid}") from None


def _read_profile(path: str) -> bytes:
    """Read a settings file without following a symlink, capped in size."""
    return _read_capped(path, MAX_PROFILE_BYTES)


def _read_user_settings(path: str) -> bytes:
    """Read ``~/.claude/settings.json`` without following a symlink (64 KiB cap)."""
    return _read_capped(path, MAX_USER_SETTINGS_BYTES)


def _read_capped(path: str, limit: int) -> bytes:
    # O_NONBLOCK: a FIFO swapped in after lstat must not block the open;
    # fstat below then rejects it. No effect on regular files.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchError(f"not a regular file: {path}")
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise LaunchError(f"file is too large: {path}")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _check_user(euid: int, name: str, allow_user: Optional[str]) -> Optional[str]:
    """Refuse root and ``stack``; return a warning if ``allow_user`` matched."""
    if allow_user is not None:
        if not isinstance(allow_user, str) or not allow_user:
            raise LaunchError("allow_user must be a non-empty user name")
        if allow_user == "root":
            raise LaunchError("allow_user cannot allow root")
    if euid == 0 or name == "root":
        raise LaunchError("refusing to run as root; use the dedicated ostack-agent user")
    if allow_user is not None and name == allow_user:
        return (
            f"WARNING: running as user {name!r} allowed by allow_user (lab tests only); "
            "use the dedicated ostack-agent user in production"
        )
    if name in REFUSED_USERS:
        raise LaunchError(
            f"refusing to run as user {name!r} (it holds admin credentials); "
            "use the dedicated ostack-agent user"
        )
    return None


def _home_dir(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_dir
    except KeyError:
        return ""


def _installed_claude(
    passwd_home: str,
    lstat_fn: Callable[[str], os.stat_result],
    stat_fn: Callable[[str], os.stat_result],
    access_fn: Callable[[str, int], bool],
) -> Optional[str]:
    """Absolute path of the installed Claude CLI, or None when it is absent.

    ``<passwd home>/`` :data:`CLAUDE_INSTALL_REL` must, when it exists (even
    as a dangling symlink), resolve to a regular executable file; a symlink
    is followed (the official installer links into its versions directory).
    Anything else raises :class:`LaunchError` instead of silently using
    another ``claude`` from ``PATH``. Only the path is ever reported.
    """
    if not passwd_home or not os.path.isabs(passwd_home):
        return None
    path = os.path.join(os.path.normpath(passwd_home), CLAUDE_INSTALL_REL)
    try:
        lstat_fn(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise LaunchError(
            f"cannot check the installed claude CLI {path}; refusing to start"
        ) from None
    try:
        mode = stat_fn(path).st_mode
    except OSError:
        raise LaunchError(
            f"installed claude CLI {path} is a dangling symlink or cannot be checked; "
            "reinstall the Claude CLI"
        ) from None
    if not stat.S_ISREG(mode):
        raise LaunchError(f"installed claude CLI {path} is not a regular file; reinstall it")
    if not access_fn(path, os.X_OK):
        raise LaunchError(f"installed claude CLI {path} is not executable; reinstall it")
    return path


def passwd_home(uid: int) -> str:
    """The passwd home directory of ``uid`` (``""`` when there is no entry)."""
    return _home_dir(uid)


def installed_claude(
    passwd_home: str,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
    access_fn: Callable[[str, int], bool] = os.access,
) -> Optional[str]:
    """Public form of the installed Claude CLI lookup used by :func:`preflight`.

    Same result and the same :class:`LaunchError` as the private helper.
    """
    return _installed_claude(passwd_home, lstat_fn, stat_fn, access_fn)


def find_claude(
    passwd_home: str,
    environ: Mapping[str, str],
    venv_bin: Optional[str] = None,
    *,
    which: Callable[..., Optional[str]] = shutil.which,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
    access_fn: Callable[[str, int], bool] = os.access,
) -> str:
    """Absolute path of the ``claude`` to start; raise :class:`LaunchError`.

    The lookup of :func:`preflight`, shared with ``ostack-agent login``: the
    installed CLI at :data:`CLAUDE_INSTALL_REL` below ``passwd_home`` when
    that path exists (:func:`installed_claude` rules), else ``claude`` on the
    ``PATH`` that :func:`launch_env` builds from ``environ`` and
    ``venv_bin``. A relative result is refused.
    """
    claude = _installed_claude(passwd_home, lstat_fn, stat_fn, access_fn)
    if claude is not None:
        return claude
    env = launch_env(environ, venv_bin)
    found = which(CLAUDE_BIN, path=env["PATH"])
    if not found:
        raise LaunchError("claude CLI not found on PATH; install Claude Code for this user")
    if not os.path.isabs(found):
        raise LaunchError("claude CLI resolved to a relative path; fix PATH")
    return found


def _check_project_settings(
    path: str,
    lstat_fn: Callable[[str], os.stat_result],
    read_profile: Callable[[str], bytes],
) -> None:
    """Allow ``.claude/settings.json`` only as an exact copy of the profile."""
    try:
        mode = lstat_fn(path).st_mode
    except FileNotFoundError:
        return
    except OSError:
        raise LaunchError(f"cannot check {path}; refusing to start") from None
    refusal = f"{path} exists and is not an exact copy of the runtime profile; remove it to start"
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        raise LaunchError(refusal)
    try:
        data = read_profile(path)
    except OSError:
        raise LaunchError(f"cannot check {path}; refusing to start") from None
    if hashlib.sha256(data).hexdigest() != PROFILE_SHA256:
        raise LaunchError(refusal)


class _DuplicateKey(ValueError):
    """A JSON object repeats a key (the parsers could disagree on its value)."""


def _object_no_duplicates(pairs: List[Tuple[str, object]]) -> Dict[str, object]:
    result: Dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey("duplicate key")
        result[key] = value
    return result


def user_settings_risky(data: bytes) -> bool:
    """True when user settings bytes could widen the runtime permissions.

    Allowlist, fail-safe: only a UTF-8 JSON object without duplicate keys
    whose top-level keys are all in :data:`HARMLESS_USER_SETTINGS_KEYS`, or
    in :data:`INERT_USER_SETTINGS_VALUES` with a valid value, is harmless,
    and then only when ``permissions`` (if present) is an object
    whose subkeys are in :data:`HARMLESS_PERMISSION_KEYS`, are an empty list
    for :data:`EMPTY_PERMISSION_LISTS`, or have the exact value of
    :data:`FIXED_PERMISSION_VALUES`. Everything else is risky.
    """
    try:
        root = json.loads(data.decode("utf-8"), object_pairs_hook=_object_no_duplicates)
    except (ValueError, RecursionError):
        return True
    if not isinstance(root, dict):
        return True
    inert = dict(INERT_USER_SETTINGS_VALUES)
    for key, value in root.items():
        if key in HARMLESS_USER_SETTINGS_KEYS:
            continue
        if key in inert and inert[key](value):
            continue
        return True
    if "permissions" not in root:
        return False
    permissions = root["permissions"]
    if not isinstance(permissions, dict):
        return True
    fixed = dict(FIXED_PERMISSION_VALUES)
    for key, value in permissions.items():
        if key in HARMLESS_PERMISSION_KEYS:
            continue
        if key in EMPTY_PERMISSION_LISTS:
            if value != []:
                return True
            continue
        if key in fixed:
            if not isinstance(value, str) or value != fixed[key]:
                return True
            continue
        return True
    return False


def _user_settings_warning(
    home: str,
    lstat_fn: Callable[[str], os.stat_result],
    read_settings: Callable[[str], bytes],
) -> Optional[str]:
    """Warning text when the user-level settings could widen the permissions.

    Also warns when the file cannot be checked: ``lstat`` or read fails, it
    is a symlink or not a regular file, it is too large, or it does not
    parse. Only the path is ever printed, never the content.
    """
    if not home or not os.path.isabs(home):
        return None
    path = os.path.join(home, USER_SETTINGS_REL)
    warning = (
        f"WARNING: {path} exists; Claude Code merges it with the runtime profile and "
        "its allow rules can widen the permissions; keep no allow rules there"
    )
    try:
        mode = lstat_fn(path).st_mode
    except FileNotFoundError:
        return None
    except OSError:
        return warning
    if stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
        return warning
    try:
        data = read_settings(path)
    except (OSError, LaunchError):
        return warning
    if len(data) > MAX_USER_SETTINGS_BYTES or user_settings_risky(data):
        return warning
    return None


def _is_dir(stat_fn: Callable[[str], os.stat_result], path: str) -> bool:
    try:
        return stat.S_ISDIR(stat_fn(path).st_mode)
    except OSError:
        return False


def _check_deploy_root(
    deploy_root: Optional[str], stat_fn: Callable[[str], os.stat_result]
) -> Tuple[str, str]:
    """Absolute, normalized deploy root and its skills directory; both must exist."""
    root = os.path.expanduser(deploy_root if deploy_root is not None else DEFAULT_DEPLOY_ROOT)
    if not os.path.isabs(root):
        raise LaunchError("deploy root must be an absolute path")
    root = os.path.normpath(root)
    if not _is_dir(stat_fn, root):
        raise LaunchError(f"deploy root is not a directory: {root}")
    skills = os.path.join(root, SKILLS_REL)
    if not _is_dir(stat_fn, skills):
        raise LaunchError(f"skills directory missing in deploy root: {skills}")
    return root, skills


def resolve_deploy_root(
    deploy_root: Optional[str], stat_fn: Callable[[str], os.stat_result] = os.stat
) -> Tuple[str, str]:
    """Absolute deploy root and its skills directory; raise :class:`LaunchError`.

    The same check as :func:`preflight` and :func:`agent_preflight`
    (``None`` means :data:`DEFAULT_DEPLOY_ROOT`); both must be directories.
    """
    return _check_deploy_root(deploy_root, stat_fn)


def check_runtime_profile(
    root: str,
    *,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
    read_profile: Callable[[str], bytes] = _read_profile,
) -> str:
    """Path of the runtime profile below ``root``; raise :class:`LaunchError`.

    The profile must exist, must not be a symlink, must be a regular file
    and its sha256 must equal :data:`PROFILE_SHA256` (the check of
    :func:`preflight`, shared with ``ostack-agent doctor``).
    """
    profile = os.path.join(root, PROFILE_REL)
    try:
        mode = lstat_fn(profile).st_mode
    except OSError:
        raise LaunchError(f"runtime profile not found: {profile}") from None
    if stat.S_ISLNK(mode):
        raise LaunchError(f"runtime profile must not be a symlink: {profile}")
    if not stat.S_ISREG(mode):
        raise LaunchError(f"runtime profile is not a regular file: {profile}")
    try:
        data = read_profile(profile)
    except OSError as exc:
        raise LaunchError(f"cannot read runtime profile {profile}: {type(exc).__name__}") from None
    if hashlib.sha256(data).hexdigest() != PROFILE_SHA256:
        raise LaunchError(
            f"runtime profile {profile} does not match this ostack-agent version "
            "(sha256 mismatch); redeploy runtime/claude-settings.json unchanged"
        )
    return profile


def check_local_settings(
    root: str, *, lstat_fn: Callable[[str], os.stat_result] = os.lstat
) -> None:
    """Raise :class:`LaunchError` when ``.claude/settings.local.json`` exists below ``root``.

    It could widen the permissions; a failing ``lstat`` other than "not
    found" also refuses (the check of :func:`preflight`).
    """
    local_settings = os.path.join(root, LOCAL_SETTINGS_REL)
    try:
        lstat_fn(local_settings)
    except FileNotFoundError:
        return
    except OSError:
        raise LaunchError(f"cannot check {local_settings}; refusing to start") from None
    raise LaunchError(
        f"{local_settings} exists and could widen the permissions; remove it to start"
    )


def check_project_settings(
    root: str,
    *,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
    read_profile: Callable[[str], bytes] = _read_profile,
) -> None:
    """Allow ``.claude/settings.json`` below ``root`` only as an exact copy of the profile."""
    _check_project_settings(os.path.join(root, PROJECT_SETTINGS_REL), lstat_fn, read_profile)


def agent_preflight(
    deploy_root: Optional[str],
    allow_user: Optional[str] = None,
    *,
    geteuid: Callable[[], int] = os.geteuid,
    username: Callable[[int], str] = _username,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
) -> AgentPreflight:
    """Checks before the in-process agent (``openai-compat``) starts a turn.

    The same user checks as :func:`preflight` (never root, not ``stack``
    unless ``allow_user`` names it) and the same deploy root and
    ``.claude/skills`` checks. Neither the ``claude`` binary nor the runtime
    profile is required: that profile only applies to the Claude Code CLI;
    this path runs ``ostack`` in-process behind the tool allowlist.
    """
    euid = geteuid()
    warnings: List[str] = []
    user_warning = _check_user(euid, username(euid), allow_user)
    if user_warning:
        warnings.append(user_warning)
    root, skills = _check_deploy_root(deploy_root, stat_fn)
    return AgentPreflight(deploy_root=root, skills_dir=skills, warnings=tuple(warnings))


def preflight(
    deploy_root: Optional[str],
    allow_user: Optional[str] = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
    venv_bin: Optional[str] = None,
    geteuid: Callable[[], int] = os.geteuid,
    username: Callable[[int], str] = _username,
    which: Callable[..., Optional[str]] = shutil.which,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
    read_profile: Callable[[str], bytes] = _read_profile,
    home_dir: Optional[Callable[[int], str]] = None,
    read_user_settings: Callable[[str], bytes] = _read_user_settings,
    access_fn: Callable[[str, int], bool] = os.access,
) -> Preflight:
    """Run every check before starting ``claude``; raise :class:`LaunchError`.

    ``deploy_root`` is the validated ``config.yaml`` value (``None`` means
    :data:`DEFAULT_DEPLOY_ROOT`). ``claude`` is the installed CLI at
    :data:`CLAUDE_INSTALL_REL` below the passwd home (``home_dir``, never
    ``HOME``) when that path exists; only when it does not is ``claude``
    looked up on the ``PATH`` that :func:`launch_env` builds from
    ``environ`` and ``venv_bin``. ``home_dir`` defaults to the passwd
    lookup, resolved at call time. The user settings file is looked up
    below ``HOME`` from ``environ`` (or the passwd home directory when
    ``HOME`` is unset) and read with ``read_user_settings``.
    """
    if environ is None:
        environ = os.environ
    if home_dir is None:
        home_dir = _home_dir
    euid = geteuid()
    warnings: List[str] = []
    user_warning = _check_user(euid, username(euid), allow_user)
    if user_warning:
        warnings.append(user_warning)

    root, _skills = _check_deploy_root(deploy_root, stat_fn)

    profile = check_runtime_profile(root, lstat_fn=lstat_fn, read_profile=read_profile)
    check_local_settings(root, lstat_fn=lstat_fn)
    check_project_settings(root, lstat_fn=lstat_fn, read_profile=read_profile)

    passwd_home = home_dir(euid)
    home = environ.get("HOME") or passwd_home
    settings_warning = _user_settings_warning(home, lstat_fn, read_user_settings)
    if settings_warning:
        warnings.append(settings_warning)

    claude = find_claude(
        passwd_home,
        environ,
        venv_bin,
        which=which,
        lstat_fn=lstat_fn,
        stat_fn=stat_fn,
        access_fn=access_fn,
    )
    return Preflight(claude=claude, profile=profile, deploy_root=root, warnings=tuple(warnings))
