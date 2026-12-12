"""Preview or write ``~/.ssh/known_hosts`` and the managed ``~/.ssh/config`` block.

Run as the agent user, never as a console script::

    venv/bin/python -I -m ostack_agent.ssh_writer preview
    venv/bin/python -I -m ostack_agent.ssh_writer write
    venv/bin/python -I -m ostack_agent.ssh_writer check

All three read ``<ip-address> ssh-ed25519 <base64>`` lines (the host key of each
node, read from the node itself by the caller) from stdin, at most
:data:`ostack_agent.ssh_trust.MAX_INPUT_BYTES`, strict UTF-8, and merge them
with :mod:`ostack_agent.ssh_trust` into the existing ``known_hosts`` and
``config`` of ``~/.ssh``. The block uses the fixed ``DEFAULT_USER`` and
``DEFAULT_IDENTITY_FILE``; there is no option to change them.

* The home comes from the passwd database (never ``HOME``). ``~/.ssh`` is
  opened with ``O_NOFOLLOW | O_DIRECTORY`` and every later step works relative
  to that descriptor. It must be a directory owned by the effective uid and
  not writable by group or others; ``write`` creates it with mode 0700 when it
  is missing, ``preview`` and ``check`` never create or change anything.
* An existing ``known_hosts`` / ``config`` must be a regular file (not a
  symlink) owned by the effective uid, not writable by group or others and at
  most 4 MiB; otherwise nothing is written.
* ``preview`` prints what ``write`` would do (keys to add, keys present, the
  full managed block, its status, warnings and conflicts). Exit 1 when there
  is a conflict, so a caller stops before asking for confirmation.
* ``write`` refuses every conflict (a different or revoked key, another
  ``Host`` / ``Match`` for a node address): exit 1, no file touched. The
  writer never removes or replaces a key; a human checks it. Without a
  conflict it writes ``known_hosts`` then ``config``, each atomically
  (temporary file ``O_CREAT | O_EXCL | O_NOFOLLOW`` in ``~/.ssh``, fsync,
  ``os.replace``, mode 0600). A file whose content does not change is not
  rewritten; changed old content is first copied to a new
  ``<name>.bak.<UTC YYYYmmddTHHMMSSZ>`` (``O_EXCL | O_NOFOLLOW``, 0600), which
  is removed again when the file itself cannot be replaced.
* ``check`` builds the same plan as ``preview``/``write`` and prints exactly
  one word: ``unchanged`` when the bytes ``write`` would store in both
  ``known_hosts`` and ``config`` equal the current content (``write`` would
  print ``unchanged`` twice and write nothing), otherwise ``differs``
  (including a missing ``~/.ssh`` or file). A conflict is refused like
  ``write`` (exit 1, conflict lines on stderr, no word on stdout). Read only.

Exit codes: 0 success, 1 error (fixed lines on stderr), 2 usage error (one
fixed line that never echoes an argument). Input values are never echoed;
only validated IP addresses and line numbers appear in the output. This
module reads no environment variable, runs no process, opens no socket and
must never be imported by a read tool module.
"""

import os
import stat
import sys
from datetime import datetime, timezone
from typing import IO, Callable, List, NamedTuple, Optional, Tuple

from ostack_agent import provider_token
from ostack_agent.ssh_trust import (
    DEFAULT_IDENTITY_FILE,
    DEFAULT_USER,
    MAX_EXISTING_BYTES,
    MAX_INPUT_BYTES,
    REASON_DIFFERENT_KEY,
    REASON_HOST,
    REASON_MATCH,
    REASON_REVOKED,
    Conflict,
    KnownHostsMerge,
    SshConfigMerge,
    SshTrustError,
    merge_known_hosts,
    merge_ssh_config,
    parse_host_keys,
    render_ssh_config_block,
)

SSH_DIR = ".ssh"
KNOWN_HOSTS = "known_hosts"
CONFIG = "config"
BACKUP_INFIX = ".bak."
DIR_MODE = 0o700
FILE_MODE = 0o600

USAGE = "usage: python -I -m ostack_agent.ssh_writer preview|write|check (host keys on stdin)"
ERR_USAGE = f"ssh writer: invalid arguments; {USAGE}"
ERR_INPUT = "ssh writer: cannot read the host keys from stdin"
ERR_TOO_BIG = "ssh writer: host key input is larger than 1 MiB"
ERR_ENCODING = "ssh writer: host key input is not UTF-8 text"
ERR_NO_KEYS = (
    "ssh writer: no host key in the input; expected '<address> ssh-ed25519 <base64>' lines"
)
ERR_HOME = "ssh writer: cannot find the home directory of this user"
ERR_SSH_DIR = (
    "ssh writer: ~/.ssh must be a directory owned by this user, "
    "not a symlink and not writable by group or others; nothing written"
)
ERR_CREATE_DIR = "ssh writer: cannot create ~/.ssh; nothing written"
ERR_FILE = {
    KNOWN_HOSTS: (
        "ssh writer: ~/.ssh/known_hosts is a symlink, not a regular file, not owned by "
        "this user, writable by group or others, unreadable or larger than 4 MiB; "
        "nothing written"
    ),
    CONFIG: (
        "ssh writer: ~/.ssh/config is a symlink, not a regular file, not owned by "
        "this user, writable by group or others, unreadable or larger than 4 MiB; "
        "nothing written"
    ),
}
ERR_CONFLICT = (
    "ssh writer: conflicts found; nothing written "
    "(the writer never removes or replaces a host key or a Host entry)"
)
ERR_WRITE_FIRST = {
    KNOWN_HOSTS: "ssh writer: cannot write ~/.ssh/known_hosts; no file was changed",
    CONFIG: "ssh writer: cannot write ~/.ssh/config; no file was changed",
}
ERR_PARTIAL = (
    "ssh writer: ~/.ssh/known_hosts was already updated, but ~/.ssh/config could not "
    "be written; fix the cause and run write again"
)
ERR_OUTPUT = "ssh writer: cannot write to stdout"
ERR_UNEXPECTED = "ssh writer: unexpected error"

HINT_KNOWN_HOSTS = (
    "hint: check a known_hosts conflict by hand (verify the key on the node, then for "
    "example ssh-keygen -R <address>); the writer never removes or replaces a key"
)
HINT_CONFIG = (
    "hint: remove or change the other Host/Match entry for the node address by hand; "
    "the writer never edits text outside its managed block"
)

_REASONS = {
    REASON_DIFFERENT_KEY: "has a different ssh-ed25519 key",
    REASON_REVOKED: "has this key marked @revoked",
    REASON_HOST: "is matched by another Host entry",
    REASON_MATCH: "is matched by a Match host entry",
}
_BLOCK_STATUS = {"appended": "new", "replaced": "replaced", "unchanged": "unchanged"}
_DISPLAY = {KNOWN_HOSTS: "~/.ssh/known_hosts", CONFIG: "~/.ssh/config"}
COMMANDS = ("preview", "write", "check")
CHECK_UNCHANGED = "unchanged"
CHECK_DIFFERS = "differs"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_HOME_FLAGS = os.O_RDONLY | _DIRECTORY | _CLOEXEC
_DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC
_READ_FLAGS = (
    os.O_RDONLY | _NOFOLLOW | _CLOEXEC | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
)
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC


class WriterError(Exception):
    """Failed; the message is one fixed ``ERR_*`` string."""


class _Plan(NamedTuple):
    known_hosts: KnownHostsMerge
    config: SshConfigMerge
    block: str
    old_known_hosts: Optional[bytes]
    old_config: Optional[bytes]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_args(argv: List[str]) -> Optional[str]:
    """``"preview"``, ``"write"`` or ``"check"``, or None for any usage error."""
    if len(argv) == 1 and argv[0] in COMMANDS:
        return argv[0]
    return None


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


def backup_name(name: str, now: datetime) -> str:
    """``<name>.bak.<UTC YYYYmmddTHHMMSSZ>`` for ``now``."""
    return name + BACKUP_INFIX + now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------
# directories and files
# --------------------------------------------------------------------------


def _close(fd: Optional[int]) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _home(home: Optional[str]) -> str:
    if home is None:
        try:
            home = provider_token.passwd_home()
        except (KeyError, OSError):
            raise WriterError(ERR_HOME) from None
    if not isinstance(home, str) or not os.path.isabs(home) or "\x00" in home:
        raise WriterError(ERR_HOME)
    return home


def _open_home(home: Optional[str]) -> int:
    try:
        return os.open(_home(home), _HOME_FLAGS)
    except OSError:
        raise WriterError(ERR_HOME) from None


def _check_ssh_dir(fd: int) -> None:
    try:
        st = os.fstat(fd)
    except OSError:
        raise WriterError(ERR_SSH_DIR) from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise WriterError(ERR_SSH_DIR)


def _open_ssh_dir(home_fd: int) -> Optional[int]:
    """Verified descriptor of ``~/.ssh``, or None when it does not exist."""
    try:
        fd = os.open(SSH_DIR, _DIR_FLAGS, dir_fd=home_fd)
    except FileNotFoundError:
        return None
    except OSError:  # ELOOP (symlink), ENOTDIR (not a directory), EACCES
        raise WriterError(ERR_SSH_DIR) from None
    try:
        _check_ssh_dir(fd)
    except WriterError:
        _close(fd)
        raise
    return fd


def _create_ssh_dir(home_fd: int) -> int:
    """Create ``~/.ssh`` with mode 0700 and return its verified descriptor."""
    try:
        os.mkdir(SSH_DIR, DIR_MODE, dir_fd=home_fd)
    except FileExistsError:
        pass  # appeared meanwhile: opened and checked like an existing one
    except OSError:
        raise WriterError(ERR_CREATE_DIR) from None
    fd = _open_ssh_dir(home_fd)
    if fd is None:
        raise WriterError(ERR_CREATE_DIR)
    return fd


def _read_existing(dir_fd: Optional[int], name: str) -> Optional[bytes]:
    """Content of ``name`` in ``~/.ssh``, None when it does not exist."""
    if dir_fd is None:
        return None
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:  # ELOOP (symlink), EACCES, ...
        raise WriterError(ERR_FILE[name]) from None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or st.st_mode & 0o022
            or st.st_size > MAX_EXISTING_BYTES
        ):
            raise WriterError(ERR_FILE[name])
        chunks = []
        size = 0
        while size <= MAX_EXISTING_BYTES:
            chunk = os.read(fd, MAX_EXISTING_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        raise WriterError(ERR_FILE[name]) from None
    finally:
        _close(fd)
    if size > MAX_EXISTING_BYTES:
        raise WriterError(ERR_FILE[name])
    return b"".join(chunks)


def _text(data: Optional[bytes]) -> str:
    # surrogateescape keeps any byte of the old file and gives it back unchanged.
    return "" if data is None else data.decode("utf-8", "surrogateescape")


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _create_file(dir_fd: int, name: str, data: bytes) -> None:
    """Create the new file ``name`` (must not exist) with ``data``, mode 0600.

    Raises ``OSError``; a partly written file is removed again.
    """
    fd = os.open(name, _CREATE_FLAGS, FILE_MODE, dir_fd=dir_fd)
    done = False
    try:
        try:
            os.fchmod(fd, FILE_MODE)  # exactly 0600, whatever the umask
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        done = True
    finally:
        if not done:
            try:
                os.unlink(name, dir_fd=dir_fd)
            except OSError:
                pass


def _write_atomic(dir_fd: int, name: str, data: bytes) -> None:
    """Replace ``name`` in ``dir_fd`` atomically with ``data`` (mode 0600)."""
    tmp = f".{name}.tmp.{os.urandom(8).hex()}"
    _create_file(dir_fd, tmp, data)
    try:
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    try:
        os.fsync(dir_fd)
    except OSError:
        pass  # the file is in place; a directory fsync is best effort


def _store(
    dir_fd: int, name: str, old: Optional[bytes], new: bytes, now: datetime
) -> Optional[str]:
    """Back up ``old`` (when present) and write ``new``; returns the backup name."""
    backup = None
    if old is not None:
        backup = backup_name(name, now)
        _create_file(dir_fd, backup, old)
    try:
        _write_atomic(dir_fd, name, new)
    except OSError:
        if backup is not None:
            # The target is unchanged, so its backup copy is not needed.
            try:
                os.unlink(backup, dir_fd=dir_fd)
            except OSError:
                pass
        raise
    return backup


# --------------------------------------------------------------------------
# plan and output
# --------------------------------------------------------------------------


def _plan(raw: bytes, dir_fd: Optional[int]) -> _Plan:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise WriterError(ERR_ENCODING) from None
    keys = parse_host_keys(text)
    if not keys:
        raise WriterError(ERR_NO_KEYS)
    block = render_ssh_config_block(
        [key.address for key in keys], user=DEFAULT_USER, identity_file=DEFAULT_IDENTITY_FILE
    )
    old_known_hosts = _read_existing(dir_fd, KNOWN_HOSTS)
    old_config = _read_existing(dir_fd, CONFIG)
    known_hosts = merge_known_hosts(_text(old_known_hosts), keys)
    config = merge_ssh_config(_text(old_config), block)
    return _Plan(known_hosts, config, block, old_known_hosts, old_config)


def _planned_files(plan: _Plan) -> List[Tuple[str, Optional[bytes], bytes]]:
    """``(name, old bytes or None, new bytes)`` of both files, in write order."""
    return [
        (KNOWN_HOSTS, plan.old_known_hosts, _bytes(plan.known_hosts.text)),
        (CONFIG, plan.old_config, _bytes(plan.config.text)),
    ]


def _check_word(plan: _Plan) -> str:
    """``unchanged`` when ``write`` would leave both files as they are."""
    if all(old == new for _, old, new in _planned_files(plan)):
        return CHECK_UNCHANGED
    return CHECK_DIFFERS


def _conflict_lines(plan: _Plan) -> List[str]:
    lines = []
    for name, conflicts in (
        (KNOWN_HOSTS, plan.known_hosts.conflicts),
        (CONFIG, plan.config.conflicts),
    ):
        for item in conflicts:
            lines.append(_conflict_line(name, item))
    if plan.known_hosts.conflicts:
        lines.append(HINT_KNOWN_HOSTS)
    if plan.config.conflicts:
        lines.append(HINT_CONFIG)
    return lines


def _conflict_line(name: str, item: Conflict) -> str:
    # item.address is a validated, normalized IP address of the input.
    reason = _REASONS.get(item.reason, "conflicts")
    return f"conflict: {_DISPLAY[name]} line {item.line}: {item.address} {reason}"


def _warning_lines(plan: _Plan) -> List[str]:
    return [f"warning: {_DISPLAY[CONFIG]} {warning}" for warning in plan.config.warnings]


def _preview_text(plan: _Plan) -> str:
    kh = plan.known_hosts
    lines = [
        "ssh writer: preview, nothing written",
        f"{_DISPLAY[KNOWN_HOSTS]}: {len(kh.added)} key(s) to add, "
        f"{len(kh.unchanged)} already present, {len(kh.conflicts)} conflict(s)",
    ]
    lines += [f"  add {address}" for address in kh.added]
    lines += [f"  present {address}" for address in kh.unchanged]
    lines.append(
        f"{_DISPLAY[CONFIG]}: managed block {_BLOCK_STATUS.get(plan.config.action, 'unknown')}"
    )
    lines += plan.block.rstrip("\n").split("\n")
    lines += _warning_lines(plan)
    lines += _conflict_lines(plan)
    return "".join(line + "\n" for line in lines)


def _silence(stream: object) -> None:
    """Point the descriptor of ``stream`` at /dev/null after a failed write.

    Otherwise the flush at interpreter exit fails again, Python prints an
    "Exception ignored" message and the exit status becomes 120.
    """
    try:
        fd = stream.fileno()  # type: ignore[attr-defined]
    except (OSError, ValueError, AttributeError):
        return  # not a real file (for example captured output)
    try:
        devnull = os.open(os.devnull, os.O_WRONLY | _CLOEXEC)
    except OSError:
        return
    try:
        os.dup2(devnull, fd)
    except OSError:
        pass
    finally:
        os.close(devnull)


def _err(stream: IO[str], lines: List[str]) -> None:
    try:
        stream.write("".join(line + "\n" for line in lines))
        stream.flush()
    except (OSError, ValueError):
        _silence(stream)


def _out(stdout: IO[bytes], stderr: IO[str], text: str) -> bool:
    try:
        stdout.write(text.encode("ascii", "replace"))
        stdout.flush()
    except (OSError, ValueError):
        _silence(stdout)
        _err(stderr, [ERR_OUTPUT])
        return False
    return True


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


def _write(plan: _Plan, home_fd: int, dir_fd: Optional[int], now: datetime) -> List[str]:
    """Write both files; returns the confirmation lines."""
    if dir_fd is None:
        dir_fd = _create_ssh_dir(home_fd)
        own_fd = True
    else:
        own_fd = False
    try:
        lines = []
        updated_first = False
        for name, old, new in _planned_files(plan):
            if old == new:
                lines.append(f"ssh writer: unchanged {_DISPLAY[name]}")
                continue
            try:
                backup = _store(dir_fd, name, old, new, now)
            except OSError:
                raise WriterError(ERR_PARTIAL if updated_first else ERR_WRITE_FIRST[name]) from None
            if name == KNOWN_HOSTS:
                updated_first = True
                detail = f"{len(plan.known_hosts.added)} key(s) added"
            else:
                detail = f"managed block {_BLOCK_STATUS.get(plan.config.action, 'unknown')}"
            lines.append(f"ssh writer: updated {_DISPLAY[name]} ({detail})")
            if backup is not None:
                lines.append(f"ssh writer: the previous file is kept as ~/.ssh/{backup}")
        return lines
    finally:
        if own_fd:
            _close(dir_fd)


def _run(
    command: str,
    stdin: IO[bytes],
    stdout: IO[bytes],
    stderr: IO[str],
    home: Optional[str],
    now: Callable[[], datetime],
) -> int:
    home_fd = dir_fd = None
    try:
        raw = read_input(stdin)
        home_fd = _open_home(home)
        dir_fd = _open_ssh_dir(home_fd)
        plan = _plan(raw, dir_fd)
        conflicts = _conflict_lines(plan)
        if command == "preview":
            if not _out(stdout, stderr, _preview_text(plan)):
                return 1
            return 1 if conflicts else 0
        if conflicts:
            _err(stderr, _warning_lines(plan) + conflicts + [ERR_CONFLICT])
            return 1
        if command == "check":
            # Read only; the warnings are shown by the preview that follows a
            # "differs", and were shown by the write that made "unchanged".
            return 0 if _out(stdout, stderr, _check_word(plan) + "\n") else 1
        lines = _write(plan, home_fd, dir_fd, now())
    except WriterError as exc:
        _err(stderr, [str(exc)])
        return 1
    except SshTrustError as exc:
        # ssh_trust messages are fixed texts (at most a line number).
        _err(stderr, [f"ssh writer: {exc}"])
        return 1
    finally:
        _close(dir_fd)
        _close(home_fd)
    if not _out(stdout, stderr, "".join(line + "\n" for line in lines)):
        return 1
    _err(stderr, _warning_lines(plan))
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
    """Run ``preview``, ``write`` or ``check``; returns the exit code (0, 1 or 2)."""
    err = stderr if stderr is not None else sys.stderr
    command = parse_args(list(sys.argv[1:] if argv is None else argv))
    if command is None:
        _err(err, [ERR_USAGE])
        return 2
    try:
        return _run(
            command,
            stdin if stdin is not None else sys.stdin.buffer,
            stdout if stdout is not None else sys.stdout.buffer,
            err,
            home,
            now or _utc_now,
        )
    except Exception:  # noqa: BLE001 - never a traceback that could echo a value
        _err(err, [ERR_UNEXPECTED])
        return 1


if __name__ == "__main__":
    sys.exit(main())
