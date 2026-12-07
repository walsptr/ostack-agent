"""Ansible filters for the sshd Match block of install.yml and uninstall.yml.

Pure Python (no Ansible import), Python 3.9 compatible, so the logic is unit
tested without Ansible (tests/test_sshd_filter.py). Ansible loads this file
because it sits in ``filter_plugins/`` next to the playbooks.

``ostack_sshd_scan(content, match_lines, marker, user)`` reads the text of
sshd_config and returns a small dict:

- ``markers_ok``: the installer markers are absent, or exactly one BEGIN line
  followed later by exactly one END line.
- ``marked``: 1 when the marked block is there, else 0.
- ``unmarked``: number of ``Match`` lines outside the marked block whose
  criteria name ``user`` (keyword matched case-insensitively).
- ``action``:
  ``blockinfile`` when there is no unmarked Match line for ``user`` (no
  block at all, or only the marked block): blockinfile adds or keeps it;
  ``adopt`` when there is exactly one unmarked block, no marked block, and
  that block is exactly ``match_lines`` (compared line by line with leading
  and trailing whitespace removed) followed only by blank lines up to the end
  of the file: the manual block of INSTALL.md step 4, which
  ``ostack_sshd_adopt`` replaces by the marked block;
  ``stop`` in every other case (broken markers, different lines, not the
  last block, more than one, marked and unmarked together).

``ostack_sshd_adopt(content, match_lines, marker, user)`` returns the new
text for the ``adopt`` case: every line before the unmarked block unchanged,
then the marked block exactly as blockinfile writes it. The old comment line
of the manual install (``LEGACY_COMMENT``) goes too when it is the line right
above the block. It raises ``ValueError`` for any other case, so it never
rewrites a file it may not.

``ostack_sshd_strip_legacy_comment(content, marker)`` returns ``content``
without the ``LEGACY_COMMENT`` line right above the ``BEGIN`` marker line of
the marked block; in every other case (no such line, a blank line between,
another comment, no or broken markers) ``content`` itself, byte for byte.

``LEGACY_COMMENT`` is removed only when it is exactly that text (trailing
spaces, tabs and "\\r" aside) on the line right above the block, and not
when the line above it is ``LEGACY_COMMENT`` again (then both stay, so the
filters are idempotent and an unusual file is left alone).
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# "Match <criteria>" or "Match=<criteria>"; the keyword is case-insensitive
# like every sshd_config keyword. Comment lines never match.
_MATCH_RE = re.compile(r"\A[ \t]*match(?:[ \t]*=[ \t]*|[ \t]+)(.*)\Z", re.IGNORECASE)
# Characters that can be part of a user name around the user token.
_NAME_CHARS = "A-Za-z0-9_.$-"

ACTION_BLOCKINFILE = "blockinfile"
ACTION_ADOPT = "adopt"
ACTION_STOP = "stop"

# The comment line that operators added by hand above the manual Match block.
LEGACY_COMMENT = "# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)"


def _lines(content: str) -> List[str]:
    """Lines split on "\\n" only (as sshd reads them), without the final empty one."""
    lines = content.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _names_user(line: str, user: str) -> bool:
    found = _MATCH_RE.match(line.rstrip("\r"))
    if found is None:
        return False
    token = rf"(?<![{_NAME_CHARS}]){re.escape(user)}(?![{_NAME_CHARS}])"
    return re.search(token, found.group(1), re.IGNORECASE) is not None


def _is_legacy_comment(line: str) -> bool:
    return line.rstrip(" \t\r") == LEGACY_COMMENT


def _legacy_comment_above(lines: List[str], index: int) -> bool:
    """True when the line right above ``lines[index]`` is the only LEGACY_COMMENT there."""
    if index < 1 or not _is_legacy_comment(lines[index - 1]):
        return False
    return index < 2 or not _is_legacy_comment(lines[index - 2])


def _marker_region(lines: List[str], marker: str) -> Tuple[bool, Optional[Tuple[int, int]]]:
    begin = marker.replace("{mark}", "BEGIN")
    end = marker.replace("{mark}", "END")
    begins = [i for i, line in enumerate(lines) if line.rstrip("\r") == begin]
    ends = [i for i, line in enumerate(lines) if line.rstrip("\r") == end]
    if not begins and not ends:
        return True, None
    if len(begins) == 1 and len(ends) == 1 and begins[0] < ends[0]:
        return True, (begins[0], ends[0])
    return False, None


def _plan(content: str, match_lines: List[str], marker: str, user: str) -> Dict[str, Any]:
    if not isinstance(content, str) or not isinstance(marker, str) or not isinstance(user, str):
        raise TypeError("ostack_sshd_scan expects text arguments")
    if not user or "{mark}" not in marker:
        raise ValueError("ostack_sshd_scan needs a user and a marker with {mark}")
    lines = _lines(content)
    markers_ok, region = _marker_region(lines, marker)
    unmarked = [
        i
        for i, line in enumerate(lines)
        if _names_user(line, user) and (region is None or not region[0] <= i <= region[1])
    ]
    plan: Dict[str, Any] = {
        "markers_ok": markers_ok,
        "marked": 1 if region is not None else 0,
        "unmarked": len(unmarked),
        "action": ACTION_STOP,
        "start": -1,
    }
    if not markers_ok:
        return plan
    if not unmarked:
        plan["action"] = ACTION_BLOCKINFILE
        return plan
    if len(unmarked) != 1 or region is not None:
        return plan
    start = unmarked[0]
    block = lines[start:]
    while block and not block[-1].strip():
        block.pop()
    if [line.strip() for line in block] == [line.strip() for line in match_lines]:
        plan["action"] = ACTION_ADOPT
        plan["start"] = start
    return plan


def ostack_sshd_scan(
    content: str, match_lines: List[str], marker: str, user: str
) -> Dict[str, Any]:
    """Classify the Match blocks of ``user`` in sshd_config (see the module doc)."""
    plan = _plan(content, match_lines, marker, user)
    del plan["start"]
    return plan


def ostack_sshd_adopt(content: str, match_lines: List[str], marker: str, user: str) -> str:
    """New sshd_config text with the manual block replaced by the marked block."""
    plan = _plan(content, match_lines, marker, user)
    if plan["action"] != ACTION_ADOPT:
        raise ValueError("sshd_config has no Match block that can be adopted")
    lines = _lines(content)
    start = plan["start"]
    if _legacy_comment_above(lines, start):
        start -= 1
    head = lines[:start]
    block = [
        marker.replace("{mark}", "BEGIN"),
        *match_lines,
        marker.replace("{mark}", "END"),
    ]
    return "\n".join(head + block) + "\n"


def ostack_sshd_strip_legacy_comment(content: str, marker: str) -> str:
    """``content`` without LEGACY_COMMENT right above the marked block (see the module doc)."""
    if not isinstance(content, str) or not isinstance(marker, str):
        raise TypeError("ostack_sshd_strip_legacy_comment expects text arguments")
    if "{mark}" not in marker:
        raise ValueError("ostack_sshd_strip_legacy_comment needs a marker with {mark}")
    markers_ok, region = _marker_region(_lines(content), marker)
    if not markers_ok or region is None:
        return content
    # Same indices as _lines(): only a final empty element differs.
    lines = content.split("\n")
    begin = region[0]
    if not _legacy_comment_above(lines, begin):
        return content
    return "\n".join(lines[: begin - 1] + lines[begin:])


class FilterModule:
    """Ansible filter plugin entry point."""

    def filters(self) -> Dict[str, Any]:
        return {
            "ostack_sshd_scan": ostack_sshd_scan,
            "ostack_sshd_adopt": ostack_sshd_adopt,
            "ostack_sshd_strip_legacy_comment": ostack_sshd_strip_legacy_comment,
        }
