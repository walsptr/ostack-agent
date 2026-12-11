"""Append-only audit log of the agent sessions (M5.4 item 1a).

One JSON line per event in one fixed file,
``<home>/.local/state/ostack-agent/audit.jsonl``. ``home`` comes from the
passwd database for the effective uid (``provider_token.passwd_home``), never
from ``HOME`` or ``XDG_STATE_HOME``; tests inject ``home``.

Two events exist:

* ``question``: ``ts``, ``event``, ``session``, ``operator``, ``sudo_user``,
  ``runtime_user``, ``provider``, ``model``, ``question``, ``credential``.
* ``tool``: ``ts``, ``event``, ``session``, ``operator``, ``sudo_user``,
  ``runtime_user``, ``argv``, ``exit``, ``duration_ms``.

``credential`` (M5.5 R4-e7b) is the role class of the cloud credential of
the session: exactly one of :data:`CREDENTIAL_CLASSES` or ``null`` (not
probed, as in ``ask``, or no answer); any other value is recorded as
``null``, never as given. Never a raw role name or credential detail.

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
``redact``, ``output`` (``one_line``) and ``provider_token`` only; no
process; must never be imported by a read tool module.

:func:`read_records` (M5.4 item 1f-a) reads the log back without writing,
creating or locking anything: ``audit.jsonl.3``, ``.2``, ``.1`` then
``audit.jsonl`` through the same directory path, each file opened read-only
with ``O_NOFOLLOW`` and checked on the open descriptor, at most
:data:`MAX_BYTES` + :data:`MAX_RECORD_BYTES` bytes per file. Every line is
validated fail-closed against the exact record shape (anything else is
counted as malformed, never returned) and every string is redacted and made
one line again before it is returned. :func:`render_text` and
:func:`render_json` (M5.4 item 1f-b) are the pure renderers of
``ostack-agent audit``; they do no I/O.

:class:`AuditSession` binds one log to one random session id
(:func:`new_session_id`), one provider name and one credential class (set
once per chat, before the first question); the agent application makes one
per ``ask`` process and per chat.

The reader also accepts the ``question`` records written before
``credential`` existed (without that key); it returns them with
``credential`` ``null``, so every returned ``question`` record has exactly
:data:`QUESTION_KEYS`.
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
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from ostack_agent import provider_token
from ostack_agent.output import one_line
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
ERR_READ = f"audit: cannot read {DISPLAY_PATH}"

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
    "credential",
)
# A ``question`` record written before M5.5 R4-e7b (no ``credential``).
LEGACY_QUESTION_KEYS = QUESTION_KEYS[:-1]
# The role classes of a cloud credential (same values as
# ``api.credentials.ROLE_CLASSES``; not imported: audit stays independent of
# the read tool modules).
CREDENTIAL_CLASSES = ("admin", "member", "reader", "unknown")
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
    """An audit write or read failed; the message is one of the fixed ``ERR_*`` strings."""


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


def credential_class(value: object) -> Optional[str]:
    """``value`` when it is exactly one of :data:`CREDENTIAL_CLASSES`, else None."""
    if type(value) is str and value in CREDENTIAL_CLASSES:
        return value
    return None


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


def _resolve_home(home: object) -> str:
    """``home`` or the passwd home of the euid: an absolute path string."""
    if home is None:
        try:
            home = provider_token.passwd_home()
        except (KeyError, OSError):
            raise AuditError(ERR_HOME) from None
    try:
        home = os.fspath(home)  # type: ignore[arg-type]
    except TypeError:
        raise AuditError(ERR_HOME) from None
    if not isinstance(home, str) or not os.path.isabs(home) or "\x00" in home:
        raise AuditError(ERR_HOME)
    return home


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
        self,
        session_id: object,
        provider: object,
        model: object,
        question: object,
        credential: object = None,
    ) -> bytes:
        """The encoded ``question`` record (at most :data:`MAX_RECORD_BYTES`).

        ``credential`` is kept only when it is exactly one of
        :data:`CREDENTIAL_CLASSES`; anything else is recorded as ``null``.
        """
        record = self._base("question", session_id)
        record["provider"] = _text(provider, MAX_LABEL_CHARS)
        record["model"] = _text(model, MAX_LABEL_CHARS)
        redacted = redact_text(question) if isinstance(question, str) else None
        limit = MAX_QUESTION_CHARS
        while True:
            record["question"] = None if redacted is None else _cut(redacted, limit)
            record["credential"] = credential_class(credential)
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
        self,
        session_id: object,
        provider: object,
        model: object,
        question: object,
        credential: object = None,
    ) -> None:
        """Append one ``question`` record. Raises :class:`AuditError` only."""
        self._append(
            lambda: self.question_record(session_id, provider, model, question, credential)
        )

    def record_tool(
        self, session_id: object, argv: object, exit_code: object, duration_s: object
    ) -> None:
        """Append one ``tool`` record (never the tool output). Raises :class:`AuditError` only."""
        self._append(lambda: self.tool_record(session_id, argv, exit_code, duration_s))

    # -- writing -----------------------------------------------------------

    def _append(self, build: Callable[[], bytes]) -> None:
        try:
            data = build()
            dir_fd = _app_dir(_resolve_home(self._home))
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
    do not change it). ``credential`` is the role class of the cloud
    credential of the session (None when not probed); a chat sets it once,
    before its first question. Both methods raise :class:`AuditError` only.
    """

    def __init__(
        self,
        log: AuditLog,
        provider: str,
        session_id: Optional[str] = None,
        credential: Optional[str] = None,
    ) -> None:
        self.log = log
        self.provider = provider
        self.session_id = session_id if session_id is not None else new_session_id()
        self.credential = credential

    def question(self, model: object, question: object) -> None:
        """Append the ``question`` record of one question sent to the provider."""
        self.log.record_question(self.session_id, self.provider, model, question, self.credential)

    def tool(self, argv: object, exit_code: object, duration_s: object) -> None:
        """Append the ``tool`` record of one finished tool call (never its output)."""
        self.log.record_tool(self.session_id, argv, exit_code, duration_s)


# --------------------------------------------------------------------------
# reading (M5.4 item 1f-a): never writes, creates or locks anything
# --------------------------------------------------------------------------

MAX_READ_RECORDS = 1000
MAX_READ_BYTES = MAX_BYTES + MAX_RECORD_BYTES
MAX_SINCE = datetime.timedelta(days=30)
MAX_DURATION_MS = 10**12
# Oldest first; the newest records are in ``audit.jsonl``.
READ_ORDER = tuple(f"{LOG_FILE}.{index}" for index in range(BACKUPS, 0, -1)) + (LOG_FILE,)

_READ_FLAGS = (
    os.O_RDONLY | _NOFOLLOW | _CLOEXEC | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0)
)
# Exactly what ``_timestamp`` writes: UTC, ``Z``, milliseconds.
_TS_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
_LABEL_FIELDS = ("session", "operator", "sudo_user", "runtime_user")
_QUESTION_LABELS = ("provider", "model")


class AuditReadResult(NamedTuple):
    """What :func:`read_records` found.

    ``records``: the newest valid records, oldest first (plain dicts with
    exactly :data:`QUESTION_KEYS` or :data:`TOOL_KEYS` (a legacy ``question``
    record with ``credential`` None), every string redacted
    and on one line). ``omitted``: valid records in range that did not fit
    ``limit``. ``malformed``: lines that were not a valid record.
    """

    records: Tuple[Dict[str, Any], ...]
    omitted: int
    malformed: int


class _Malformed(Exception):
    """One line is not a valid record."""


def _reject_constant(_name: str) -> None:
    raise _Malformed()


def _no_duplicate_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _Malformed()
        out[key] = value
    return out


def parse_ts(value: object) -> datetime.datetime:
    """The aware UTC time of a record ``ts`` (``_Malformed`` when invalid)."""
    if not isinstance(value, str) or _TS_RE.fullmatch(value) is None:
        raise _Malformed()
    try:
        moment = datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        raise _Malformed() from None
    return moment.replace(tzinfo=datetime.timezone.utc)


def _check_text(value: object, limit: int) -> None:
    if value is not None and (not isinstance(value, str) or len(value) > limit):
        raise _Malformed()


def _check_int(value: object, low: int, high: int) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise _Malformed()


def _validate(record: object) -> datetime.datetime:
    """Check one decoded record; return its time. Raises ``_Malformed``."""
    if not isinstance(record, dict):
        raise _Malformed()
    event = record.get("event")
    if event == "question":
        # The legacy shape (before M5.5 R4-e7b) has no ``credential``.
        keys: Tuple[str, ...] = QUESTION_KEYS if "credential" in record else LEGACY_QUESTION_KEYS
    elif event == "tool":
        keys = TOOL_KEYS
    else:
        raise _Malformed()
    if len(record) != len(keys) or set(record) != set(keys):
        raise _Malformed()
    moment = parse_ts(record["ts"])
    for key in _LABEL_FIELDS:
        _check_text(record[key], MAX_LABEL_CHARS)
    if event == "question":
        for key in _QUESTION_LABELS:
            _check_text(record[key], MAX_LABEL_CHARS)
        _check_text(record["question"], MAX_QUESTION_CHARS)
        value = record.get("credential")
        if value is not None and credential_class(value) is None:
            raise _Malformed()
    else:
        argv = record["argv"]
        if not isinstance(argv, list) or len(argv) > MAX_ARGV_ITEMS:
            raise _Malformed()
        for item in argv:
            if not isinstance(item, str):
                raise _Malformed()
            _check_text(item, MAX_ARG_CHARS)
        _check_int(record["exit"], EXIT_MIN, EXIT_MAX)
        _check_int(record["duration_ms"], 0, MAX_DURATION_MS)
    return moment


def _parse_line(line: bytes) -> Tuple[Dict[str, Any], datetime.datetime]:
    if len(line) + 1 > MAX_RECORD_BYTES:  # the writer's limit includes the newline
        raise _Malformed()
    try:
        text = line.decode("ascii")  # the writer encodes with ensure_ascii
        record = json.loads(
            text, object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise _Malformed() from None
    moment = _validate(record)
    return record, moment


def _safe_text(value: Optional[str]) -> Optional[str]:
    """Redacted again, one line, redacted once more (joining lines may form a pair)."""
    if value is None:
        return None
    return redact_text(one_line(redact_text(value)))


def _sanitize(record: Dict[str, Any]) -> Dict[str, Any]:
    """A fresh copy of a valid record with every string re-redacted, one line.

    A legacy ``question`` record gets ``credential`` ``None``.
    """
    out: Dict[str, Any] = {}
    keys = QUESTION_KEYS if record["event"] == "question" else TOOL_KEYS
    for key in keys:
        value = record.get(key)
        if key == "argv":
            out[key] = [_safe_text(item) for item in clean_argv(value)]
        elif isinstance(value, str):
            out[key] = _safe_text(value)
        else:
            out[key] = value
    return out


def _open_read_dir(parent_fd: int, name: str, nofollow: bool) -> Optional[int]:
    """Open one directory read-only; None when it does not exist."""
    flags = _DIR_FLAGS | (_NOFOLLOW if nofollow else 0)
    try:
        return os.open(name, flags, dir_fd=parent_fd)
    except FileNotFoundError:
        return None
    except OSError:  # ELOOP (symlink), ENOTDIR, EACCES
        raise AuditError(ERR_DIR) from None


def _read_app_dir(home: str) -> Optional[int]:
    """The app directory opened read-only (same checks as the writer), or None."""
    try:
        home_fd = os.open(home, _DIR_FLAGS)
    except OSError:
        raise AuditError(ERR_HOME) from None
    fd: Optional[int] = home_fd
    for name, nofollow in ((LOCAL_DIR, False), (STATE_DIR, False), (APP_DIR, True)):
        try:
            next_fd = _open_read_dir(fd, name, nofollow)  # type: ignore[arg-type]
        finally:
            _close(fd)
        if next_fd is None:
            return None
        fd = next_fd
    try:
        st = os.fstat(fd)  # type: ignore[arg-type]
    except OSError:
        _close(fd)
        raise AuditError(ERR_DIR) from None
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o022:
        _close(fd)
        raise AuditError(ERR_DIR)
    return fd


def _read_exact(fd: int, count: int) -> bytes:
    chunks: List[bytes] = []
    left = count
    while left > 0:
        chunk = os.read(fd, min(left, 1024 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        left -= len(chunk)
    return b"".join(chunks)


def _read_file(dir_fd: int, name: str) -> Tuple[Optional[bytes], bool]:
    """Bytes of one log file (None when missing) and whether its head was cut.

    At most :data:`MAX_READ_BYTES` bytes, the tail of a larger file.
    """
    try:
        fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
    except FileNotFoundError:
        return None, False
    except OSError:  # ELOOP (symlink), EACCES, ...
        raise AuditError(ERR_FILE) from None
    try:
        try:
            st = os.fstat(fd)
        except OSError:
            raise AuditError(ERR_READ) from None
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
            raise AuditError(ERR_FILE)
        try:
            if st.st_size <= MAX_READ_BYTES:
                return _read_exact(fd, MAX_READ_BYTES), False
            # One extra byte tells whether the cut falls on a line boundary.
            os.lseek(fd, st.st_size - MAX_READ_BYTES - 1, os.SEEK_SET)
            data = _read_exact(fd, MAX_READ_BYTES + 1)
        except OSError:
            raise AuditError(ERR_READ) from None
        if data[:1] == b"\n":
            return data[1:], False
        return data, True
    finally:
        _close(fd)


def _lines(data: bytes, cut_head: bool) -> Tuple[List[bytes], int]:
    """Complete lines of one file and the count of broken fragments."""
    broken = 0
    parts = data.split(b"\n")
    tail = parts.pop()  # empty when the data ends with a newline
    if tail:
        broken += 1  # a record still being written or cut
    if cut_head and parts:  # without parts the tail is the only, counted fragment
        parts.pop(0)
        broken += 1
    return parts, broken


def _check_read_args(
    since: object, now: object, limit: object
) -> Tuple[Optional[datetime.timedelta], datetime.datetime, int]:
    if since is not None and (
        not isinstance(since, datetime.timedelta)
        or since <= datetime.timedelta(0)
        or since > MAX_SINCE
    ):
        raise ValueError("since must be a positive timedelta of at most 30 days")
    if now is None:
        now = datetime.datetime.now(datetime.timezone.utc)
    if not isinstance(now, datetime.datetime) or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_READ_RECORDS:
        raise ValueError(f"limit must be an integer in 1..{MAX_READ_RECORDS}")
    return since, now, limit


def read_records(
    since: Optional[datetime.timedelta] = None,
    now: Optional[datetime.datetime] = None,
    home: Optional[str] = None,
    limit: int = MAX_READ_RECORDS,
) -> AuditReadResult:
    """Read the audit log back, newest ``limit`` records, oldest first.

    ``since`` keeps only records with ``ts >= now - since`` (``now``
    defaults to the current UTC time). A missing directory or file is an
    empty result. Records are kept in file order (append order), not
    re-sorted by ``ts``. Never writes, creates or locks anything; no lock is
    taken, so a rotation during the read can show a record twice or miss
    it. Raises :class:`AuditError` (fixed message) for an unsafe directory
    or file, ``ValueError`` for invalid arguments.
    """
    since, now, limit = _check_read_args(since, now, limit)
    cutoff = None if since is None else now - since
    try:
        dir_fd = _read_app_dir(_resolve_home(home))
        if dir_fd is None:
            return AuditReadResult((), 0, 0)
        try:
            blobs = [_read_file(dir_fd, name) for name in READ_ORDER]
        finally:
            _close(dir_fd)
        kept: Deque[Dict[str, Any]] = deque(maxlen=limit)
        in_range = 0
        malformed = 0
        for data, cut_head in blobs:
            if data is None:
                continue
            lines, broken = _lines(data, cut_head)
            malformed += broken
            for line in lines:
                try:
                    record, moment = _parse_line(line)
                except _Malformed:
                    malformed += 1
                    continue
                if cutoff is not None and moment < cutoff:
                    continue
                in_range += 1
                kept.append(record)
        records = tuple(_sanitize(record) for record in kept)
        return AuditReadResult(records, in_range - len(records), malformed)
    except AuditError:
        raise
    except Exception:  # noqa: BLE001 - the contract is AuditError only
        raise AuditError(ERR_READ) from None


# --------------------------------------------------------------------------
# rendering (M5.4 item 1f-b): pure, no I/O; used by ``ostack-agent audit``
# --------------------------------------------------------------------------

NO_RECORDS = "no audit records"
OMITTED_LINE = "{count} older records omitted (use --since/--limit)"
MALFORMED_LINE = "{count} malformed lines skipped"
MISSING = "-"
_SEP = " | "


def _shown(value: object) -> str:
    """One field of a text line; ``None`` is :data:`MISSING`."""
    return MISSING if value is None else str(value)


def record_line(record: Mapping[str, Any]) -> str:
    """The text line of one record returned by :func:`read_records`.

    ``question``: ``ts | session | operator | question | provider/model |
    credential=<class> | question`` (``credential=-`` when null);
    ``tool``: ``ts | session | operator | tool | exit=N | Nms | argv joined
    by spaces``. ``None`` is shown as :data:`MISSING`.
    Not yet cleaned for a terminal: the caller does that.
    """
    head = [_shown(record.get(key)) for key in ("ts", "session", "operator")]
    if record.get("event") == "question":
        model = f"{_shown(record.get('provider'))}/{_shown(record.get('model'))}"
        credential = f"credential={_shown(record.get('credential'))}"
        tail = ["question", model, credential, _shown(record.get("question"))]
    else:
        argv = record.get("argv") or []
        tail = [
            "tool",
            f"exit={_shown(record.get('exit'))}",
            f"{_shown(record.get('duration_ms'))}ms",
            " ".join(str(item) for item in argv),
        ]
    return _SEP.join(head + tail)


def render_text(result: AuditReadResult) -> List[str]:
    """The text lines of ``ostack-agent audit``: records, then the footers.

    :data:`NO_RECORDS` when there is no record; the omitted and malformed
    footers only when their count is above zero.
    """
    lines = [record_line(record) for record in result.records] or [NO_RECORDS]
    if result.omitted > 0:
        lines.append(OMITTED_LINE.format(count=result.omitted))
    if result.malformed > 0:
        lines.append(MALFORMED_LINE.format(count=result.malformed))
    return lines


def render_json(result: AuditReadResult) -> str:
    """One JSON document ``{"records": [...], "omitted": n, "malformed": m}`` (ASCII)."""
    document = {
        "records": [dict(record) for record in result.records],
        "omitted": result.omitted,
        "malformed": result.malformed,
    }
    return json.dumps(document, ensure_ascii=True)
