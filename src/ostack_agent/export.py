"""Write an exported transcript to a new local markdown file.

The only place of the agent application that writes a file. The file is
created with ``O_CREAT | O_EXCL | O_NOFOLLOW`` and mode ``0o600`` (owner
only, like ``umask 077``, without touching the process-wide umask), so an
existing file, directory or symlink (even a dangling one) is never
overwritten or followed. Asking the operator before overwriting is the
UI's job (it asks for another name); this module never overwrites.

Errors are :class:`ExportError` with fixed messages that never echo the path
or the text. Read tool modules must never import this module.
"""

import errno
import os
from pathlib import Path
from typing import Union

EXPORT_SUFFIX = ".md"
FILE_MODE = 0o600

ERR_EXISTS = "export: file exists, choose another name"
ERR_DIRECTORY = "export: directory does not exist or is not a directory"
ERR_NAME = "export: file name must end with .md"
ERR_WRITE = "export: cannot write file"

_OPEN_FLAGS = (
    os.O_WRONLY
    | os.O_CREAT
    | os.O_EXCL
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOCTTY", 0)
)


class ExportError(Exception):
    """Exporting failed; the message is one of the fixed ``ERR_*`` strings."""


class ExportExistsError(ExportError, FileExistsError):
    """The target already exists (file, directory or symlink)."""


def _target(path: Union[str, "os.PathLike[str]"]) -> str:
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str):
        raise TypeError("path must be a string or a path")
    name = os.path.basename(path)
    if not name.endswith(EXPORT_SUFFIX) or name == EXPORT_SUFFIX or "\x00" in path:
        raise ExportError(ERR_NAME)
    return path


def write_export(path: Union[str, "os.PathLike[str]"], text: str) -> Path:
    """Create ``path`` (must end with ``.md``) holding ``text`` as UTF-8.

    Raises :class:`ExportExistsError` when anything already exists at
    ``path``, :class:`ExportError` for a bad name, a missing parent
    directory or any other write error.
    """
    target = _target(path)
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    data = text.encode("utf-8", errors="replace")
    try:
        fd = os.open(target, _OPEN_FLAGS, FILE_MODE)
    except FileExistsError:
        raise ExportExistsError(ERR_EXISTS) from None
    except (FileNotFoundError, NotADirectoryError):
        raise ExportError(ERR_DIRECTORY) from None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ExportExistsError(ERR_EXISTS) from None
        raise ExportError(ERR_WRITE) from None
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            os.close(fd)
    except OSError:
        raise ExportError(ERR_WRITE) from None
    return Path(target)
