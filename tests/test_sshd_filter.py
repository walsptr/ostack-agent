"""Unit tests for node-wrapper/filter_plugins/ostack_sshd.py (M5.1 R3-4, R3-5).

The filters decide whether install.yml adds the marked Match block
(blockinfile), adopts the manual block of INSTALL.md step 4 (adopt) or stops
before any change (stop), and whether uninstall.yml may run. Pure Python,
sample sshd_config contents only, no Ansible needed.
"""

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
FILTER_FILE = ROOT / "node-wrapper" / "filter_plugins" / "ostack_sshd.py"
VARS_FILE = ROOT / "node-wrapper" / "install-vars.yml"


class _VarsLoader(yaml.SafeLoader):
    """SafeLoader that also accepts Ansible's ``!unsafe`` tag on scalars."""


_VarsLoader.add_constructor("!unsafe", lambda loader, node: loader.construct_scalar(node))


def _load_filter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ostack_sshd_filter", FILTER_FILE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


F = _load_filter()


def _vars() -> Dict[str, Any]:
    with VARS_FILE.open(encoding="utf-8") as handle:
        data = yaml.load(handle, Loader=_VarsLoader)  # noqa: S506 - SafeLoader subclass
    assert isinstance(data, dict)
    return data


V = _vars()
LINES: List[str] = V["ostack_sshd_match_lines"]
MARKER: str = V["ostack_sshd_marker"]
USER: str = V["ostack_ro_user"]
HEAD = "# sample\nPort 22\nPasswordAuthentication no\nUsePAM yes\n"
MANUAL = "\n".join(LINES) + "\n"
BEGIN = MARKER.replace("{mark}", "BEGIN")
END = MARKER.replace("{mark}", "END")
MARKED = "\n".join([BEGIN, *LINES, END]) + "\n"
COMMENT = "# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)"


def _scan(content: str) -> Dict[str, Any]:
    return F.ostack_sshd_scan(content, LINES, MARKER, USER)


def _adopt(content: str) -> str:
    return F.ostack_sshd_adopt(content, LINES, MARKER, USER)


def test_filter_module_exports_both_filters() -> None:
    filters = F.FilterModule().filters()
    assert filters == {
        "ostack_sshd_scan": F.ostack_sshd_scan,
        "ostack_sshd_adopt": F.ostack_sshd_adopt,
        "ostack_sshd_strip_legacy_comment": F.ostack_sshd_strip_legacy_comment,
    }
    assert F.LEGACY_COMMENT == COMMENT


def test_filter_has_no_ansible_or_process_imports() -> None:
    text = FILTER_FILE.read_text(encoding="utf-8")
    for word in ("import ansible", "from ansible", "subprocess", "os.system", "open("):
        assert word not in text, word


def test_lab_block_matches_install_vars() -> None:
    # The last three lines seen in the lab diff context of round 3.
    assert [line.strip() for line in LINES[-3:]] == [
        "X11Forwarding no",
        "PermitTunnel no",
        "PermitUserRC no",
    ]
    assert LINES[0] == "Match User ostack-ro"


@pytest.mark.parametrize(
    "content",
    (
        "",
        HEAD,
        HEAD + "Match User backup\n    X11Forwarding no\n",
        HEAD + "# Match User ostack-ro\n",
        HEAD + "Match User ostack-ro-old\n    PermitTTY no\n",
        HEAD + "Match User xostack-ro\n",
    ),
)
def test_no_block_means_blockinfile(content: str) -> None:
    assert _scan(content) == {
        "markers_ok": True,
        "marked": 0,
        "unmarked": 0,
        "wildcard": 0,
        "action": "blockinfile",
    }


@pytest.mark.parametrize(
    "content",
    (
        HEAD + MARKED,
        HEAD + MARKED + "\n",
        # Not last: blockinfile keeps it, the last-block check of install.yml stops.
        HEAD + MARKED + "Banner none\n",
        # Different lines inside the markers: blockinfile rewrites them.
        HEAD + BEGIN + "\nMatch User ostack-ro\n" + END + "\n",
    ),
)
def test_marked_block_means_blockinfile(content: str) -> None:
    assert _scan(content) == {
        "markers_ok": True,
        "marked": 1,
        "unmarked": 0,
        "wildcard": 0,
        "action": "blockinfile",
    }


@pytest.mark.parametrize(
    "tail",
    (
        MANUAL,
        MANUAL + "\n\n",
        MANUAL + "  \n\t\n",
        MANUAL.rstrip("\n"),
        # Different indentation and trailing spaces only.
        "\n".join(line.strip() + "  " for line in LINES) + "\n",
        "\n".join("\t" + line.strip() for line in LINES) + "\n",
        # CRLF line endings.
        "\r\n".join(LINES) + "\r\n",
    ),
)
def test_exact_last_manual_block_is_adopted(tail: str) -> None:
    content = HEAD + "\n" + tail
    assert _scan(content) == {
        "markers_ok": True,
        "marked": 0,
        "unmarked": 1,
        "wildcard": 0,
        "action": "adopt",
    }
    new = _adopt(content)
    # Every line before the block unchanged, then the marked block that
    # blockinfile itself writes, at the end of the file.
    assert new == HEAD + "\n" + MARKED
    after = _scan(new)
    assert after["action"] == "blockinfile" and after["marked"] == 1
    assert after["unmarked"] == 0


def test_adopted_text_keeps_head_bytes() -> None:
    head = "Port 22\r\n# comment {{ not a template }}\r\n\r\n"
    new = _adopt(head + MANUAL)
    assert new == head + MARKED


def test_manual_block_alone_is_adopted() -> None:
    assert _adopt(MANUAL) == MARKED


@pytest.mark.parametrize(
    ("content", "unmarked"),
    (
        # Different content: one line missing, one extra, one changed.
        (HEAD + "\n".join(LINES[:-1]) + "\n", 1),
        (HEAD + MANUAL + "    Banner none\n", 1),
        (HEAD + MANUAL.replace("PermitTTY no", "PermitTTY yes"), 1),
        (HEAD + MANUAL.replace("ForceCommand", "forcecommand"), 1),
        # A comment or a blank line inside the block.
        (HEAD + LINES[0] + "\n# added by hand\n" + "\n".join(LINES[1:]) + "\n", 1),
        (HEAD + LINES[0] + "\n\n" + "\n".join(LINES[1:]) + "\n", 1),
        # Not the last block: another Match block or a global line follows.
        (HEAD + MANUAL + "Match User backup\n    X11Forwarding no\n", 1),
        (HEAD + MANUAL + "Match all\n", 1),
        (HEAD + MANUAL + "# trailing comment\n", 1),
        # In the middle of the file.
        (MANUAL + HEAD, 1),
        # More than one.
        (HEAD + MANUAL + MANUAL, 2),
        # Other spellings that also name the user.
        (HEAD + MANUAL.replace("Match User", "match user"), 1),
        (HEAD + MANUAL.replace("Match User", "MATCH USER"), 1),
        (HEAD + MANUAL.replace("Match User ostack-ro", "Match User ostack-ro,backup"), 1),
        (HEAD + MANUAL.replace("Match User ostack-ro", "Match User=ostack-ro"), 1),
        (HEAD + MANUAL.replace("Match User ostack-ro", "Match=User ostack-ro"), 1),
        (HEAD + MANUAL.replace("Match User ostack-ro", "  Match Group x User ostack-ro"), 1),
        (HEAD + MANUAL.replace("Match User ostack-ro", "Match User !ostack-ro,*"), 1),
        (HEAD + MANUAL.replace("Match User ostack-ro", "Match User OSTACK-RO"), 1),
    ),
)
def test_other_unmarked_blocks_stop(content: str, unmarked: int) -> None:
    plan = _scan(content)
    wildcard = 1 if content.endswith("Match all\n") else 0
    assert plan == {
        "markers_ok": True,
        "marked": 0,
        "unmarked": unmarked,
        "wildcard": wildcard,
        "action": "stop",
    }
    with pytest.raises(ValueError):
        _adopt(content)


@pytest.mark.parametrize(
    "content",
    (
        # Marked and unmarked together, in either order.
        HEAD + MARKED + MANUAL,
        HEAD + MANUAL.replace("Match", "Match User backup\nMatch", 1) + MARKED,
        HEAD + MANUAL + MARKED,
    ),
)
def test_marked_and_unmarked_stop(content: str) -> None:
    plan = _scan(content)
    assert plan["action"] == "stop"
    assert plan["marked"] == 1 and plan["unmarked"] == 1
    with pytest.raises(ValueError):
        _adopt(content)


@pytest.mark.parametrize(
    "content",
    (
        HEAD + BEGIN + "\n" + MANUAL,
        HEAD + MANUAL + END + "\n",
        HEAD + END + "\n" + BEGIN + "\n",
        HEAD + MARKED + MARKED,
        HEAD + BEGIN + "\n" + MARKED,
    ),
)
def test_broken_markers_stop(content: str) -> None:
    plan = _scan(content)
    assert plan["markers_ok"] is False
    assert plan["action"] == "stop"
    with pytest.raises(ValueError):
        _adopt(content)


def test_adopt_refuses_the_other_actions() -> None:
    for content in (HEAD, HEAD + MARKED):
        with pytest.raises(ValueError):
            _adopt(content)


@pytest.mark.parametrize(
    ("args", "error"),
    (
        ((None, LINES, MARKER, USER), TypeError),
        ((HEAD, LINES, None, USER), TypeError),
        ((HEAD, LINES, MARKER, ""), ValueError),
        ((HEAD, LINES, "# no mark", USER), ValueError),
    ),
)
def test_bad_arguments_raise(args: Any, error: type) -> None:
    with pytest.raises(error):
        F.ostack_sshd_scan(*args)


# --- R3-5: the old manual comment line above the block ----------------------


def _strip(content: str) -> str:
    return F.ostack_sshd_strip_legacy_comment(content, MARKER)


@pytest.mark.parametrize(
    "comment",
    (COMMENT + "\n", COMMENT + "  \n", COMMENT + "\t\n", COMMENT + "\r\n", COMMENT + " \r\n"),
)
def test_adopt_removes_the_comment_right_above(comment: str) -> None:
    content = HEAD + "\n" + comment + MANUAL
    assert _scan(content) == _scan(HEAD + "\n" + MANUAL)
    assert _adopt(content) == HEAD + "\n" + MARKED


def test_adopt_removes_the_comment_of_a_file_with_only_the_block() -> None:
    assert _adopt(COMMENT + "\n" + MANUAL) == MARKED


@pytest.mark.parametrize(
    "above",
    (
        # Separated by a blank line.
        COMMENT + "\n\n",
        COMMENT + "\n  \n",
        # Other comments.
        COMMENT.upper() + "\n",
        "#" + COMMENT + "\n",
        COMMENT + " (old)\n",
        "# ostack-agent read-only wrapper\n",
        "  " + COMMENT + "\n",
        "# added by hand\n",
        # Twice: both stay (idempotent, unusual file left alone).
        COMMENT + "\n" + COMMENT + "\n",
    ),
)
def test_adopt_keeps_other_lines_above(above: str) -> None:
    content = HEAD + above + MANUAL
    assert _adopt(content) == HEAD + above + MARKED


def test_adopt_keeps_the_comment_elsewhere() -> None:
    content = COMMENT + "\n" + HEAD + "\n" + MANUAL
    assert _adopt(content) == COMMENT + "\n" + HEAD + "\n" + MARKED


def test_adopt_without_comment_is_unchanged() -> None:
    assert _adopt(HEAD + "\n" + MANUAL) == HEAD + "\n" + MARKED


def test_scan_ignores_the_comment() -> None:
    for content in (HEAD + COMMENT + "\n" + MARKED, HEAD + COMMENT + "\n"):
        assert _scan(content) == {
            "markers_ok": True,
            "marked": 1 if BEGIN in content else 0,
            "unmarked": 0,
            "wildcard": 0,
            "action": "blockinfile",
        }
    plan = _scan(HEAD + COMMENT + "\n" + MANUAL + MANUAL)
    assert plan["action"] == "stop" and plan["unmarked"] == 2
    with pytest.raises(ValueError):
        _adopt(HEAD + COMMENT + "\n" + MANUAL + MANUAL)


@pytest.mark.parametrize(
    ("content", "expected"),
    (
        (HEAD + COMMENT + "\n" + MARKED, HEAD + MARKED),
        (HEAD + COMMENT + " \r\n" + MARKED, HEAD + MARKED),
        (COMMENT + "\n" + MARKED, MARKED),
        # Lines after the block and CRLF elsewhere stay byte for byte.
        (
            "Port 22\r\n" + COMMENT + "\n" + MARKED + "Banner none",
            "Port 22\r\n" + MARKED + "Banner none",
        ),
    ),
)
def test_strip_removes_the_comment_above_begin(content: str, expected: str) -> None:
    assert _strip(content) == expected
    assert _strip(expected) == expected


@pytest.mark.parametrize(
    "content",
    (
        "",
        HEAD,
        HEAD + MARKED,
        HEAD + COMMENT + "\n",
        HEAD + COMMENT + "\n" + MANUAL,
        HEAD + COMMENT + "\n\n" + MARKED,
        HEAD + "#" + COMMENT + "\n" + MARKED,
        HEAD + COMMENT.lower() + "\n" + MARKED,
        HEAD + COMMENT + " extra\n" + MARKED,
        HEAD + COMMENT + "\n" + COMMENT + "\n" + MARKED,
        HEAD + MARKED + COMMENT + "\n",
        COMMENT + "\n" + HEAD + MARKED,
        # Broken markers: never touched.
        HEAD + COMMENT + "\n" + BEGIN + "\n" + MANUAL,
        HEAD + COMMENT + "\n" + MARKED + MARKED,
        HEAD + COMMENT + "\n" + END + "\n" + BEGIN + "\n",
    ),
)
def test_strip_keeps_other_text_identical(content: str) -> None:
    assert _strip(content) == content


def test_strip_is_idempotent() -> None:
    content = HEAD + COMMENT + "\n" + MARKED
    once = _strip(content)
    assert once != content
    assert _strip(once) == once


@pytest.mark.parametrize(
    ("args", "error"),
    (
        ((None, MARKER), TypeError),
        ((HEAD, None), TypeError),
        ((HEAD, "# no mark"), ValueError),
    ),
)
def test_strip_bad_arguments_raise(args: Any, error: type) -> None:
    with pytest.raises(error):
        F.ostack_sshd_strip_legacy_comment(*args)


# --- R3-4b: Match blocks with a wildcard or "all" that may apply -------------


@pytest.mark.parametrize(
    ("line", "wildcard"),
    (
        ("Match User ostack-*", 1),
        ("Match user ostack-?? ", 1),
        ("Match User o*", 1),
        ("Match User=ostack-*", 1),
        ("Match User backup,ostack-*", 1),
        ("Match User *,!backup", 1),
        ("Match Group wheel User ostack-*", 1),
        # Patterns are case-sensitive like sshd (fnmatch.fnmatchcase).
        ("Match User OSTACK-*", 0),
        ("Match all", 1),
        ("match ALL", 1),
        ("Match=all", 1),
        ("Match all\r", 1),
        # A negated item that matches wins; a list of only negations never matches.
        ("Match User ostack-*,!ostack-ro", 0),
        ("Match User !foo", 0),
        ("Match User !ostack-*", 0),
        ("Match User other-*", 0),
        ("Match User ostack-?", 0),
        ("Match User ostack-[r]o*", 0),
        # Other criteria cannot be evaluated from the file: not counted.
        ("Match Group wheel", 0),
        ("Match Host *", 0),
        ("Match Address 192.0.2.0/24", 0),
        ("Match LocalPort 22", 0),
        ("Match Group wheel User other-*", 0),
        # Comments never count.
        ("# Match all", 0),
        ("  #Match User ostack-*", 0),
    ),
)
def test_scan_counts_wildcard_match_lines(line: str, wildcard: int) -> None:
    plan = _scan(HEAD + line + "\n    PermitTTY no\n" + MARKED)
    assert plan["wildcard"] == wildcard
    if USER in line:
        # "!ostack-ro" names the user literally: unmarked (stop), not wildcard.
        assert plan["unmarked"] == 1 and plan["action"] == "stop"
        return
    assert plan == {
        "markers_ok": True,
        "marked": 1,
        "unmarked": 0,
        "wildcard": wildcard,
        "action": "blockinfile",
    }


def test_scan_counts_each_wildcard_line() -> None:
    content = HEAD + "Match all\n    X11Forwarding no\nMatch User ostack-*\n" + MARKED
    assert _scan(content)["wildcard"] == 2


def test_scan_ignores_wildcards_inside_the_marked_block() -> None:
    content = HEAD + BEGIN + "\nMatch all\nMatch User ostack-*\n" + END + "\n"
    plan = _scan(content)
    assert plan["wildcard"] == 0
    assert plan["action"] == "blockinfile" and plan["marked"] == 1


def test_scan_literal_user_stays_unmarked_not_wildcard() -> None:
    plan = _scan(HEAD + "Match User ostack-ro\n    PermitTTY no\n")
    assert plan["unmarked"] == 1 and plan["wildcard"] == 0
    assert plan["action"] == "stop"


def test_wildcard_never_changes_the_adoption() -> None:
    content = HEAD + "Match all\n    X11Forwarding no\n\n" + MANUAL
    plan = _scan(content)
    assert plan == {
        "markers_ok": True,
        "marked": 0,
        "unmarked": 1,
        "wildcard": 1,
        "action": "adopt",
    }
    assert _adopt(content) == HEAD + "Match all\n    X11Forwarding no\n\n" + MARKED


# --- R3-4b: CRLF files are adopted with an LF marked block -------------------

CRLF_HEAD = "# sample\r\nPort 22\r\n\r\nUsePAM yes\r\n"


@pytest.mark.parametrize("comment", ("", COMMENT + "\r\n"))
def test_crlf_manual_block_is_adopted_with_lf_block(comment: str) -> None:
    content = CRLF_HEAD + comment + "\r\n".join(LINES) + "\r\n"
    assert _scan(content)["action"] == "adopt"
    new = _adopt(content)
    # The head lines stay byte for byte (with their "\r"); the block is
    # written with LF, exactly as blockinfile writes it.
    assert new == CRLF_HEAD + MARKED
    assert new.startswith(CRLF_HEAD)
    # Idempotent at the filter level: blockinfile keeps the block.
    assert _scan(new) == {
        "markers_ok": True,
        "marked": 1,
        "unmarked": 0,
        "wildcard": 0,
        "action": "blockinfile",
    }


def test_crlf_strip_removes_only_the_old_comment() -> None:
    marked = "\r\n".join([BEGIN, *LINES, END]) + "\r\n"
    content = CRLF_HEAD + COMMENT + "\r\n" + marked + "Banner none\r\n"
    assert _strip(content) == CRLF_HEAD + marked + "Banner none\r\n"
