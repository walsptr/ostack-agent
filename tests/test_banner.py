"""Tests for the pure launch banner ``ostack_agent.tui.banner``."""

import ast
from pathlib import Path
from typing import List

import pytest

from ostack_agent.tui import banner
from ostack_agent.tui.banner import ASCII_ART, DEFAULT_COLUMNS, FULL_COLUMNS, banner_lines

ROOT = Path(__file__).resolve().parent.parent
BANNER = ROOT / "src" / "ostack_agent" / "tui" / "banner.py"
STATUS = "platform: rhosp | cloud: - | provider: openai-compat | model: fake-model"
TIPS = "/help for commands, /exit to leave"


def _has_control(text: str) -> bool:
    return any(not ch.isprintable() for ch in text)


def test_ascii_art_is_locked() -> None:
    assert len(ASCII_ART) >= 3
    for line in ASCII_ART:
        assert isinstance(line, str) and line
        assert line.isascii()
        assert len(line) <= 79
        assert line == line.rstrip()
        assert not _has_control(line)


def test_full_banner_at_80_columns_and_more() -> None:
    for columns in (80, 120):
        lines = banner_lines("1.2.3", STATUS, columns, TIPS)
        assert lines == list(ASCII_ART) + ["ostack-agent 1.2.3", STATUS, TIPS]


def test_compact_banner_below_80_columns() -> None:
    lines = banner_lines("1.2.3", STATUS, 79, TIPS)
    assert lines == ["ostack-agent 1.2.3", STATUS[:79], TIPS]
    assert not any(art in lines for art in ASCII_ART)


def test_threshold_constants() -> None:
    assert FULL_COLUMNS == 80 and DEFAULT_COLUMNS == 80


@pytest.mark.parametrize("columns", list(range(1, 201)))
def test_no_line_wider_than_the_terminal(columns: int) -> None:
    long_status = "s" * 300
    lines = banner_lines("9.9.9", long_status, columns, "t" * 300)
    assert lines
    assert all(len(line) <= columns for line in lines)
    assert (ASCII_ART[0][:columns] in lines) is (columns >= 80)


def test_tiny_widths_cut_every_line() -> None:
    assert banner_lines("0.1.0", "abc", 1, "xyz") == ["o", "a", "x"]
    assert banner_lines("0.1.0", "abc", 10, "xyz") == ["ostack-age", "abc", "xyz"]


@pytest.mark.parametrize("columns", [0, -1, -80, True, False, 80.0, "80", None, 1.5])
def test_invalid_columns_count_as_80(columns) -> None:
    assert banner_lines("1", STATUS, columns, TIPS) == banner_lines("1", STATUS, 80, TIPS)


@pytest.mark.parametrize("name", ["version", "status", "tips"])
@pytest.mark.parametrize("value", [None, 1, b"x", ["x"]])
def test_non_string_text_raises(name: str, value) -> None:
    kw = {"version": "1", "status": "s", "tips": "t"}
    kw[name] = value
    with pytest.raises(TypeError):
        banner_lines(kw["version"], kw["status"], 100, kw["tips"])


def test_control_characters_never_pass() -> None:
    nasty = "a\x1b[31mb\nc\rd\te\x07f\x00g‮h\x9bi j"
    for columns in (20, 79, 80, 200):
        lines = banner_lines(nasty, nasty, columns, nasty)
        for line in lines:
            assert not _has_control(line), repr(line)
            for bad in ("\n", "\r", "\t", "\x1b", "\x9b"):
                assert bad not in line
    compact = banner_lines("v", "a\nb", 79, "c\x1b[0md")
    assert compact == ["ostack-agent v", "a b", "c [0md"]


def test_banner_module_is_pure() -> None:
    tree = ast.parse(BANNER.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"typing"}, imported
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("open", "print", "eval", "exec", "__import__")
    assert "\\x1b" not in BANNER.read_text(encoding="utf-8")
    assert banner.PRODUCT == "ostack-agent"


# --------------------------------------------------------------------------
# helper for the line-based chat tests
# --------------------------------------------------------------------------

# The width the chat test helpers inject: the full banner.
CHAT_COLUMNS = 100


def strip_banner(err: List[str], tips: str) -> List[str]:
    """``err`` without the full banner, which ends with the one ``tips`` line.

    The banner holds the ``credential:`` line of the chat (conftest's probe
    answers None: the unreadable line). The tips line is asserted present
    once (M5.5 R4-d: no second ready line repeats it).
    """
    from ostack_agent import __version__

    if tips not in err:
        assert ASCII_ART[0] not in err, err
        return err
    assert err.count(tips) == 1, err
    end = err.index(tips) + 1
    size = len(ASCII_ART) + 4
    assert end >= size, err
    block = err[end - size : end]
    assert block[: len(ASCII_ART)] == list(ASCII_ART), err
    assert block[-4] == f"ostack-agent {__version__}", err
    assert block[-3].startswith("platform: "), err
    # The credential line (M5.5 R4-e5b): one fixed line from the probe.
    assert block[-2].startswith("credential: "), err
    assert block[-1] == tips, err
    rest = err[: end - size] + err[end:]
    assert ASCII_ART[0] not in rest, err
    assert not any("/help" in line and "/exit" in line for line in rest), err
    return rest


# --------------------------------------------------------------------------
# credential line (M5.5 R4-e5b)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("columns", [1, 10, 79, 80, 120, 0, -3, True, None])
def test_credential_none_is_the_old_banner(columns):
    old = banner_lines("1.2.3", STATUS, columns, TIPS)
    assert banner_lines("1.2.3", STATUS, columns, TIPS, None) == old
    assert banner_lines("1.2.3", STATUS, columns, TIPS, credential=None) == old


@pytest.mark.parametrize("columns", [40, 79, 80, 120])
def test_credential_is_one_line_right_after_the_status(columns):
    line = "credential: admin (read-only enforced by ostack-agent)"
    old = banner_lines("1.2.3", STATUS, columns, TIPS)
    new = banner_lines("1.2.3", STATUS, columns, TIPS, line)
    assert len(new) == len(old) + 1
    index = new.index(STATUS[:columns])
    assert new[index + 1] == line[:columns]
    assert new[: index + 1] == old[: index + 1] and new[index + 2 :] == old[index + 1 :]


def test_credential_is_cleaned_and_cut():
    lines = banner_lines("1", "s", 10, "t", "cred\x1b[31m\nx" + "y" * 50)
    assert lines == ["ostack-age", "s", "cred [31m ", "t"]


@pytest.mark.parametrize("bad", [b"credential", 1, ["credential"], object(), False])
def test_credential_must_be_a_string_or_none(bad):
    with pytest.raises(TypeError, match="banner credential must be a string"):
        banner_lines("1", STATUS, 80, TIPS, bad)
