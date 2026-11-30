"""Operator launcher: preflight checks and fixed argv/env for ``claude``.

``ostack chat`` / ``ostack ask`` (wired in ``cli.py``) start the Claude Code
CLI with the read-only runtime profile ``runtime/claude-settings.json``.
This module only *prepares* that launch; it never runs anything itself.

Security properties:

- argv is built from a fixed list: the absolute ``claude`` path, ``-p`` for
  ``ask``, one ``--settings <profile>`` and optionally ``--output-format
  json``. There is no passthrough of free arguments and no environment
  variable is read to add arguments. The ``ask`` question is never an argv
  element (it is sent on stdin by the caller), so a question such as
  ``--dangerously-skip-permissions`` can never become an option.
- the profile must be a regular file (not a symlink) whose sha256 equals
  :data:`PROFILE_SHA256`, the hash of the repository version;
- a ``.claude/settings.local.json`` in the deploy root (which could widen
  the permissions) refuses the launch;
- never as root (euid 0) and not as the TripleO ``stack`` user, which holds
  admin credentials; ``allow_user`` lifts the ``stack`` refusal for one
  exact user name (lab tests only) and never allows root.

Only the standard library is used, and the read tools (``api/``,
``platform/``, ``normalize``, ...) never import this module. All I/O is
injectable so the checks can be tested without a real ``claude``.
"""

import hashlib
import os
import pwd
import shutil
import stat
import sys
from dataclasses import dataclass
from typing import Callable, Dict, List, Mapping, Optional

PROFILE_REL = "runtime/claude-settings.json"
SKILLS_REL = ".claude/skills"
LOCAL_SETTINGS_REL = ".claude/settings.local.json"
# sha256 of runtime/claude-settings.json in this repository version.
# tests/test_launcher.py asserts it matches; update both together.
PROFILE_SHA256 = "4df191d79ec1eba6fe015746f0e546ed1aa18f177d99e848b930317402a81506"
DEFAULT_DEPLOY_ROOT = "~/ostack-agent"
CLAUDE_BIN = "claude"
# Users that may never start the agent. root is refused by euid as well.
REFUSED_USERS = ("root", "stack")
# The profile is a small JSON file; refuse to hash anything much larger.
MAX_PROFILE_BYTES = 1024 * 1024


class LaunchError(Exception):
    """A preflight check failed; the message is safe to show (no file content)."""


@dataclass(frozen=True)
class Preflight:
    """Result of a successful :func:`preflight`."""

    claude: str  # absolute path of the claude binary
    profile: str  # absolute path of the runtime profile
    deploy_root: str  # absolute deploy root (cwd for claude)
    # Set when allow_user lifted a refusal; the caller prints it on stderr.
    warning: Optional[str] = None


def default_venv_bin() -> str:
    """Directory of the running interpreter (the venv ``bin`` holding ``ostack``).

    No ``realpath``: in a venv ``sys.executable`` is a symlink into the
    venv ``bin`` and resolving it would skip the venv.
    """
    return os.path.dirname(sys.executable)


def launch_env(environ: Mapping[str, str], venv_bin: Optional[str] = None) -> Dict[str, str]:
    """Copy of ``environ`` with ``venv_bin`` prepended to ``PATH``."""
    if venv_bin is None:
        venv_bin = default_venv_bin()
    env = dict(environ)
    old_path = env.get("PATH", "")
    env["PATH"] = venv_bin + os.pathsep + old_path if old_path else venv_bin
    return env


def chat_argv(pre: Preflight) -> List[str]:
    """argv of the interactive session."""
    return [pre.claude, "--settings", pre.profile]


def ask_argv(pre: Preflight, json_out: bool = False) -> List[str]:
    """argv of a one-shot question; the question itself goes on stdin."""
    argv = [pre.claude, "-p", "--settings", pre.profile]
    if json_out:
        argv += ["--output-format", "json"]
    return argv


def _username(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        raise LaunchError(f"cannot resolve the user name of uid {uid}") from None


def _read_profile(path: str) -> bytes:
    """Read the profile without following a symlink, capped in size."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise LaunchError(f"runtime profile is not a regular file: {path}")
        chunks = []
        size = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            size += len(chunk)
            if size > MAX_PROFILE_BYTES:
                raise LaunchError(f"runtime profile is too large: {path}")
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


def _is_dir(stat_fn: Callable[[str], os.stat_result], path: str) -> bool:
    try:
        return stat.S_ISDIR(stat_fn(path).st_mode)
    except OSError:
        return False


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
) -> Preflight:
    """Run every check before starting ``claude``; raise :class:`LaunchError`.

    ``deploy_root`` is the validated ``config.yaml`` value (``None`` means
    :data:`DEFAULT_DEPLOY_ROOT`). ``claude`` is looked up on the ``PATH``
    that :func:`launch_env` builds from ``environ`` and ``venv_bin``.
    """
    euid = geteuid()
    warning = _check_user(euid, username(euid), allow_user)

    root = os.path.expanduser(deploy_root if deploy_root is not None else DEFAULT_DEPLOY_ROOT)
    if not os.path.isabs(root):
        raise LaunchError("deploy root must be an absolute path")
    root = os.path.normpath(root)
    if not _is_dir(stat_fn, root):
        raise LaunchError(f"deploy root is not a directory: {root}")
    skills = os.path.join(root, SKILLS_REL)
    if not _is_dir(stat_fn, skills):
        raise LaunchError(f"skills directory missing in deploy root: {skills}")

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

    local_settings = os.path.join(root, LOCAL_SETTINGS_REL)
    try:
        lstat_fn(local_settings)
    except FileNotFoundError:
        pass
    except OSError:
        raise LaunchError(f"cannot check {local_settings}; refusing to start") from None
    else:
        raise LaunchError(
            f"{local_settings} exists and could widen the permissions; remove it to start"
        )

    env = launch_env(environ if environ is not None else os.environ, venv_bin)
    claude = which(CLAUDE_BIN, path=env["PATH"])
    if not claude:
        raise LaunchError("claude CLI not found on PATH; install Claude Code for this user")
    if not os.path.isabs(claude):
        raise LaunchError("claude CLI resolved to a relative path; fix PATH")

    return Preflight(claude=claude, profile=profile, deploy_root=root, warning=warning)
