"""Store of the agent provider login token (``ostack-agent login``/``logout``).

The token (made by ``claude setup-token`` and pasted by the operator) lives
in one fixed file, ``<home>/.config/ostack-agent/provider-token``. ``home``
comes from the passwd database for the effective uid, never from ``HOME`` or
``XDG_CONFIG_HOME``, so the environment cannot move the file; tests inject
``home`` (or replace :func:`passwd_home`).

Safety rules:

* A token is validated before anything is created: 20..1024 characters of
  ``[A-Za-z0-9._~+/=-]`` (no space, newline or control character).
* ``~/.config`` and ``~/.config/ostack-agent`` are created with mode
  ``0o700`` when missing. ``~/.config/ostack-agent`` must be a real
  directory (not a symlink) owned by the effective uid and not writable by
  group or others; otherwise nothing is written.
* The directory is opened once (``O_NOFOLLOW``) and every later step works
  relative to that verified descriptor.
* Writing is atomic: ``tempfile.mkstemp`` (mode ``0o600``) in the same
  directory, write, ``fsync``, ``os.replace`` onto ``provider-token``. The
  temporary file is removed on every failure. A ``provider-token`` that is
  a symlink (or not a regular file) is refused and left as it is.
* Reading opens with ``O_NOFOLLOW | O_NONBLOCK`` and accepts only a regular
  file owned by the effective uid, without group/other bits, of at most
  :data:`MAX_FILE_BYTES` bytes whose content is a valid token.

Every error is a :class:`TokenError` with one of the fixed ``ERR_*``
messages; a message never contains the token, the file content or a full
path. This module uses the standard library only, runs no process and must
never be imported by a read tool module.
"""

import os
import pwd
import re
import stat
import tempfile
from typing import Callable, Optional

CONFIG_DIR = ".config"
APP_DIR = "ostack-agent"
TOKEN_FILE = "provider-token"  # noqa: S105  # nosec B105  # a file name, not a secret
DISPLAY_PATH = "~/.config/ostack-agent/provider-token"

MIN_TOKEN_CHARS = 20
MAX_TOKEN_CHARS = 1024
MAX_FILE_BYTES = 4096
DIR_MODE = 0o700
FILE_MODE = 0o600

ERR_INVALID = (
    "provider token: invalid token (expected 20-1024 characters of A-Z a-z 0-9 . _ ~ + / = -)"
)
ERR_HOME = "provider token: cannot find the home directory of this user"
ERR_DIR = (
    "provider token: ~/.config/ostack-agent must be a directory owned by this user, "
    "not a symlink and not writable by group or others"
)
ERR_TARGET = f"provider token: {DISPLAY_PATH} is a symlink or not a regular file"
ERR_WRITE = f"provider token: cannot write {DISPLAY_PATH}"
ERR_READ = (
    f"provider token: {DISPLAY_PATH} must be a regular file owned by this user, "
    "mode 0600, holding one valid token"
)
ERR_REMOVE = f"provider token: cannot remove {DISPLAY_PATH}"

_TOKEN_RE = re.compile(rf"[A-Za-z0-9._~+/=-]{{{MIN_TOKEN_CHARS},{MAX_TOKEN_CHARS}}}")

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _CLOEXEC
_READ_FLAGS = (
    os.O_RDONLY | _NOFOLLOW | _CLOEXEC | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
)


class TokenError(Exception):
    """A token operation failed; the message is one of the fixed ``ERR_*`` strings."""


def _passwd_home() -> str:
    return pwd.getpwuid(os.geteuid()).pw_dir


# Looked up at call time, so tests can replace it.
passwd_home: Callable[[], str] = _passwd_home


def _home(home: Optional[str]) -> str:
    if home is None:
        try:
            home = passwd_home()
        except (KeyError, OSError):
            raise TokenError(ERR_HOME) from None
    try:
        home = os.fspath(home)
    except TypeError:
        raise TokenError(ERR_HOME) from None
    if not isinstance(home, str) or not os.path.isabs(home) or "\x00" in home:
        raise TokenError(ERR_HOME)
    return home


def token_path(home: Optional[str] = None) -> str:
    """The fixed token path below ``home`` (default: passwd home of the euid)."""
    return os.path.join(_home(home), CONFIG_DIR, APP_DIR, TOKEN_FILE)


def valid_token(token: object) -> bool:
    """True when ``token`` is a string of the allowed form."""
    return isinstance(token, str) and _TOKEN_RE.fullmatch(token) is not None


def _close(fd: Optional[int]) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _open_home(home: str) -> int:
    try:
        return os.open(home, _DIR_FLAGS)
    except OSError:
        raise TokenError(ERR_HOME) from None


def _check_app_dir(fd: int) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        raise TokenError(ERR_DIR)


def _open_config_dir(home_fd: int, create: bool) -> Optional[int]:
    """``~/.config`` (an existing symlink to a directory is followed)."""
    created = False
    if create:
        try:
            os.mkdir(CONFIG_DIR, DIR_MODE, dir_fd=home_fd)
            created = True
        except FileExistsError:
            pass
        except OSError:
            raise TokenError(ERR_WRITE) from None
    try:
        fd = os.open(CONFIG_DIR, _DIR_FLAGS, dir_fd=home_fd)
    except FileNotFoundError:
        if create:
            raise TokenError(ERR_WRITE) from None
        return None
    except OSError:
        raise TokenError(ERR_DIR) from None
    if created:
        try:
            os.fchmod(fd, DIR_MODE)  # exactly 0700, whatever the umask
        except OSError:
            _close(fd)
            raise TokenError(ERR_WRITE) from None
    return fd


def _open_app_dir(config_fd: int, create: bool) -> Optional[int]:
    """``~/.config/ostack-agent``: never a symlink, checked with ``fstat``."""
    created = False
    if create:
        try:
            os.mkdir(APP_DIR, DIR_MODE, dir_fd=config_fd)
            created = True
        except FileExistsError:
            pass
        except OSError:
            raise TokenError(ERR_WRITE) from None
    try:
        fd = os.open(APP_DIR, _DIR_FLAGS | _NOFOLLOW, dir_fd=config_fd)
    except FileNotFoundError:
        if create:
            raise TokenError(ERR_WRITE) from None
        return None
    except OSError:  # ELOOP (symlink), ENOTDIR (not a directory), EACCES
        raise TokenError(ERR_DIR) from None
    try:
        if created:
            os.fchmod(fd, DIR_MODE)
        _check_app_dir(fd)
    except TokenError:
        _close(fd)
        raise
    except OSError:
        _close(fd)
        raise TokenError(ERR_DIR) from None
    return fd


def _app_dir(home: str, create: bool) -> Optional[int]:
    """Descriptor of the verified ``~/.config/ostack-agent``, or None when missing."""
    home_fd = _open_home(home)
    try:
        config_fd = _open_config_dir(home_fd, create)
    finally:
        _close(home_fd)
    if config_fd is None:
        return None
    try:
        return _open_app_dir(config_fd, create)
    finally:
        _close(config_fd)


def _check_target(dir_fd: int) -> None:
    """Refuse a ``provider-token`` that exists but is not a regular file."""
    try:
        st = os.stat(TOKEN_FILE, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        raise TokenError(ERR_WRITE) from None
    if not stat.S_ISREG(st.st_mode):
        raise TokenError(ERR_TARGET)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def save_token(token: str, home: Optional[str] = None) -> None:
    """Validate ``token`` and store it atomically as ``token + "\\n"`` (mode 0600).

    Raises :class:`TokenError` (nothing created) for an invalid token, and
    :class:`TokenError` for an unsafe directory, a symlinked target or any
    write error; the temporary file never stays behind.
    """
    if not valid_token(token):
        raise TokenError(ERR_INVALID)
    data = (token + "\n").encode("ascii")
    dir_fd = _app_dir(_home(home), create=True)
    if dir_fd is None:  # pragma: no cover - create=True never returns None
        raise TokenError(ERR_WRITE)
    try:
        _check_target(dir_fd)
        write_atomic(dir_fd, TOKEN_FILE, data)
    finally:
        _close(dir_fd)


def open_app_dir(home: Optional[str] = None, create: bool = False) -> Optional[int]:
    """Descriptor of the verified ``~/.config/ostack-agent`` (None when missing).

    Shared with the config.yaml writer so both writers apply the same directory
    rules. The caller closes the descriptor. Raises :class:`TokenError`
    (``ERR_HOME``, ``ERR_DIR`` or ``ERR_WRITE``).
    """
    return _app_dir(_home(home), create)


def write_atomic(dir_fd: int, name: str, data: bytes) -> None:
    """Atomically replace ``name`` in ``dir_fd`` with ``data`` (mode 0600).

    ``tempfile.mkstemp`` in the same directory, write, ``fsync``,
    ``os.replace``; the temporary file never stays behind. Raises
    :class:`TokenError` (``ERR_WRITE``).
    """
    dir_path = f"/proc/self/fd/{dir_fd}"
    if not os.path.isdir(dir_path):
        # Without /proc the verified descriptor cannot name the directory.
        raise TokenError(ERR_WRITE)
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=f".{name}.", dir=dir_path)
    except OSError:
        raise TokenError(ERR_WRITE) from None
    tmp_name = os.path.basename(tmp_path)
    done = False
    try:
        try:
            os.fchmod(fd, FILE_MODE)
            _write_all(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        done = True
        try:
            os.fsync(dir_fd)
        except OSError:
            pass  # the file is in place; a directory fsync is best effort
    except OSError:
        raise TokenError(ERR_WRITE) from None
    finally:
        if not done:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass


def _read_token(dir_fd: int) -> Optional[str]:
    try:
        fd = os.open(TOKEN_FILE, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:  # ELOOP (symlink), EACCES, ...
        raise TokenError(ERR_READ) from None
    try:
        st = os.fstat(fd)
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.geteuid()
            or st.st_mode & 0o077
            or st.st_size > MAX_FILE_BYTES
        ):
            raise TokenError(ERR_READ)
        chunks = []
        size = 0
        while size <= MAX_FILE_BYTES:
            chunk = os.read(fd, MAX_FILE_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        raise TokenError(ERR_READ) from None
    finally:
        _close(fd)
    raw = b"".join(chunks)
    if len(raw) > MAX_FILE_BYTES:
        raise TokenError(ERR_READ)
    if raw.endswith(b"\n"):
        raw = raw[:-1]
    try:
        token = raw.decode("ascii")
    except UnicodeDecodeError:
        raise TokenError(ERR_READ) from None
    if not valid_token(token):
        raise TokenError(ERR_READ)
    return token


def load_token(home: Optional[str] = None) -> Optional[str]:
    """The stored token, None when there is none, else :class:`TokenError`.

    Never raises any other exception.
    """
    try:
        dir_fd = _app_dir(_home(home), create=False)
        if dir_fd is None:
            return None
        try:
            return _read_token(dir_fd)
        finally:
            _close(dir_fd)
    except TokenError:
        raise
    except Exception:  # noqa: BLE001 - the contract is TokenError or a value
        raise TokenError(ERR_READ) from None


def remove_token(home: Optional[str] = None) -> bool:
    """Remove the token file; True when something was removed, False when none.

    A ``provider-token`` symlink is only unlinked; its target is untouched.
    """
    try:
        home_fd = _open_home(_home(home))
        try:
            config_fd = _open_config_dir(home_fd, create=False)
        finally:
            _close(home_fd)
        if config_fd is None:
            return False
        try:
            dir_fd = os.open(APP_DIR, _DIR_FLAGS | _NOFOLLOW, dir_fd=config_fd)
        except FileNotFoundError:
            return False
        except OSError:
            raise TokenError(ERR_DIR) from None
        finally:
            _close(config_fd)
        try:
            os.unlink(TOKEN_FILE, dir_fd=dir_fd)
        except FileNotFoundError:
            return False
        except OSError:
            raise TokenError(ERR_REMOVE) from None
        finally:
            _close(dir_fd)
    except TokenError:
        raise
    except Exception:  # noqa: BLE001 - the contract is TokenError or a value
        raise TokenError(ERR_REMOVE) from None
    return True
