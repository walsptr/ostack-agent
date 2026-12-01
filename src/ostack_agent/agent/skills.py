"""Bounded ``load_skill`` / ``read_reference`` tools of the agent.

:class:`SkillLibrary` gives a model read access to the markdown files of
the shipped skills directory (``.claude/skills``) and nothing else:

- :meth:`SkillLibrary.load_skill` reads ``<root>/<name>/SKILL.md``; ``name``
  must fully match :data:`SKILL_NAME_PATTERN` (ASCII only).
- :meth:`SkillLibrary.read_reference` reads one ``.md`` file below the root;
  ``path`` is a relative POSIX path of 1..:data:`MAX_REFERENCE_PARTS`
  components, each fully matching :data:`PATH_COMPONENT_PATTERN` (so ``.``,
  ``..``, empty components, a leading ``/``, ``\\`` and control or
  non-ASCII characters are refused).

Before a file is opened every component from the root down to the file is
checked with ``lstat``: a symbolic link anywhere (even one pointing inside
the root) is refused, every directory must be a real directory and the
target must be a regular file (a FIFO is never opened). The resolved path
must stay inside the resolved root. Files above :data:`MAX_SKILL_FILE_BYTES`
are refused (never cut), at most that many bytes plus one are read, the
content must be valid UTF-8, is redacted with
:func:`ostack_agent.redact.redact_text` and capped at
:data:`MAX_SKILL_OUTPUT_CHARS` characters (marker included).

Every refusal is a fixed message that never includes the model's input.
Usage problems (wrong type or shape) give exit code 2; a missing, unsafe or
unreadable file gives exit code 1.

Known limit (docs/DECISIONS.md, 2026-12-02): only :mod:`pathlib` is used, so
there is a small window between the checks and ``open``. The skills
directory belongs to the agent's own deploy copy, and the file is only read,
size-bounded and redacted.
"""

import re
from pathlib import Path
from typing import Any, List, Optional, Tuple, Union

from ostack_agent.agent.tools import ERROR_EXIT, TRUNCATED_MARKER, USAGE_EXIT, ToolResult
from ostack_agent.redact import redact_text

SKILL_FILE = "SKILL.md"
SKILL_NAME_PATTERN = r"[a-z0-9][a-z0-9-]{0,63}"
PATH_COMPONENT_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
MAX_REFERENCE_CHARS = 256
MAX_REFERENCE_PARTS = 4
REFERENCE_SUFFIX = ".md"
MAX_SKILL_FILE_BYTES = 64 * 1024
MAX_SKILL_OUTPUT_CHARS = 32000

# Fixed messages: none of them includes any part of the model's input.
INVALID_ROOT = "skills root must be an existing directory that is not a symbolic link"
REFUSED_SKILL_NAME = (
    "load_skill tool: refused: name must be 1 to 64 characters of a-z, 0-9 and '-', "
    "starting with a letter or digit"
)
REFUSED_REFERENCE_PATH = (
    f"read_reference tool: refused: path must be a relative path of 1 to "
    f"{MAX_REFERENCE_PARTS} components (letters, digits, '.', '_', '-'; no '.' or "
    f"'..') ending in {REFERENCE_SUFFIX}, at most {MAX_REFERENCE_CHARS} characters"
)
SKILL_NOT_FOUND = "load_skill tool: skill not found"
REFERENCE_NOT_FOUND = "read_reference tool: file not found"
REFUSED_SYMLINK = "{tool} tool: refused: symbolic links are not allowed"
REFUSED_NOT_REGULAR = "{tool} tool: refused: not a regular file"
REFUSED_OUTSIDE = "{tool} tool: refused: path is outside the skills directory"
REFUSED_TOO_LARGE = f"{{tool}} tool: refused: file too large (over {MAX_SKILL_FILE_BYTES} bytes)"
REFUSED_NOT_UTF8 = "{tool} tool: refused: file is not valid UTF-8"
READ_ERROR = "{tool} tool: cannot read the file"

LOAD_SKILL = "load_skill"
READ_REFERENCE = "read_reference"


def _matches(pattern: str, value: str) -> bool:
    return re.fullmatch(pattern, value, flags=re.ASCII) is not None


def valid_skill_name(name: Any) -> bool:
    """True when ``name`` is an exact ``str`` matching :data:`SKILL_NAME_PATTERN`."""
    return type(name) is str and _matches(SKILL_NAME_PATTERN, name)


def reference_parts(path: Any) -> Optional[Tuple[str, ...]]:
    """Split a valid reference path into components, else ``None``."""
    if type(path) is not str or not 1 <= len(path) <= MAX_REFERENCE_CHARS:
        return None
    parts = tuple(path.split("/"))
    if not 1 <= len(parts) <= MAX_REFERENCE_PARTS:
        return None
    if any(not _matches(PATH_COMPONENT_PATTERN, part) for part in parts):
        return None
    if not parts[-1].endswith(REFERENCE_SUFFIX):
        return None
    return parts


def cap_skill_output(text: str) -> str:
    """Cap ``text`` at :data:`MAX_SKILL_OUTPUT_CHARS` characters (marker included)."""
    if len(text) <= MAX_SKILL_OUTPUT_CHARS:
        return text
    room = MAX_SKILL_OUTPUT_CHARS - (len(TRUNCATED_MARKER) + 1)
    return text[:room] + "\n" + TRUNCATED_MARKER


def _failure(tool: str, message: str) -> ToolResult:
    return ToolResult(exit_code=ERROR_EXIT, output=message.format(tool=tool))


class SkillLibrary:
    """Read-only access to the markdown files below one skills directory."""

    def __init__(self, root: Union[str, Path]) -> None:
        if not isinstance(root, (str, Path)):
            raise TypeError("skills root must be a str or a Path")
        path = Path(root)
        try:
            if path.is_symlink() or not path.is_dir():
                raise ValueError(INVALID_ROOT)
            resolved = path.resolve(strict=True)
        except OSError:
            raise ValueError(INVALID_ROOT) from None
        self._root = resolved

    @property
    def root(self) -> Path:
        """The resolved absolute skills directory."""
        return self._root

    def names(self) -> Tuple[str, ...]:
        """Sorted names of the skill directories that hold a regular ``SKILL.md``."""
        found: List[str] = []
        try:
            children = list(self._root.iterdir())
        except OSError:
            return ()
        for child in children:
            if not valid_skill_name(child.name):
                continue
            try:
                skill = child / SKILL_FILE
                if child.is_symlink() or not child.is_dir():
                    continue
                if skill.is_symlink() or not skill.is_file():
                    continue
            except OSError:
                continue
            found.append(child.name)
        return tuple(sorted(found))

    def load_skill(self, name: Any) -> ToolResult:
        """Return the content of ``<root>/<name>/SKILL.md`` (see module docstring)."""
        if not valid_skill_name(name):
            return ToolResult(exit_code=USAGE_EXIT, output=REFUSED_SKILL_NAME)
        return self._read(LOAD_SKILL, (name, SKILL_FILE), SKILL_NOT_FOUND)

    def read_reference(self, path: Any) -> ToolResult:
        """Return the content of one ``.md`` file below the root (see module docstring)."""
        parts = reference_parts(path)
        if parts is None:
            return ToolResult(exit_code=USAGE_EXIT, output=REFUSED_REFERENCE_PATH)
        return self._read(READ_REFERENCE, parts, REFERENCE_NOT_FOUND)

    def _read(self, tool: str, parts: Tuple[str, ...], not_found: str) -> ToolResult:
        try:
            target = self._checked_target(tool, parts, not_found)
            if isinstance(target, ToolResult):
                return target
            if target.lstat().st_size > MAX_SKILL_FILE_BYTES:
                return _failure(tool, REFUSED_TOO_LARGE)
            with target.open("rb") as handle:
                data = handle.read(MAX_SKILL_FILE_BYTES + 1)
        except OSError:
            return _failure(tool, READ_ERROR)
        if len(data) > MAX_SKILL_FILE_BYTES:
            return _failure(tool, REFUSED_TOO_LARGE)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return _failure(tool, REFUSED_NOT_UTF8)
        return ToolResult(exit_code=0, output=cap_skill_output(redact_text(text)))

    def _checked_target(
        self, tool: str, parts: Tuple[str, ...], not_found: str
    ) -> Union[Path, ToolResult]:
        """Walk ``parts`` below the root with lstat checks; return the file path."""
        current = self._root
        last = len(parts) - 1
        for index, part in enumerate(parts):
            current = current / part
            if current.is_symlink():
                return _failure(tool, REFUSED_SYMLINK)
            if not current.exists():
                return _failure(tool, not_found)
            if index < last and not current.is_dir():
                return _failure(tool, not_found)
        # Not a symlink (checked above), so is_file() describes the entry
        # itself: directories, FIFOs, sockets and devices are refused here.
        if not current.is_file():
            return _failure(tool, REFUSED_NOT_REGULAR)
        resolved = current.resolve(strict=True)
        if not resolved.is_relative_to(self._root) or resolved == self._root:
            return _failure(tool, REFUSED_OUTSIDE)
        return current
