"""Tests of the pure TUI input helpers (``ostack_agent.tui.input``)."""

import ast
import re
from pathlib import Path
from typing import List

import pytest

from ostack_agent import agent_app
from ostack_agent.tui import input as input_mod
from ostack_agent.tui.controller import COPY_HELP
from ostack_agent.tui.input import (
    HISTORY_MAX,
    INPUT_MAX_ROWS,
    INPUT_PLACEHOLDER,
    MENU_MARK,
    MENU_PAD,
    SLASH_COMMANDS,
    SLASH_DESCRIPTIONS,
    SLASH_HINT_NONE,
    InputHistory,
    input_rows,
    menu_choice,
    menu_move,
    slash_completions,
    slash_menu,
)
from ostack_agent.tui.view import (
    CLEAR_COMMAND,
    COPY_COMMAND,
    EXIT_COMMANDS,
    EXPORT_COMMAND,
    HELP_COMMAND,
    MODEL_COMMAND,
)
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
TUI = ROOT / "src" / "ostack_agent" / "tui"
INPUT = TUI / "input.py"

# --------------------------------------------------------------------------
# history
# --------------------------------------------------------------------------


def _walk_up(history: InputHistory, current: str = "") -> List[str]:
    seen = []
    text = history.previous(current)
    while text is not None:
        seen.append(text)
        text = history.previous(text)
    return seen


def test_history_constants() -> None:
    assert HISTORY_MAX == 200
    assert 5 <= INPUT_MAX_ROWS <= 8


def test_history_up_newest_first_then_down_back_to_draft() -> None:
    h = InputHistory()
    for text in ("q1", "q2", "/help"):
        assert h.add(text) is True
    assert h.entries == ("q1", "q2", "/help")
    assert h.previous("draft") == "/help"
    assert h.previous("/help") == "q2"
    assert h.previous("q2") == "q1"
    assert h.previous("q1") is None  # the oldest: the input is kept
    assert h.following() == "q2"
    assert h.following() == "/help"
    assert h.following() == "draft"
    assert h.following() is None  # no longer navigating
    assert h.previous("") == "/help"


def test_history_empty_has_nothing() -> None:
    h = InputHistory()
    assert h.previous("x") is None
    assert h.following() is None


@pytest.mark.parametrize("blank", ["", " ", "\n", " \t\n "])
def test_history_skips_blank(blank: str) -> None:
    h = InputHistory()
    assert h.add(blank) is False
    assert h.entries == ()


def test_history_no_consecutive_duplicates() -> None:
    h = InputHistory()
    assert h.add("q") is True
    assert h.add("q") is False
    assert h.add("other") is True
    assert h.add("q") is True
    assert h.entries == ("q", "other", "q")


def test_history_keeps_multiline_entry_whole() -> None:
    h = InputHistory()
    h.add("line one\nline two")
    assert h.previous("") == "line one\nline two"


def test_history_is_bounded() -> None:
    h = InputHistory()
    for index in range(HISTORY_MAX + 25):
        h.add(f"q{index}")
    assert len(h.entries) == HISTORY_MAX
    assert h.entries[0] == "q25"
    assert h.entries[-1] == f"q{HISTORY_MAX + 24}"
    small = InputHistory(limit=2)
    for text in ("a", "b", "c"):
        small.add(text)
    assert _walk_up(small) == ["c", "b"]


def test_history_add_restarts_navigation() -> None:
    h = InputHistory()
    h.add("q1")
    h.add("q2")
    assert h.previous("") == "q2"
    assert h.previous("q2") == "q1"
    h.add("q1 again")
    assert h.previous("") == "q1 again"


@pytest.mark.parametrize("limit", [0, -1, True, "5", None])
def test_history_bad_limit(limit: object) -> None:
    with pytest.raises(ValueError):
        InputHistory(limit=limit)  # type: ignore[arg-type]


def test_history_non_text_is_ignored() -> None:
    h = InputHistory()
    assert h.add(None) is False  # type: ignore[arg-type]
    h.add("q")
    assert h.previous(None) == "q"  # type: ignore[arg-type]
    assert h.following() == ""


# --------------------------------------------------------------------------
# slash completion
# --------------------------------------------------------------------------


def test_slash_commands_match_the_view_commands() -> None:
    known = {
        HELP_COMMAND,
        CLEAR_COMMAND,
        EXPORT_COMMAND,
        MODEL_COMMAND,
        *EXIT_COMMANDS,
        COPY_COMMAND,
    }
    assert set(SLASH_COMMANDS) == known
    assert len(SLASH_COMMANDS) == len(known)


@pytest.mark.parametrize("help_lines", [agent_app.CHAT_HELP, agent_app.CLAUDE_CHAT_HELP])
def test_slash_commands_in_sync_with_help(help_lines: tuple) -> None:
    # The full-screen /help: the shared help plus the one /copy line.
    in_help = []
    for line in help_lines + (COPY_HELP,):
        in_help.extend(re.findall(r"(?<![\w.])/[a-z]+", line))
    assert set(in_help) == set(SLASH_COMMANDS)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/he", ["/help"]),
        ("/help", ["/help"]),
        ("/e", ["/export", "/exit"]),
        ("/ex", ["/export", "/exit"]),
        ("/q", ["/quit"]),
        ("/c", ["/clear", "/copy"]),
        ("/co", ["/copy"]),
        ("/", list(SLASH_COMMANDS)),
        ("/x", []),
        ("/HELP", []),
        ("", []),
        ("help", []),
        ("why /he", []),
        ("/export ", []),
        ("/export x.md", []),
        ("/he\nmore", []),
        ("/he\t", []),
    ],
)
def test_slash_completions(text: str, expected: List[str]) -> None:
    assert slash_completions(text) == expected


def test_slash_completions_non_text() -> None:
    assert slash_completions(None) == []  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# slash menu
# --------------------------------------------------------------------------


def _commands(rows):
    return [line[len(MENU_MARK) :].split()[0] for _, line in rows]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/", list(SLASH_COMMANDS)),
        ("/c", ["/clear", "/copy"]),
        ("/copy", ["/copy"]),
        ("/e", ["/export", "/exit"]),
        ("/ex", ["/export", "/exit"]),
        ("/exit", ["/exit"]),
    ],
)
def test_slash_menu_rows(text: str, expected: List[str]) -> None:
    rows = slash_menu(text, 200)
    assert rows is not None
    assert _commands(rows) == expected
    assert [chosen for chosen, _ in rows] == [True] + [False] * (len(expected) - 1)
    assert rows[0][1].startswith(MENU_MARK)
    assert all(line.startswith(MENU_PAD) for _, line in rows[1:])
    for (_, line), command in zip(rows, expected):
        assert line.endswith("  " + SLASH_DESCRIPTIONS[command])


def test_slash_menu_layout_is_aligned() -> None:
    rows = slash_menu("/", 200)
    assert rows is not None
    starts = {line.index(SLASH_DESCRIPTIONS[cmd]) for (_, line), cmd in zip(rows, SLASH_COMMANDS)}
    assert len(starts) == 1


@pytest.mark.parametrize(
    "text",
    ["/copy x.md", "/help x", "/help ", "/\n", "/he\t", "why is server web-01?", "why /he", ""],
)
def test_slash_menu_none(text: str) -> None:
    assert slash_menu(text, 200) is None
    assert menu_choice(text) is None
    assert menu_move(text, 3, 1) == 0


@pytest.mark.parametrize("text", ["/zz", "/HELP", "/LEAKMARK", "/zz-LEAKMARK\x1b[31m"])
def test_slash_menu_no_match_never_echoes(text: str) -> None:
    assert slash_menu(text, 500) == [(False, SLASH_HINT_NONE)]
    assert menu_choice(text) is None
    assert SLASH_HINT_NONE == "no matching command; /help lists commands"


def test_slash_menu_selection_wraps() -> None:
    rows = slash_menu("/e", 200, 1)
    assert rows is not None and [c for c, _ in rows] == [False, True]
    assert slash_menu("/e", 200, 3) == rows
    assert slash_menu("/e", 200, -1) == rows
    assert menu_choice("/e", 0) == "/export"
    assert menu_choice("/e", 1) == "/exit"
    assert menu_choice("/e", 2) == "/export"
    assert menu_move("/e", 0, 1) == 1
    assert menu_move("/e", 1, 1) == 0
    assert menu_move("/e", 0, -1) == 1
    assert menu_move("/", 0, -1) == len(SLASH_COMMANDS) - 1


@pytest.mark.parametrize("selected", [True, None, "1", 1.5])
def test_slash_menu_odd_selection_is_the_first(selected: object) -> None:
    assert menu_choice("/e", selected) == "/export"  # type: ignore[arg-type]
    assert menu_move("/e", selected, 1) == 1  # type: ignore[arg-type]
    assert menu_move("/e", 0, True) == 0  # type: ignore[arg-type]


@pytest.mark.parametrize("text", [None, 1, b"/", ["/"]])
def test_slash_menu_non_text(text: object) -> None:
    assert slash_menu(text, 80) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("columns", [0, -1, True, False, 1.5, "80", None])
def test_slash_menu_odd_columns(columns: object) -> None:
    assert slash_menu("/", columns) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("columns", [1, 5, 13, 30])
def test_slash_menu_cut_to_columns(columns: int) -> None:
    full = slash_menu("/", 1000)
    cut = slash_menu("/", columns)
    assert full is not None and cut is not None
    assert [line for _, line in cut] == [line[:columns] for _, line in full]
    assert slash_menu("/zz", 7) == [(False, SLASH_HINT_NONE[:7])]


def test_slash_menu_printable_ascii() -> None:
    for text in ("/", "/e", "/q", "/zz", "/exit"):
        for _, line in slash_menu(text, 500) or []:
            assert line.isascii() and line.isprintable()
    assert set(SLASH_DESCRIPTIONS) == set(SLASH_COMMANDS)


# --------------------------------------------------------------------------
# input height and placeholder
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, rows",
    [("", 1), ("one", 1), ("a\nb", 2), ("a\n", 2), ("\n" * 3, 4), ("\n" * 50, INPUT_MAX_ROWS)],
)
def test_input_rows(text: str, rows: int) -> None:
    assert input_rows(text) == rows


def test_input_rows_non_text() -> None:
    assert input_rows(None) == 1  # type: ignore[arg-type]


def test_placeholder_is_fixed_ascii_and_fictitious() -> None:
    assert INPUT_PLACEHOLDER == 'Ask about your cloud, e.g. "why is server web-01 in ERROR?"'
    assert INPUT_PLACEHOLDER.isascii() and INPUT_PLACEHOLDER.isprintable()
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", INPUT_PLACEHOLDER)


# --------------------------------------------------------------------------
# isolation: pure, memory only
# --------------------------------------------------------------------------


def test_input_module_is_pure() -> None:
    names = _imported_modules(INPUT)
    assert {n.split(".")[0] for n in names} <= {"typing"}
    tree = ast.parse(INPUT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("open", "eval", "exec", "__import__"), node.func.id
    assert input_mod.__doc__


def test_no_file_history_in_tui() -> None:
    for path in TUI.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "FileHistory" not in text, path.name
        for name in _imported_modules(path):
            assert not name.endswith("history") or name.split(".")[0] != "prompt_toolkit", name
