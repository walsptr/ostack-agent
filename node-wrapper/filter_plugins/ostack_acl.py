"""Ansible filters for the batched log ACL tasks (M5.1 R3-7a and R3-7b).

Pure Python (no Ansible import), Python 3.9 compatible, so the logic is unit
tested without Ansible (tests/test_ostack_acl_filter.py). Ansible loads this
file because it sits in ``filter_plugins/`` next to the playbooks.

``ostack_acl_entry_paths(getfacl_stdout, user, root)`` reads the text output
of ``getfacl --absolute-names --physical --recursive --skip-base`` (run with
``LC_ALL=C``) and returns ``{"access": [...], "default": [...]}``:

- ``access``: paths with a named entry ``user:<user>:...``;
- ``default``: paths with a default named entry ``default:user:<user>:...``.

Rules:

- A record starts at a ``# file: <path>`` line; other ``#`` lines (owner,
  group, flags) and blank lines are ignored. Entries are split on ``"\\n"``
  only, never on other line breaks.
- getfacl escapes some characters in names: ``\\ooo`` (three octal digits,
  one byte each; older acl releases escape spaces, tabs and backslashes this
  way) and ``\\\\`` (acl 2.4 for one backslash). The bytes are decoded as
  UTF-8. A path with any other backslash sequence, invalid UTF-8, a NUL or
  the Unicode replacement character (Ansible's marker for undecodable output)
  is dropped.
- The user name is compared exactly (``ostack-ro`` is not ``ostack-ro2``);
  group entries and other users never match.
- Only paths strictly below ``root`` are kept, compared by path components
  (``/var/log/containers2`` is not below ``/var/log/containers``); a path
  with an empty, ``.`` or ``..`` component is dropped.
- Order is the order of first appearance; no duplicates.

Bad argument types raise ``TypeError`` and an invalid ``user`` or ``root``
raises ``ValueError``, so a wrong call fails the play instead of silently
removing nothing.

``ostack_acl_grant_paths(getfacl_stdout, entries, user, root)`` (install.yml)
reads the output of ``getfacl --absolute-names --physical --recursive``
(without ``--skip-base``, so every file has a record) plus ``entries``, the
``files`` of ``ansible.builtin.find`` (``follow: false``; mappings with
``path``, ``isdir``, ``isreg``, ``islnk``), and returns
``{"access": [...], "default": [...]}``:

- ``access``: regular files without an entry ``user:<user>`` holding ``r``,
  and directories without one holding ``r`` and ``x``;
- ``default``: directories without an entry ``default:user:<user>`` holding
  ``r`` and ``x``.

When getfacl prints ``#effective:`` after the entry (the mask restricts it),
the effective permissions must hold the letters too, so ``setfacl -m``
recalculates the mask. A path is kept only when it has a decodable getfacl
record (same rules as above, strictly below ``root``) AND a find entry with
``islnk`` exactly ``False`` and ``isdir`` or ``isreg`` exactly ``True``:
symlinks, other file types, paths missing from either source and find paths
with a NUL, U+FFFD, a lone surrogate or an unclean component are dropped.
Order is the getfacl order; no duplicates. ``user``/``root`` errors are the
same as above; ``entries`` that is not a list of mappings with a string
``path`` raises ``TypeError``.
"""

import re
from collections.abc import Mapping, Sequence
from typing import Any, Dict, Iterator, List, Optional, Tuple

_FILE_PREFIX = "# file: "
_ESCAPE_RE = re.compile(r"\\(?:([0-7]{3})|(\\)|(.?))", re.DOTALL)
_REPLACEMENT_CHAR = "�"
_EFFECTIVE_PREFIX = "#effective:"
_PERMS_RE = re.compile(r"[r-][w-][x-]")


def _decode(text: str) -> Optional[str]:
    """Decodes getfacl escapes; None when the text cannot be decoded exactly."""
    out = bytearray()
    pos = 0
    for found in _ESCAPE_RE.finditer(text):
        out += text[pos : found.start()].encode("utf-8", "surrogateescape")
        octal, backslash = found.group(1), found.group(2)
        if octal is not None and int(octal, 8) <= 0xFF:
            out.append(int(octal, 8))
        elif backslash is not None:
            out += b"\\"
        else:
            return None
        pos = found.end()
    out += text[pos:].encode("utf-8", "surrogateescape")
    try:
        decoded = bytes(out).decode("utf-8")
    except UnicodeDecodeError:
        return None
    if "\x00" in decoded or _REPLACEMENT_CHAR in decoded:
        return None
    return decoded


def _clean_parts(path: str) -> Optional[List[str]]:
    """Components of an absolute path without empty, '.' or '..' ones."""
    if not path.startswith("/"):
        return None
    parts = path.split("/")[1:]
    if not parts or any(part in ("", ".", "..") for part in parts):
        return None
    return parts


def _entry_user(entry: str, default: bool) -> Optional[str]:
    """Decoded user name of a named user entry, else None."""
    fields = entry.split("\t", 1)[0].split(":")
    if default:
        if len(fields) != 4 or fields[0] != "default":
            return None
        fields = fields[1:]
    if len(fields) != 3 or fields[0] != "user" or fields[1] == "":
        return None
    return _decode(fields[1])


def _check_args(func: str, getfacl_stdout: Any, user: Any, root: Any) -> List[str]:
    """Validates the common arguments; returns the components of ``root``."""
    for name, value in (("getfacl_stdout", getfacl_stdout), ("user", user), ("root", root)):
        if not isinstance(value, str):
            raise TypeError(f"{func}: {name} must be a string")
    if user == "" or any(ch in user for ch in ":\n\t\\\x00"):
        raise ValueError(f"{func}: invalid user name")
    root_parts = _clean_parts(root)
    if root_parts is None or "\x00" in root:
        raise ValueError(f"{func}: root must be a clean absolute path")
    return root_parts


def _below(parts: Optional[List[str]], root_parts: List[str]) -> bool:
    """True when the components are strictly below the root components."""
    return (
        parts is not None
        and len(parts) > len(root_parts)
        and parts[: len(root_parts)] == root_parts
    )


def _records(getfacl_stdout: str, root_parts: List[str]) -> Iterator[Tuple[str, List[str]]]:
    """(decoded path, entry lines) of each record strictly below the root."""
    current: Optional[str] = None
    entries: List[str] = []
    for line in getfacl_stdout.split("\n"):
        if line.startswith(_FILE_PREFIX):
            if current is not None:
                yield current, entries
            current = _decode(line[len(_FILE_PREFIX) :])
            if current is not None and not _below(_clean_parts(current), root_parts):
                current = None
            entries = []
            continue
        if current is None or line == "" or line.startswith("#"):
            continue
        entries.append(line)
    if current is not None:
        yield current, entries


def ostack_acl_entry_paths(getfacl_stdout: Any, user: Any, root: Any) -> Dict[str, List[str]]:
    """Paths below ``root`` with an access or default entry of ``user``."""
    root_parts = _check_args("ostack_acl_entry_paths", getfacl_stdout, user, root)
    found: Dict[str, Dict[str, None]] = {"access": {}, "default": {}}
    for path, entries in _records(getfacl_stdout, root_parts):
        for line in entries:
            if _entry_user(line, default=False) == user:
                found["access"][path] = None
            elif _entry_user(line, default=True) == user:
                found["default"][path] = None
    return {kind: list(paths) for kind, paths in found.items()}


def _granted(line: str, user: str, default: bool, need: str) -> bool:
    """True when ``line`` is the (default) entry of ``user`` with ``need``.

    Both the entry permissions and, when getfacl prints one, the
    ``#effective:`` permissions (restricted by the mask) must hold every
    letter of ``need``.
    """
    if _entry_user(line, default=default) != user:
        return False
    head, _, tail = line.partition("\t")
    perms = [head.rsplit(":", 1)[1]]
    comment = tail.strip("\t ")
    if comment:
        if not comment.startswith(_EFFECTIVE_PREFIX):
            return False
        perms.append(comment[len(_EFFECTIVE_PREFIX) :])
    for value in perms:
        if not _PERMS_RE.fullmatch(value):
            return False
        if any(letter not in value for letter in need):
            return False
    return True


def _entry_kinds(entries: Any, root_parts: List[str]) -> Dict[str, str]:
    """Path -> "dir" or "file" for the real directories and regular files."""
    func = "ostack_acl_grant_paths"
    if isinstance(entries, (str, bytes)) or not isinstance(entries, Sequence):
        raise TypeError(f"{func}: entries must be a list")
    kinds: Dict[str, str] = {}
    seen = set()
    for entry in entries:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("path"), str):
            raise TypeError(f"{func}: each entry must be a mapping with a string path")
        path = entry["path"]
        # The first entry of a path decides (a later duplicate never turns a
        # symlink into a directory).
        if path in seen:
            continue
        seen.add(path)
        if "\x00" in path or _REPLACEMENT_CHAR in path:
            continue
        try:
            path.encode("utf-8")
        except UnicodeEncodeError:
            continue
        if not _below(_clean_parts(path), root_parts) or entry.get("islnk") is not False:
            continue
        if entry.get("isdir") is True:
            kinds[path] = "dir"
        elif entry.get("isreg") is True:
            kinds[path] = "file"
    return kinds


def ostack_acl_grant_paths(
    getfacl_stdout: Any, entries: Any, user: Any, root: Any
) -> Dict[str, List[str]]:
    """Real directories and regular files below ``root`` that lack ``rX``."""
    root_parts = _check_args("ostack_acl_grant_paths", getfacl_stdout, user, root)
    kinds = _entry_kinds(entries, root_parts)
    found: Dict[str, Dict[str, None]] = {"access": {}, "default": {}}
    for path, lines in _records(getfacl_stdout, root_parts):
        kind = kinds.get(path)
        if kind is None:
            continue
        need = "rx" if kind == "dir" else "r"
        if not any(_granted(line, user, False, need) for line in lines):
            found["access"][path] = None
        if kind == "dir" and not any(_granted(line, user, True, "rx") for line in lines):
            found["default"][path] = None
    return {kind: list(paths) for kind, paths in found.items()}


class FilterModule:
    """Ansible filter plugin entry point."""

    def filters(self) -> Dict[str, Any]:
        return {
            "ostack_acl_entry_paths": ostack_acl_entry_paths,
            "ostack_acl_grant_paths": ostack_acl_grant_paths,
        }
