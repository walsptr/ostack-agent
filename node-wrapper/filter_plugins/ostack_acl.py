"""Ansible filter for the log ACL removal of uninstall.yml (M5.1 R3-7a).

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
"""

import re
from typing import Any, Dict, List, Optional

_FILE_PREFIX = "# file: "
_ESCAPE_RE = re.compile(r"\\(?:([0-7]{3})|(\\)|(.?))", re.DOTALL)
_REPLACEMENT_CHAR = "�"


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


def ostack_acl_entry_paths(getfacl_stdout: Any, user: Any, root: Any) -> Dict[str, List[str]]:
    """Paths below ``root`` with an access or default entry of ``user``."""
    for name, value in (("getfacl_stdout", getfacl_stdout), ("user", user), ("root", root)):
        if not isinstance(value, str):
            raise TypeError(f"ostack_acl_entry_paths: {name} must be a string")
    if user == "" or any(ch in user for ch in ":\n\t\\\x00"):
        raise ValueError("ostack_acl_entry_paths: invalid user name")
    root_parts = _clean_parts(root)
    if root_parts is None or "\x00" in root:
        raise ValueError("ostack_acl_entry_paths: root must be a clean absolute path")

    found: Dict[str, Dict[str, None]] = {"access": {}, "default": {}}
    current: Optional[str] = None
    for line in getfacl_stdout.split("\n"):
        if line.startswith(_FILE_PREFIX):
            current = _decode(line[len(_FILE_PREFIX) :])
            if current is not None:
                parts = _clean_parts(current)
                if parts is None or len(parts) <= len(root_parts):
                    current = None
                elif parts[: len(root_parts)] != root_parts:
                    current = None
            continue
        if current is None or line == "" or line.startswith("#"):
            continue
        if _entry_user(line, default=False) == user:
            found["access"][current] = None
        elif _entry_user(line, default=True) == user:
            found["default"][current] = None
    return {kind: list(paths) for kind, paths in found.items()}


class FilterModule:
    """Ansible filter plugin entry point."""

    def filters(self) -> Dict[str, Any]:
        return {"ostack_acl_entry_paths": ostack_acl_entry_paths}
