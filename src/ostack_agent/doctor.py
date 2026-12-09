"""``ostack-agent doctor``: local checks of the agent installation (R3-24a).

Each check returns one :class:`CheckResult` (``PASS``, ``WARN`` or
``FAIL`` with a fixed hint). The checks of this module, in this order:

- ``config``: ``config.yaml`` is valid (:func:`ostack_agent.config.load_config`);
  the text of a :class:`ConfigError` is never shown (``ostack detect`` does);
- ``profile``: the deploy root (from the config, else
  :data:`ostack_agent.launcher.DEFAULT_DEPLOY_ROOT`) with its skills
  directory, the runtime profile (not a symlink, a regular file, sha256 =
  :data:`ostack_agent.launcher.PROFILE_SHA256`), no
  ``.claude/settings.local.json`` and no ``.claude/settings.json`` other
  than an exact copy of the profile: the same helpers as
  :func:`ostack_agent.launcher.preflight`;
- ``isolation-overcloudrc``: :data:`OVERCLOUDRC_PATH` (the director
  credentials of the TripleO ``stack`` user) must not open for this user.
  It is opened with ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK`` and closed at
  once: not one byte is read. Opened means ``FAIL``; ``EACCES``,
  ``ENOENT``, ``ENOTDIR`` and ``ELOOP`` mean ``PASS``;
- ``extras``: the optional extras ``[tui]`` (``prompt_toolkit``) and
  ``[osc]`` (``openstackclient``) are found by
  :func:`importlib.util.find_spec` (nothing is imported); a missing extra is
  a ``WARN``, never a ``FAIL``.

A check that raises anything unexpected is a ``FAIL`` with the fixed
:data:`UNEXPECTED_HINT`, so ``doctor`` never prints a traceback. Hints are
constants: no path below a home directory, no file content, no secret.

Read-only: no file is written, no process is started and no socket is
opened. Every I/O function is injectable (:class:`DoctorIO`) so the checks
are tested with fakes. Only the standard library and the package's config
and launcher modules are used; no read tool module imports this one.
"""

import errno
import importlib.util
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Sequence, Tuple

from ostack_agent import launcher
from ostack_agent.config import Config, ConfigError, load_config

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

#: ``(module, extra, purpose)`` of the optional extras.
EXTRAS: Tuple[Tuple[str, str, str], ...] = (
    ("prompt_toolkit", "tui", "full-screen chat"),
    ("openstackclient", "osc", "ostack os"),
)

UNEXPECTED_HINT = "the check failed unexpectedly; run it again or report it"
CONFIG_OK = "config.yaml is valid"
CONFIG_BAD = "config.yaml is invalid or unreadable; 'ostack detect' shows why"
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
    find_spec: Callable[[str], Any] = field(default=lambda name: importlib.util.find_spec(name))
    overcloudrc: Optional[str] = None  # None: OVERCLOUDRC_PATH at call time


@dataclass
class _State:
    """What one check passes to the next (the loaded config)."""

    config: Optional[Config] = None


def check_config(io: DoctorIO, state: _State) -> CheckResult:
    try:
        state.config = io.load_config()
    except ConfigError:
        return CheckResult("config", FAIL, CONFIG_BAD)
    return CheckResult("config", PASS, CONFIG_OK)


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


#: ``(name, check)`` in the fixed order of the output.
CHECKS: Tuple[Tuple[str, Callable[[DoctorIO, _State], CheckResult]], ...] = (
    ("config", check_config),
    ("profile", check_profile),
    ("isolation-overcloudrc", check_overcloudrc),
    ("extras", check_extras),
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
