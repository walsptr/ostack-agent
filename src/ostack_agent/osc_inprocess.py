"""Run python-openstackclient in-process behind the read-only HTTP guard.

:func:`run_inprocess` runs one guarded read command with the
``OpenStackShell`` of python-openstackclient inside the current process, so
every API request it makes passes through the HTTP guard of
:func:`ostack_agent.api.client.install_http_guard` (only GET/HEAD and the
POST to ``<auth_url>/v3/auth/tokens`` reach the network). It is the
in-process counterpart of :func:`ostack_agent.osc.run_openstack`'s
subprocess runner and returns the same :class:`ostack_agent.osc.RunResult`,
so ``osc._classify_failure``/``osc._parse_output`` apply unchanged.
``ostack os`` uses it (through ``osc.run_openstack``, injected as
``cli.osc_inprocess_runner``) when ``openstack_cli`` is not set in
``config.yaml``.

The shell class is always subclassed here (the injectable ``shell_factory``
only returns the base class), and the subclass:

- wraps ``client_manager.setup_auth`` right after ``initialize_app`` built
  the client manager, so the guard is installed on ``client_manager.session``
  as soon as the original ``setup_auth`` created it, before the first token,
  discovery or API request; the session also gets the per-request timeout
  ``osc.OSC_TIMEOUT``;
- checks in ``prepare_to_run_command`` (after the original, before the
  command runs) that the session is guarded and, when the client manager
  has an openstacksdk ``sdk_connection``, that the connection uses that
  very session (osc_lib builds it from the same cached session).

Anything that cannot be guarded raises :class:`ReadOnlyViolation` with a
fixed message and the command is not run (fail closed). Because cliff and
osc_lib catch exceptions of the command, every refusal is also recorded and
raised again after the shell returned. osc_lib caches client handles on the
``ClientManager`` class; they are reset before and after every run so each
run uses only clients built from its own guarded session.

Process state touched by the shell is restored after every run, under one
module lock: ``OS_*`` environment variables are removed for the run (the
cloud only comes from ``--os-cloud``/``--os-region-name`` built here),
``sys.stdin`` is an empty non-TTY stream (no password prompt),
``sys.stdout``/``sys.stderr`` are bounded buffers, and the root logger
handlers, logger levels, warning filters and the locale are put back.

No ``subprocess`` and none of the agent application modules are used
(tests/test_osc_inprocess.py checks the imports).
"""

import contextlib
import importlib.metadata
import io
import locale
import logging
import os
import re
import sys
import threading
import warnings
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ostack_agent.api.client import (
    HTTP_GUARD_NOT_INSTALLED,
    http_guard_installed,
    install_http_guard,
)
from ostack_agent.osc import (
    FORMAT_OPTION_MESSAGE,
    MAX_STDERR_BYTES,
    MAX_STDOUT_BYTES,
    NO_CLOUD_MESSAGE,
    OSC_TIMEOUT,
    PLUGIN_ENTRY_POINT_GROUP,
    PLUGIN_ENTRY_POINTS,
    OscError,
    OscUnavailable,
    RunResult,
    _is_format_option,
    plugin_for,
    plugin_missing_message,
)
from ostack_agent.readonly import ReadOnlyViolation, check_openstack_argv

UNEXPECTED_MESSAGE = "openstack client failed unexpectedly"
BAD_REGION_MESSAGE = "openstack: region in config.yaml is not a valid name"

# Environment variables read by openstacksdk/osc_lib (OS_CLOUD, OS_PASSWORD,
# OS_AUTH_URL, OS_CLIENT_CONFIG_FILE, ...); hidden for the run.
ENV_PREFIX = "OS_"

# Same shape as config.yaml names (config._NAME_RE): never an option.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")

# Exit code of a SystemExit whose code is neither None nor an int.
SYSTEM_EXIT_OTHER = 2

ShellFactory = Callable[[], Any]
# Probe for an OSC plugin: pip package name (from osc.PLUGIN_COMMANDS) -> installed?
PluginProbe = Callable[[str], bool]

_RUN_LOCK = threading.Lock()

# Guard state of the run holding _RUN_LOCK. A guarded session can outlive
# its run (osc_lib caches client handles on the ClientManager class), so
# its refusal callback reports to whichever run is active, never to a
# finished one.
_ACTIVE: List["_GuardState"] = []


def load_openstack_shell() -> Any:
    """Default ``shell_factory``: the ``OpenStackShell`` class of
    python-openstackclient, imported only when called."""
    try:
        from openstackclient.shell import OpenStackShell
    except ImportError:
        raise OscUnavailable() from None
    return OpenStackShell


# --------------------------------------------------------------------------
# Guard hooks
# --------------------------------------------------------------------------


class _GuardState:
    """Per-run guard state; remembers the first refusal."""

    def __init__(self) -> None:
        self.violation: Optional[ReadOnlyViolation] = None

    def record(self, exc: ReadOnlyViolation) -> None:
        if self.violation is None:
            self.violation = exc

    def fail(self) -> ReadOnlyViolation:
        exc = ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED)
        self.record(exc)
        return exc

    def guard_session(self, manager: Any) -> None:
        """Install the guard on ``manager.session`` and set its timeout."""
        try:
            session = manager.session
            if not http_guard_installed(session):
                install_http_guard(session, on_refused=_record_refusal)
            session.timeout = float(OSC_TIMEOUT)
            ok = http_guard_installed(session)
        except ReadOnlyViolation as exc:
            self.record(exc)
            raise
        except Exception:
            ok = False
        if not ok:
            raise self.fail()

    def hook_setup_auth(self, shell: Any) -> None:
        """Wrap ``shell.client_manager.setup_auth`` so the guard follows it."""
        try:
            manager = shell.client_manager
            _reset_client_caches(manager)
            original = manager.setup_auth
            if not callable(original):
                raise TypeError("setup_auth")

            def setup_auth(*args: Any, **kwargs: Any) -> Any:
                result = original(*args, **kwargs)
                self.guard_session(manager)
                return result

            manager.setup_auth = setup_auth
            ok = manager.setup_auth is setup_auth
        except Exception:
            ok = False
        if not ok:
            raise self.fail()

    def verify(self, shell: Any) -> None:
        """Refuse to run the command unless its session is guarded.

        osc_lib also gives the client manager an openstacksdk
        ``sdk_connection`` (used by many commands); its session must be the
        guarded ``client_manager.session`` object itself, else the command
        could send requests around the guard.
        """
        try:
            manager = shell.client_manager
            session = manager.session
            ok = http_guard_installed(session)
            # Absent or None: no openstacksdk connection that could bypass it.
            connection = getattr(manager, "sdk_connection", None)
            if ok and connection is not None:
                ok = connection.session is session
        except Exception:
            ok = False
        if not ok:
            raise self.fail()


def _record_refusal(exc: ReadOnlyViolation) -> None:
    """Refusal callback of every guard installed here: the active run records it."""
    for state in _ACTIVE:
        state.record(exc)


def _reset_client_caches(manager: Any) -> None:
    """Drop client handles osc_lib caches on the ClientManager class.

    osc_lib's ``ClientCache`` descriptor keeps the first client it built
    (``_handle``) on the class, so a second in-process run would reuse the
    first run's client, session and cloud. Resetting the handles makes every
    run build its clients from its own guarded session, like a new process.
    Best effort: objects without the ``factory``/``_handle`` pair are left
    alone.
    """
    for cls in type(manager).__mro__:
        for value in list(vars(cls).values()):
            attrs = getattr(value, "__dict__", None)
            if isinstance(attrs, dict) and "_handle" in attrs and "factory" in attrs:
                with contextlib.suppress(AttributeError, TypeError):
                    value._handle = None


def _guarded_shell_class(base: Any, state: _GuardState) -> Any:
    if not isinstance(base, type):
        raise OscError(UNEXPECTED_MESSAGE)

    class GuardedOpenStackShell(base):  # type: ignore[misc, valid-type]
        def initialize_app(self, argv: Any) -> Any:
            result = super().initialize_app(argv)
            state.hook_setup_auth(self)
            return result

        def prepare_to_run_command(self, cmd: Any) -> Any:
            result = super().prepare_to_run_command(cmd)
            state.verify(self)
            return result

    return GuardedOpenStackShell


# --------------------------------------------------------------------------
# Bounded output streams
# --------------------------------------------------------------------------


class _HeadText(io.TextIOBase):
    """Text stream keeping the first ``limit`` bytes (UTF-8) written."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit
        self._data = bytearray()

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return False

    def write(self, text: str) -> int:  # type: ignore[override]
        if not isinstance(text, str):
            raise TypeError("write() argument must be str")
        room = self._limit - len(self._data)
        if room > 0:
            # Every character is at least one byte: room characters suffice.
            self._data += text[:room].encode("utf-8", "replace")[:room]
        return len(text)

    def getvalue(self) -> bytes:
        return bytes(self._data)


class _TailText(_HeadText):
    """Text stream keeping the last ``limit`` bytes (UTF-8) written."""

    def write(self, text: str) -> int:  # type: ignore[override]
        if not isinstance(text, str):
            raise TypeError("write() argument must be str")
        self._data += text[-self._limit :].encode("utf-8", "replace")
        if len(self._data) > self._limit:
            del self._data[: len(self._data) - self._limit]
        return len(text)


# --------------------------------------------------------------------------
# Process state
# --------------------------------------------------------------------------

_LoggingState = Tuple[List[logging.Handler], int, Dict[str, int]]


def _logging_state() -> _LoggingState:
    root = logging.getLogger()
    levels = {
        name: logger.level
        for name, logger in list(logging.Logger.manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
    }
    return list(root.handlers), root.level, levels


def _restore_logging(state: _LoggingState) -> None:
    handlers, level, levels = state
    root = logging.getLogger()
    added = [handler for handler in root.handlers if handler not in handlers]
    root.handlers = list(handlers)
    root.setLevel(level)
    for name, value in levels.items():
        logger = logging.Logger.manager.loggerDict.get(name)
        if isinstance(logger, logging.Logger):
            logger.setLevel(value)
    for handler in added:
        with contextlib.suppress(Exception):
            handler.close()


def _current_locale() -> Optional[str]:
    try:
        return locale.setlocale(locale.LC_ALL)
    except (locale.Error, ValueError):
        return None


def _restore_locale(saved: Optional[str]) -> None:
    if saved is not None:
        with contextlib.suppress(locale.Error, ValueError):
            locale.setlocale(locale.LC_ALL, saved)


def _os_env_names() -> List[str]:
    return [name for name in list(os.environ) if name.startswith(ENV_PREFIX)]


def _exit_code(code: Any) -> int:
    """``SystemExit.code`` as a return code: None -> 0, int -> itself, else 2."""
    if code is None:
        return 0
    if isinstance(code, int) and not isinstance(code, bool):
        return code
    return SYSTEM_EXIT_OTHER


def _run_shell(factory: ShellFactory, argv: List[str]) -> int:
    state = _GuardState()
    shell: Any = None
    _ACTIVE[:] = [state]
    try:
        shell = _guarded_shell_class(factory(), state)()
        code = shell.run(list(argv))
    except (ReadOnlyViolation, OscError):
        raise
    except SystemExit as exc:
        code = _exit_code(exc.code)
    except Exception:
        if state.violation is not None:
            raise state.violation from None
        raise OscError(UNEXPECTED_MESSAGE) from None
    finally:
        _ACTIVE[:] = []
        manager = getattr(shell, "__dict__", {}).get("client_manager")
        if manager is not None:
            with contextlib.suppress(Exception):
                _reset_client_caches(manager)
    if state.violation is not None:
        raise state.violation
    if not isinstance(code, int) or isinstance(code, bool):
        raise OscError(UNEXPECTED_MESSAGE)
    return code


def _run_locked(factory: ShellFactory, argv: List[str]) -> RunResult:
    stdout = _HeadText(MAX_STDOUT_BYTES + 1)
    stderr = _TailText(MAX_STDERR_BYTES)
    saved_env = {name: os.environ[name] for name in _os_env_names()}
    saved_streams = (sys.stdin, sys.stdout, sys.stderr)
    saved_logging = _logging_state()
    saved_locale = _current_locale()
    try:
        for name in saved_env:
            os.environ.pop(name, None)
        sys.stdin = io.StringIO("")
        sys.stdout = stdout
        sys.stderr = stderr
        with warnings.catch_warnings():
            code = _run_shell(factory, argv)
    finally:
        sys.stdin, sys.stdout, sys.stderr = saved_streams
        _restore_logging(saved_logging)
        _restore_locale(saved_locale)
        for name in _os_env_names():
            os.environ.pop(name, None)
        os.environ.update(saved_env)
    return RunResult(code, stdout.getvalue(), stderr.getvalue())


def _extension_entry_points(group: str) -> Any:
    """Entry points of ``group`` from the installed distributions' metadata.

    ``importlib.metadata.entry_points()`` is a dict of group -> entry points
    on Python 3.9 and an object with ``select`` on 3.10 and later. Only the
    metadata is read: no plugin module is imported.
    """
    found = importlib.metadata.entry_points()
    select = getattr(found, "select", None)
    if callable(select):
        return select(group=group)
    return found.get(group, ())


def plugin_installed(package: str) -> bool:
    """Default ``plugin_available`` probe: is the OSC plugin ``package`` installed?

    True when an entry point named ``osc.PLUGIN_ENTRY_POINTS[package]`` is in
    the ``openstack.cli.extension`` group. Unknown package or any error ->
    False (fail closed to the fixed message).
    """
    try:
        name = PLUGIN_ENTRY_POINTS[package]
        return any(
            getattr(entry, "name", None) == name
            for entry in _extension_entry_points(PLUGIN_ENTRY_POINT_GROUP)
        )
    except Exception:
        return False


def run_inprocess(
    args: Sequence[str],
    cloud: Optional[str],
    region: Optional[str],
    *,
    shell_factory: Optional[ShellFactory] = None,
    plugin_available: Optional[PluginProbe] = None,
) -> RunResult:
    """Run one read-only ``openstack`` command in-process; return its raw result.

    ``args`` is the argv without ``openstack`` and without format options.
    Order: the read-only guard (:class:`ReadOnlyViolation` propagates),
    format options rejected, ``cloud`` required (``region`` optional), then
    the shell runs ``["--os-cloud", cloud, ("--os-region-name", region),
    *args, "-f", "json"]`` with the HTTP guard installed. ``shell_factory``
    returns the base shell class (default :func:`load_openstack_shell`).

    A command provided by an OSC plugin (:func:`ostack_agent.osc.plugin_for`)
    first asks ``plugin_available(package)`` (default
    :func:`plugin_installed`); anything but True (an exception of the probe
    included) raises :class:`OscError`
    with the fixed ``openstack plugin not installed: <package>`` line before
    the shell is built or the lock taken. Core commands never call the probe.

    Exit codes: an int from ``run()`` is returned as is; ``SystemExit`` gives
    its code (None -> 0, non-int -> 2). A refused or unguarded request
    raises the :class:`ReadOnlyViolation`; any other exception raises
    :class:`OscError` with :data:`UNEXPECTED_MESSAGE` (no traceback, no echo).
    """
    tokens = list(args)
    check_openstack_argv(tokens)
    if any(_is_format_option(arg) for arg in tokens):
        raise OscError(FORMAT_OPTION_MESSAGE)
    if not isinstance(cloud, str) or not _NAME_RE.fullmatch(cloud):
        raise OscError(NO_CLOUD_MESSAGE)
    argv = ["--os-cloud", cloud]
    if region:
        if not isinstance(region, str) or not _NAME_RE.fullmatch(region):
            raise OscError(BAD_REGION_MESSAGE)
        argv += ["--os-region-name", region]
    argv += [*tokens, "-f", "json"]
    package = plugin_for(tokens)
    if package is not None:
        probe = plugin_installed if plugin_available is None else plugin_available
        try:
            installed = probe(package) is True
        except Exception:
            # Fail closed to the same fixed line; the exception text is
            # never shown (KeyboardInterrupt/SystemExit still propagate).
            installed = False
        if not installed:
            raise OscError(plugin_missing_message(package))
    factory = load_openstack_shell if shell_factory is None else shell_factory
    with _RUN_LOCK:
        return _run_locked(factory, argv)
