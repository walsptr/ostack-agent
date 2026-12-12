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
    SLASH_COMMANDS,
    SLASH_HINT_NONE,
    SLASH_HINT_TAB,
    InputHistory,
    input_rows,
    slash_completions,
    slash_hint,
    tab_completion,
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


@pytest.mark.parametrize(
    "text, completed, candidates",
    [
        ("/he", "/help", ["/help"]),
        ("/c", None, ["/clear", "/copy"]),
        ("/cl", "/clear", ["/clear"]),
        ("/co", "/copy", ["/copy"]),
        ("/e", "/ex", ["/export", "/exit"]),
        ("/ex", None, ["/export", "/exit"]),
        ("/exp", "/export", ["/export"]),
        ("/", None, list(SLASH_COMMANDS)),
        ("/help", None, ["/help"]),
        ("/nope", None, []),
        ("question", None, []),
        ("", None, []),
    ],
)
def test_tab_completion(text: str, completed: object, candidates: List[str]) -> None:
    assert tab_completion(text) == (completed, candidates)


# --------------------------------------------------------------------------
# slash hint line
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("/", "/help /clear /export /model /exit /quit /copy  (Tab completes)"),
        ("/c", "/clear /copy  (Tab completes)"),
        ("/copy", "/copy  (Tab completes)"),
        ("/copy x.md", None),
        ("/e", "/export /exit  (Tab completes)"),
        ("/ex", "/export /exit  (Tab completes)"),
        ("/exit", "/exit  (Tab completes)"),
        ("/zz", "no matching command; /help lists commands"),
        ("/HELP", "no matching command; /help lists commands"),
        ("/help x", None),
        ("/help ", None),
        ("/\n", None),
        ("/he\t", None),
        ("why is server web-01 in ERROR?", None),
        ("why /he", None),
        ("", None),
    ],
)
def test_slash_hint(text: str, expected: object) -> None:
    assert slash_hint(text, 200) == expected


def test_slash_hint_fixed_texts() -> None:
    assert SLASH_HINT_TAB == "  (Tab completes)"
    assert SLASH_HINT_NONE == "no matching command; /help lists commands"


@pytest.mark.parametrize("text", [None, 1, b"/", ["/"]])
def test_slash_hint_non_text(text: object) -> None:
    assert slash_hint(text, 80) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("columns", [0, -1, True, False, 1.5, "80", None])
def test_slash_hint_odd_columns(columns: object) -> None:
    assert slash_hint("/", columns) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("columns", [1, 5, 13, 30])
def test_slash_hint_cut_to_columns(columns: int) -> None:
    full = slash_hint("/", 1000)
    assert full is not None
    cut = slash_hint("/", columns)
    assert cut == full[:columns] and len(cut) == columns
    assert slash_hint("/zz", 7) == SLASH_HINT_NONE[:7]


@pytest.mark.parametrize("text", ["/LEAKMARK", "/eLEAKMARK", "/zz-LEAKMARK\x1b[31m"])
def test_slash_hint_never_echoes_the_input(text: str) -> None:
    hint = slash_hint(text, 500)
    assert hint == SLASH_HINT_NONE
    assert "LEAKMARK" not in hint


@pytest.mark.parametrize("text", ["/", "/e", "/q", "/zz", "/exit"])
def test_slash_hint_printable_ascii(text: str) -> None:
    hint = slash_hint(text, 500)
    assert hint and hint.isascii() and hint.isprintable()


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
