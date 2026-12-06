"""Unit tests for node-wrapper/filter_plugins/ostack_sshd.py (M5.1 R3-4).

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


def _scan(content: str) -> Dict[str, Any]:
    return F.ostack_sshd_scan(content, LINES, MARKER, USER)


def _adopt(content: str) -> str:
    return F.ostack_sshd_adopt(content, LINES, MARKER, USER)


def test_filter_module_exports_both_filters() -> None:
    filters = F.FilterModule().filters()
    assert filters == {
        "ostack_sshd_scan": F.ostack_sshd_scan,
        "ostack_sshd_adopt": F.ostack_sshd_adopt,
    }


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
    assert plan == {"markers_ok": True, "marked": 0, "unmarked": unmarked, "action": "stop"}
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
