"""Version line of ``ostack-agent --version`` with an optional build commit.

The build commit comes only from the package-data file ``BUILD_COMMIT`` next
to this module (git-ignored; written by a build or deploy step, never by
this module). No ``git``, no child process, no network: a missing or invalid
file is ignored silently and its content is never echoed.
"""

import os
import re
import stat
from typing import Optional

# Fixed path beside the installed package; tests pass their own path.
BUILD_COMMIT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "BUILD_COMMIT")

# Larger files are invalid; one byte more than the limit is read to tell.
MAX_BUILD_COMMIT_BYTES = 128
# Lower-case hex only, 7 to 40 characters (short or full git hash).
COMMIT_RE = re.compile(r"[0-9a-f]{7,40}")
# A full 40-character hash is shown shortened to this many characters.
FULL_HASH_LEN = 40
SHORT_HASH_LEN = 12


def parse_build_commit(data: bytes) -> Optional[str]:
    """The commit in ``data``, or None when it is not exactly one valid hash.

    At most one trailing newline is accepted; a 40-character hash is
    shortened to its first 12 characters.
    """
    if not data or len(data) > MAX_BUILD_COMMIT_BYTES:
        return None
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    if text.endswith("\n"):
        text = text[:-1]
    if COMMIT_RE.fullmatch(text) is None:
        return None
    if len(text) == FULL_HASH_LEN:
        return text[:SHORT_HASH_LEN]
    return text


def read_build_commit(path: Optional[str] = None) -> Optional[str]:
    """The validated commit from the ``BUILD_COMMIT`` file, or None.

    The file is opened with ``O_NOFOLLOW`` (a symlink is refused) and
    ``O_NONBLOCK`` (a FIFO does not hang), must be a regular file by
    ``fstat`` on the same descriptor, and at most 129 bytes are read.
    """
    target = BUILD_COMMIT_PATH if path is None else path
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(target, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks = []
        remaining = MAX_BUILD_COMMIT_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    return parse_build_commit(data)


def version_line(prog: str, version: str, commit: Optional[str]) -> str:
    """``<prog> <version>``, plus `` (commit <hash>)`` when a commit is known."""
    if commit:
        return f"{prog} {version} (commit {commit})"
    return f"{prog} {version}"
