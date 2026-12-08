"""Preview or write ``config.yaml`` from a TripleO Ansible inventory (stdin).

Run as the agent user, never as a console script::

    venv/bin/python -I -m ostack_agent.config_writer preview --cloud NAME [--log-timezone TZ]
    venv/bin/python -I -m ostack_agent.config_writer write --cloud NAME [--log-timezone TZ] \
        [--force]

Both read the JSON printed by the Ansible inventory command with ``--list``
from stdin (at most :data:`MAX_INPUT_BYTES`, checked before parsing) and
render it with :mod:`ostack_agent.tripleo_inventory`. ``preview`` prints the
text on stdout and opens no file for writing. ``write`` stores exactly the
same bytes in the fixed file ``~/.config/ostack-agent/config.yaml``: the home
comes from the passwd database (never ``HOME``, ``OSTACK_CONFIG`` or an
argument), the directory follows the rules of
:mod:`ostack_agent.provider_token` (0700, owned by the user, not a symlink),
the file is mode 0600 and replaced atomically.

An existing ``config.yaml`` is never replaced without ``--force``. With
``--force`` its content is first copied to a new
``config.yaml.bak.<UTC YYYYmmddTHHMMSSZ>`` (``O_CREAT | O_EXCL |
O_NOFOLLOW``, mode 0600); when that fails the target is left untouched. A
target that is a symlink, not a regular file or owned by another user is
refused, also with ``--force``.

Exit codes: 0 success, 1 error (one fixed line on stderr, nothing on
stdout), 2 usage error (one fixed line that never echoes an argument).
Warnings of the inventory mapping go to stderr. This module reads no
environment variable, runs no process, opens no socket and must never be
imported by a read tool module.
"""

import json
import os
import stat
import sys
from datetime import datetime, timezone
from typing import IO, Callable, Dict, List, NamedTuple, Optional

from ostack_agent import provider_token
from ostack_agent.provider_token import TokenError
from ostack_agent.tripleo_inventory import InventoryError, build_config, check_params, render_config

CONFIG_FILE = "config.yaml"
DISPLAY_PATH = "~/.config/ostack-agent/config.yaml"
BACKUP_INFIX = ".bak."
MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_OLD_BYTES = 8 * 1024 * 1024
MAX_INT_DIGITS = 32
FILE_MODE = 0o600

USAGE = (
    "usage: python -I -m ostack_agent.config_writer preview|write "
    "--cloud NAME [--log-timezone TZ] [--force (write only)]"
)
ERR_USAGE = f"config writer: invalid arguments; {USAGE}"
ERR_INPUT = "config writer: cannot read the inventory from stdin"
ERR_TOO_BIG = "config writer: inventory input is larger than 8 MiB"
ERR_JSON = (
    "config writer: input is not valid JSON; pipe the Ansible inventory --list output to stdin"
)
ERR_HOME = "config writer: cannot find the home directory of this user"
ERR_DIR = (
    "config writer: ~/.config/ostack-agent must be a directory owned by this user, "
    "not a symlink and not writable by group or others"
)
ERR_WRITE = f"config writer: cannot write {DISPLAY_PATH}"
ERR_EXISTS = (
    f"config writer: {DISPLAY_PATH} already exists; nothing written "
    "(use write --force to replace it, a backup is kept)"
)
ERR_TARGET = (
    f"config writer: {DISPLAY_PATH} is a symlink, not a regular file or not owned by "
    "this user; nothing written"
)
ERR_BACKUP = f"config writer: cannot back up {DISPLAY_PATH}; it is unchanged"
ERR_OUTPUT = "config writer: cannot write to stdout"
ERR_UNEXPECTED = "config writer: unexpected error"

_TOKEN_ERRORS: Dict[str, str] = {
    provider_token.ERR_HOME: ERR_HOME,
    provider_token.ERR_DIR: ERR_DIR,
}

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_READ_FLAGS = (
    os.O_RDONLY | _NOFOLLOW | _CLOEXEC | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
)
_BACKUP_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC


class WriterError(Exception):
    """Writing failed; the message is one of the fixed ``ERR_*`` strings."""


class _Args(NamedTuple):
    command: str
    cloud: str
    log_timezone: str
    force: bool


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_args(argv: List[str]) -> Optional[_Args]:
    """The parsed arguments, or None for any usage error."""
    if not argv or argv[0] not in ("preview", "write"):
        return None
    command = argv[0]
    rest = argv[1:]
    values: Dict[str, str] = {}
    force = False
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--force":
            if command != "write" or force:
                return None
            force = True
            i += 1
            continue
        name, sep, value = arg.partition("=")
        if name not in ("--cloud", "--log-timezone") or name in values:
            return None
        if sep:
            i += 1
        else:
            if i + 1 >= len(rest):
                return None
            value = rest[i + 1]
            i += 2
        values[name] = value
    if "--cloud" not in values:
        return None
    return _Args(command, values["--cloud"], values.get("--log-timezone", "UTC"), force)


def read_input(stream: IO[bytes]) -> bytes:
    """At most :data:`MAX_INPUT_BYTES` from ``stream``; more is an error."""
    chunks = []
    size = 0
    try:
        while size <= MAX_INPUT_BYTES:
            chunk = stream.read(MAX_INPUT_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except (OSError, ValueError):
        raise WriterError(ERR_INPUT) from None
    if size > MAX_INPUT_BYTES:
        raise WriterError(ERR_TOO_BIG)
    return b"".join(chunks)


def _parse_int(text: str) -> int:
    # Python 3.9 converts huge integer literals in quadratic time; the
    # inventory mapping never needs a number, so a long one is refused.
    if len(text) > MAX_INT_DIGITS:
        raise ValueError("integer too long")
    return int(text)


def parse_inventory(raw: bytes) -> object:
    """``json.loads`` of ``raw`` (UTF-8); any failure is :data:`ERR_JSON`."""
    try:
        return json.loads(raw.decode("utf-8"), parse_int=_parse_int)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise WriterError(ERR_JSON) from None


def backup_name(now: datetime) -> str:
    """``config.yaml.bak.<UTC YYYYmmddTHHMMSSZ>`` for ``now``."""
    return CONFIG_FILE + BACKUP_INFIX + now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _close(fd: Optional[int]) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _target_stat(dir_fd: int) -> Optional[os.stat_result]:
    try:
        return os.stat(CONFIG_FILE, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except OSError:
        raise WriterError(ERR_WRITE) from None


def _safe_target(st: os.stat_result) -> bool:
    return stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid()


def _read_old(dir_fd: int) -> bytes:
    """Content of the existing ``config.yaml`` (regular file of this user)."""
    try:
        fd = os.open(CONFIG_FILE, _READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        raise WriterError(ERR_BACKUP) from None
    try:
        st = os.fstat(fd)
        if not _safe_target(st):
            raise WriterError(ERR_TARGET)
        chunks = []
        size = 0
        while size <= MAX_OLD_BYTES:
            chunk = os.read(fd, MAX_OLD_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        raise WriterError(ERR_BACKUP) from None
    finally:
        _close(fd)
    if size > MAX_OLD_BYTES:
        raise WriterError(ERR_BACKUP)
    return b"".join(chunks)


def _backup(dir_fd: int, now: datetime) -> str:
    """Copy ``config.yaml`` to a new backup file; returns the backup name."""
    old = _read_old(dir_fd)
    name = backup_name(now)
    try:
        fd = os.open(name, _BACKUP_FLAGS, FILE_MODE, dir_fd=dir_fd)
    except OSError:  # EEXIST, ELOOP (symlink), EACCES ...
        raise WriterError(ERR_BACKUP) from None
    done = False
    try:
        try:
            os.fchmod(fd, FILE_MODE)  # exactly 0600, whatever the umask
            _write_all(fd, old)
            os.fsync(fd)
            done = True
        finally:
            os.close(fd)
    except OSError:
        done = False
    if not done:
        try:
            os.unlink(name, dir_fd=dir_fd)
        except OSError:
            pass
        raise WriterError(ERR_BACKUP)
    return name


def write_config(
    data: bytes,
    *,
    force: bool = False,
    home: Optional[str] = None,
    now: Optional[Callable[[], datetime]] = None,
) -> Optional[str]:
    """Store ``data`` as ``~/.config/ostack-agent/config.yaml`` (mode 0600).

    Returns the backup file name when an existing file was replaced (only
    with ``force``), else None. Raises :class:`WriterError`.
    """
    try:
        dir_fd = provider_token.open_app_dir(home, create=True)
    except TokenError as exc:
        raise WriterError(_TOKEN_ERRORS.get(str(exc), ERR_WRITE)) from None
    if dir_fd is None:  # pragma: no cover - create=True never returns None
        raise WriterError(ERR_WRITE)
    try:
        st = _target_stat(dir_fd)
        backup = None
        if st is not None:
            if not _safe_target(st):
                raise WriterError(ERR_TARGET)
            if not force:
                raise WriterError(ERR_EXISTS)
            backup = _backup(dir_fd, (now or _utc_now)())
        try:
            provider_token.write_atomic(dir_fd, CONFIG_FILE, data)
        except TokenError:
            raise WriterError(ERR_WRITE) from None
        return backup
    finally:
        _close(dir_fd)


def _line(stream: IO[str], text: str) -> None:
    try:
        stream.write(text + "\n")
        stream.flush()
    except (OSError, ValueError):
        pass


def _run(
    args: _Args,
    stdin: IO[bytes],
    stdout: IO[bytes],
    stderr: IO[str],
    home: Optional[str],
    now: Optional[Callable[[], datetime]],
) -> int:
    try:
        check_params(args.cloud, args.log_timezone)
        inventory = parse_inventory(read_input(stdin))
        result = build_config(inventory, cloud=args.cloud, log_timezone=args.log_timezone)
        data = render_config(result).encode("utf-8")
        if args.command == "write":
            backup = write_config(data, force=args.force, home=home, now=now)
            lines = [f"config writer: wrote {DISPLAY_PATH} ({len(result.nodes)} nodes)"]
            if backup is not None:
                lines.append(
                    f"config writer: the previous file is kept as ~/.config/ostack-agent/{backup}"
                )
            data = "".join(line + "\n" for line in lines).encode("ascii")
    except (InventoryError, WriterError) as exc:
        _line(stderr, str(exc))
        return 1
    try:
        stdout.write(data)
        stdout.flush()
    except (OSError, ValueError):
        _line(stderr, ERR_OUTPUT)
        return 1
    for warning in result.warnings:
        _line(stderr, f"warning: {warning}")
    return 0


def main(
    argv: Optional[List[str]] = None,
    *,
    stdin: Optional[IO[bytes]] = None,
    stdout: Optional[IO[bytes]] = None,
    stderr: Optional[IO[str]] = None,
    home: Optional[str] = None,
    now: Optional[Callable[[], datetime]] = None,
) -> int:
    """Run ``preview`` or ``write``; returns the exit code (0, 1 or 2)."""
    err = stderr if stderr is not None else sys.stderr
    args = parse_args(list(sys.argv[1:] if argv is None else argv))
    if args is None:
        _line(err, ERR_USAGE)
        return 2
    try:
        return _run(
            args,
            stdin if stdin is not None else sys.stdin.buffer,
            stdout if stdout is not None else sys.stdout.buffer,
            err,
            home,
            now,
        )
    except Exception:  # noqa: BLE001 - never a traceback that could echo a value
        _line(err, ERR_UNEXPECTED)
        return 1


if __name__ == "__main__":
    sys.exit(main())
