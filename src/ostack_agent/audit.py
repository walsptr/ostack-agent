"""Append-only audit log of the agent sessions (M5.4 item 1a).

One JSON line per event in one fixed file,
``<home>/.local/state/ostack-agent/audit.jsonl``. ``home`` comes from the
passwd database for the effective uid (``provider_token.passwd_home``), never
from ``HOME`` or ``XDG_STATE_HOME``; tests inject ``home``.

Two events exist:

* ``question``: ``ts``, ``event``, ``session``, ``operator``, ``sudo_user``,
  ``runtime_user``, ``provider``, ``model``, ``question``.
* ``tool``: ``ts``, ``event``, ``session``, ``operator``, ``sudo_user``,
  ``runtime_user``, ``argv``, ``exit``, ``duration_ms``.

There is never a field for tool output. ``question`` and every ``argv``
element go through :func:`redact.redact_text` first (an argv element that
follows a sensitive option such as ``--os-password`` is replaced as a
whole), then are cut (:data:`MAX_QUESTION_CHARS`, :data:`MAX_ARGV_ITEMS` x
:data:`MAX_ARG_CHARS`, with :data:`TRUNCATED` markers). One record is at most
:data:`MAX_RECORD_BYTES` bytes and is written with exactly one ``os.write``.

Identity: ``operator`` is the kernel login uid (``/proc/self/loginuid``,
unset ``4294967295`` -> ``null``) mapped to its passwd name (``uid:<n>``
without an entry); ``sudo_user`` is ``SUDO_USER`` only when it is a strict
user name (else ``null``); ``runtime_user`` is the effective uid's name.

File safety: ``.local`` and ``.local/state`` are created ``0o700`` when
missing (existing ones are left as they are); ``ostack-agent`` is created
``0o700``, opened with ``O_NOFOLLOW`` and must be a directory owned by the
euid without group/other write bits. Every later step works relative to that
descriptor. ``audit.jsonl`` is opened ``O_WRONLY|O_APPEND|O_CREAT|O_NOFOLLOW|
O_CLOEXEC`` (plus ``O_NONBLOCK``/``O_NOCTTY``), set to ``0o600`` when created
and must be a regular file owned by the euid without group/other bits. When
the file plus the new record would exceed ``max_bytes`` (default
:data:`MAX_BYTES`), it rotates to ``.1``/``.2``/``.3`` (the oldest dropped).
Writers in parallel sessions serialize on an ``flock`` of the directory.

Every failure is an :class:`AuditError` with one of the fixed ``ERR_*``
messages (never a path, value or traceback). Standard library plus
``redact`` and ``provider_token`` only; no process; must never be imported
by a read tool module.

:class:`AuditSession` binds one log to one random session id
(:func:`new_session_id`) and one provider name; the agent application makes one per
``ask`` process and per line chat (openai-compat, M5.4 item 1b).
"""

import datetime
import fcntl
import json
import os
import pwd
import re
import secrets
import stat
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from ostack_agent import provider_token
from ostack_agent.redact import REDACTED, redact_text

LOCAL_DIR = ".local"
STATE_DIR = "state"
APP_DIR = "ostack-agent"
LOG_FILE = "audit.jsonl"
DISPLAY_PATH = "~/.local/state/ostack-agent/audit.jsonl"

MAX_BYTES = 5 * 1024 * 1024
BACKUPS = 3
MAX_RECORD_BYTES = 8 * 1024
MAX_QUESTION_CHARS = 2000
MAX_ARGV_ITEMS = 32
MAX_ARG_CHARS = 200
MAX_LABEL_CHARS = 128
TRUNCATED = "...[truncated]"
DIR_MODE = 0o700
FILE_MODE = 0o600

# ``exit`` is a 32-bit signed value; anything outside is recorded as null.
EXIT_MIN = -(2**31)
EXIT_MAX = 2**31 - 1
SESSION_ID_BYTES = 8

UNSET_LOGINUID = 4294967295
LOGINUID_PATH = "/proc/self/loginuid"
_LOGINUID_MAX_READ = 32

ERR_HOME = "audit: cannot find the home directory of this user"
ERR_DIR = (
    "audit: ~/.local/state/ostack-agent must be a directory owned by this user, "
    "not a symlink and not writable by group or others"
)
ERR_FILE = (
    f"audit: {DISPLAY_PATH} must be a regular file owned by this user, "
    "not a symlink, without group or other permissions"
)
ERR_WRITE = f"audit: cannot write {DISPLAY_PATH}"
ERR_ROTATE = f"audit: cannot rotate {DISPLAY_PATH}"

QUESTION_KEYS = (
    "ts",
    "event",
    "session",
    "operator",
    "sudo_user",
    "runtime_user",
    "provider",
    "model",
    "question",
)
TOOL_KEYS = (
    "ts",
    "event",
    "session",
    "operator",
    "sudo_user",
    "runtime_user",
    "argv",
    "exit",
    "duration_ms",
)

# Strict user name (shadow-utils default NAME_REGEX, optional trailing ``$``).
_USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}\$?")
_DIGITS_RE = re.compile(r"[0-9]{1,10}")
_PROBE = "x0"

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_DIR_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _CLOEXEC
_LOG_FLAGS = (
    os.O_WRONLY
    | os.O_APPEND
    | os.O_CREAT
    | _NOFOLLOW
    | _CLOEXEC
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_NOCTTY", 0)
)


class AuditError(Exception):
    """An audit write failed; the message is one of the fixed ``ERR_*`` strings."""


# --------------------------------------------------------------------------
# identity
# --------------------------------------------------------------------------


def read_loginuid() -> Optional[str]:
    """Raw content of ``/proc/self/loginuid`` (None when it cannot be read)."""
    try:
        fd = os.open(LOGINUID_PATH, os.O_RDONLY | _CLOEXEC)
    except OSError:
        return None
    try:
        raw = os.read(fd, _LOGINUID_MAX_READ)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        return raw.decode("ascii")
    except UnicodeDecodeError:
        return None


def parse_loginuid(raw: Optional[str]) -> Optional[int]:
    """The login uid, or None when unset (``4294967295``), missing or invalid."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if _DIGITS_RE.fullmatch(text) is None:
        return None
    uid = int(text)
    if uid >= UNSET_LOGINUID:
        return None
    return uid


def valid_user_name(name: object) -> bool:
    """True when ``name`` is a strict user name."""
    return isinstance(name, str) and _USER_RE.fullmatch(name) is not None


def passwd_name(uid: int) -> Optional[str]:
    """The passwd name of ``uid`` (None without an entry)."""
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OverflowError, OSError):
        return None


def user_label(uid: int, lookup: Callable[[int], Optional[str]]) -> str:
    """``uid``'s passwd name when it is a strict user name, else ``uid:<n>``."""
    try:
        name = lookup(uid)
    except Exception:  # noqa: BLE001 - an injected lookup never breaks a record
        name = None
    if valid_user_name(name):
        return str(name)
    return f"uid:{uid}"


# --------------------------------------------------------------------------
# values
# --------------------------------------------------------------------------


def _cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(TRUNCATED):
        return TRUNCATED[:limit]
    return text[: limit - len(TRUNCATED)] + TRUNCATED


def _text(value: object, limit: int) -> Optional[str]:
    """Redacted, cut text; None when ``value`` is not a string."""
    if not isinstance(value, str):
        return None
    return _cut(redact_text(value), limit)


def _follows_secret_option(previous: str) -> bool:
    """True when ``previous`` as an option would redact the next argv element."""
    probe = f"{previous} {_PROBE}"
    return not redact_text(probe).endswith(f" {_PROBE}")


def clean_argv(argv: Sequence[object], arg_chars: int = MAX_ARG_CHARS) -> List[str]:
    """Redacted, cut argv: at most :data:`MAX_ARGV_ITEMS` elements."""
    items = [item if isinstance(item, str) else REDACTED for item in argv]
    out: List[str] = []
    previous: Optional[str] = None
    for item in items:
        if previous is not None and _follows_secret_option(previous):
            cleaned = REDACTED
        else:
            cleaned = redact_text(item)
        out.append(_cut(cleaned, arg_chars))
        previous = item
    if len(out) > MAX_ARGV_ITEMS:
        dropped = len(out) - (MAX_ARGV_ITEMS - 1)
        out = out[: MAX_ARGV_ITEMS - 1] + [f"{TRUNCATED} {dropped} more"]
    return out


def _exit_code(value: object) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < EXIT_MIN or value > EXIT_MAX:
        return None
    return value


def _duration_ms(value: object) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value < 0 or value > 10**9:  # NaN, negative, absurd
        return None
    return int(round(value * 1000))


def _timestamp(seconds: float) -> str:
    moment = datetime.datetime.fromtimestamp(seconds, tz=datetime.timezone.utc)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _encode(record: Dict[str, Any]) -> bytes:
    return (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")


# --------------------------------------------------------------------------
# file handling
# --------------------------------------------------------------------------


def _close(fd: Optional[int]) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def _open_parent(parent_fd: int, name: str) -> int:
    """``.local`` / ``.local/state``: created 0700 when missing, never chmod'ed."""
    created = False
    try:
        os.mkdir(name, DIR_MODE, dir_fd=parent_fd)
        created = True
    except FileExistsError:
        pass
    except OSError:
        raise AuditError(ERR_WRITE) from None
    try:
        fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    except OSError:
        raise AuditError(ERR_DIR) from None
    if created:
        try:
            os.fchmod(fd, DIR_MODE)  # exactly 0700, whatever the umask
        except OSError:
            _close(fd)
            raise AuditError(ERR_WRITE) from None
    return fd


def _open_app_dir(state_fd: int) -> int:
    """``ostack-agent``: never a symlink, owned by the euid, no group/other write."""
    created = False
    try:
        os.mkdir(APP_DIR, DIR_MODE, dir_fd=state_fd)
        created = True
    except FileExistsError:
        pass
    except OSError:
        raise AuditError(ERR_WRITE) from None
    try:
        fd = os.open(APP_DIR, _DIR_FLAGS | _NOFOLLOW, dir_fd=state_fd)
    except OSError:  # ELOOP (symlink), ENOTDIR, EACCES
        raise AuditError(ERR_DIR) from None
    try:
        if created:
            os.fchmod(fd, DIR_MODE)
        st = os.fstat(fd)
    except OSError:
        _close(fd)
        raise AuditError(ERR_DIR) from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        _close(fd)
        raise AuditError(ERR_DIR)
    return fd


def _app_dir(home: str) -> int:
    try:
        home_fd = os.open(home, _DIR_FLAGS)
    except OSError:
        raise AuditError(ERR_HOME) from None
    try:
        local_fd = _open_parent(home_fd, LOCAL_DIR)
    finally:
        _close(home_fd)
    try:
        state_fd = _open_parent(local_fd, STATE_DIR)
    finally:
        _close(local_fd)
    try:
        return _open_app_dir(state_fd)
    finally:
        _close(state_fd)


def _open_log(dir_fd: int) -> int:
    """Open (create 0600) ``audit.jsonl`` and verify the open descriptor."""
    created = False
    try:
        fd = os.open(LOG_FILE, _LOG_FLAGS | os.O_EXCL, FILE_MODE, dir_fd=dir_fd)
        created = True
    except FileExistsError:
        try:
            fd = os.open(LOG_FILE, _LOG_FLAGS & ~os.O_CREAT, dir_fd=dir_fd)
        except OSError:  # ELOOP (symlink), ENXIO (FIFO), EACCES, ...
            raise AuditError(ERR_FILE) from None
    except OSError:
        raise AuditError(ERR_WRITE) from None
    try:
        if created:
            os.fchmod(fd, FILE_MODE)  # exactly 0600, whatever the umask
        st = os.fstat(fd)
    except OSError:
        _close(fd)
        raise AuditError(ERR_WRITE) from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        _close(fd)
        raise AuditError(ERR_FILE)
    return fd


def _rotate(dir_fd: int) -> None:
    """``.2``->``.3``, ``.1``->``.2``, log->``.1`` (an existing ``.3`` is replaced)."""
    try:
        for index in range(BACKUPS - 1, 0, -1):
            try:
                os.rename(
                    f"{LOG_FILE}.{index}",
                    f"{LOG_FILE}.{index + 1}",
                    src_dir_fd=dir_fd,
                    dst_dir_fd=dir_fd,
                )
            except FileNotFoundError:
                pass
        os.rename(LOG_FILE, f"{LOG_FILE}.1", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        raise AuditError(ERR_ROTATE) from None


# --------------------------------------------------------------------------
# the log
# --------------------------------------------------------------------------


class AuditLog:
    """Writer of the audit log; every dependency can be injected for tests.

    ``home`` defaults to the passwd home of the euid, ``clock`` to
    ``time.time``, ``loginuid_reader`` to :func:`read_loginuid`, ``environ``
    to ``os.environ``, ``euid`` to ``os.geteuid`` and ``name_lookup`` to
    :func:`passwd_name`. Identity is resolved once, when the log is made.
    """

    def __init__(
        self,
        home: Optional[str] = None,
        clock: Optional[Callable[[], float]] = None,
        loginuid_reader: Optional[Callable[[], Optional[str]]] = None,
        environ: Optional[Mapping[str, str]] = None,
        euid: Optional[Callable[[], int]] = None,
        name_lookup: Optional[Callable[[int], Optional[str]]] = None,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self._home = home
        self._clock = clock if clock is not None else time.time
        self.max_bytes = max_bytes
        lookup = name_lookup if name_lookup is not None else passwd_name
        reader = loginuid_reader if loginuid_reader is not None else read_loginuid
        env = environ if environ is not None else os.environ
        try:
            raw = reader()
        except Exception:  # noqa: BLE001 - an unreadable loginuid is just unknown
            raw = None
        login = parse_loginuid(raw)
        self.operator: Optional[str] = None if login is None else user_label(login, lookup)
        sudo_user = env.get("SUDO_USER")
        self.sudo_user: Optional[str] = sudo_user if valid_user_name(sudo_user) else None
        try:
            uid = (euid if euid is not None else os.geteuid)()
        except Exception:  # noqa: BLE001
            uid = None
        self.runtime_user: Optional[str] = (
            user_label(uid, lookup) if isinstance(uid, int) and not isinstance(uid, bool) else None
        )

    # -- records -----------------------------------------------------------

    def _base(self, event: str, session_id: object) -> Dict[str, Any]:
        try:
            ts = _timestamp(float(self._clock()))
        except (TypeError, ValueError, OverflowError, OSError):
            ts = None
        return {
            "ts": ts,
            "event": event,
            "session": _text(session_id, MAX_LABEL_CHARS),
            "operator": self.operator,
            "sudo_user": self.sudo_user,
            "runtime_user": self.runtime_user,
        }

    def question_record(
        self, session_id: object, provider: object, model: object, question: object
    ) -> bytes:
        """The encoded ``question`` record (at most :data:`MAX_RECORD_BYTES`)."""
        record = self._base("question", session_id)
        record["provider"] = _text(provider, MAX_LABEL_CHARS)
        record["model"] = _text(model, MAX_LABEL_CHARS)
        redacted = redact_text(question) if isinstance(question, str) else None
        limit = MAX_QUESTION_CHARS
        while True:
            record["question"] = None if redacted is None else _cut(redacted, limit)
            data = _encode(record)
            if len(data) <= MAX_RECORD_BYTES or limit <= len(TRUNCATED):
                break
            limit //= 2
        if len(data) > MAX_RECORD_BYTES:  # pragma: no cover - labels are capped
            raise AuditError(ERR_WRITE)
        return data

    def tool_record(
        self, session_id: object, argv: object, exit_code: object, duration_s: object
    ) -> bytes:
        """The encoded ``tool`` record (at most :data:`MAX_RECORD_BYTES`)."""
        record = self._base("tool", session_id)
        items: Sequence[object] = argv if isinstance(argv, (list, tuple)) else []
        record["argv"] = []
        record["exit"] = _exit_code(exit_code)
        record["duration_ms"] = _duration_ms(duration_s)
        limit = MAX_ARG_CHARS
        while True:
            record["argv"] = clean_argv(items, limit)
            data = _encode(record)
            if len(data) <= MAX_RECORD_BYTES or limit <= len(TRUNCATED):
                break
            limit //= 2
        if len(data) > MAX_RECORD_BYTES:  # pragma: no cover - 32 short items always fit
            raise AuditError(ERR_WRITE)
        return data

    def record_question(
        self, session_id: object, provider: object, model: object, question: object
    ) -> None:
        """Append one ``question`` record. Raises :class:`AuditError` only."""
        self._append(lambda: self.question_record(session_id, provider, model, question))

    def record_tool(
        self, session_id: object, argv: object, exit_code: object, duration_s: object
    ) -> None:
        """Append one ``tool`` record (never the tool output). Raises :class:`AuditError` only."""
        self._append(lambda: self.tool_record(session_id, argv, exit_code, duration_s))

    # -- writing -----------------------------------------------------------

    def _resolve_home(self) -> str:
        home = self._home
        if home is None:
            try:
                home = provider_token.passwd_home()
            except (KeyError, OSError):
                raise AuditError(ERR_HOME) from None
        try:
            home = os.fspath(home)
        except TypeError:
            raise AuditError(ERR_HOME) from None
        if not isinstance(home, str) or not os.path.isabs(home) or "\x00" in home:
            raise AuditError(ERR_HOME)
        return home

    def _append(self, build: Callable[[], bytes]) -> None:
        try:
            data = build()
            dir_fd = _app_dir(self._resolve_home())
            try:
                self._write_locked(dir_fd, data)
            finally:
                _close(dir_fd)
        except AuditError:
            raise
        except Exception:  # noqa: BLE001 - the contract is AuditError only
            raise AuditError(ERR_WRITE) from None

    def _write_locked(self, dir_fd: int, data: bytes) -> None:
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX)
        except OSError:
            raise AuditError(ERR_WRITE) from None
        try:
            fd: Optional[int] = _open_log(dir_fd)
            try:
                size = os.fstat(fd).st_size
                if size > 0 and size + len(data) > self.max_bytes:
                    _close(fd)
                    fd = None
                    _rotate(dir_fd)
                    fd = _open_log(dir_fd)
                written = os.write(fd, data)  # one record, one write
            except OSError:
                raise AuditError(ERR_WRITE) from None
            finally:
                _close(fd)
            if written != len(data):
                raise AuditError(ERR_WRITE)
        finally:
            try:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
            except OSError:
                pass


def new_session_id() -> str:
    """A random session id: :data:`SESSION_ID_BYTES` bytes as lowercase hex."""
    return secrets.token_hex(SESSION_ID_BYTES)


class AuditSession:
    """The audit records of one agent session: one log, one id, one provider.

    The id stays the same for the whole session (``/clear`` and ``/model``
    do not change it). Both methods raise :class:`AuditError` only.
    """

    def __init__(self, log: AuditLog, provider: str, session_id: Optional[str] = None) -> None:
        self.log = log
        self.provider = provider
        self.session_id = session_id if session_id is not None else new_session_id()

    def question(self, model: object, question: object) -> None:
        """Append the ``question`` record of one question sent to the provider."""
        self.log.record_question(self.session_id, self.provider, model, question)

    def tool(self, argv: object, exit_code: object, duration_s: object) -> None:
        """Append the ``tool`` record of one finished tool call (never its output)."""
        self.log.record_tool(self.session_id, argv, exit_code, duration_s)
