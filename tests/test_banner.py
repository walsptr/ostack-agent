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
    """``err`` without the full banner right before the ready line (asserted present once)."""
    from ostack_agent import __version__, agent_app

    if agent_app.CHAT_READY not in err:
        assert ASCII_ART[0] not in err, err
        return err
    index = err.index(agent_app.CHAT_READY)
    size = len(ASCII_ART) + 3
    assert index >= size, err
    block = err[index - size : index]
    assert block[: len(ASCII_ART)] == list(ASCII_ART), err
    assert block[-3] == f"ostack-agent {__version__}", err
    assert block[-2].startswith("platform: "), err
    assert block[-1] == tips, err
    rest = err[: index - size] + err[index:]
    assert ASCII_ART[0] not in rest, err
    return rest
