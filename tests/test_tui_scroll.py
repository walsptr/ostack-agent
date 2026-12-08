"""Tests of the pure scroll model of the full-screen chat (``tui/scroll.py``)."""

import ast
from pathlib import Path
from typing import Any

import pytest

from ostack_agent.tui import scroll as scroll_mod
from ostack_agent.tui.scroll import (
    PAGE_ROWS_FALLBACK,
    SCROLL_MARKER,
    ChatScroll,
    marker_line,
)

SCROLL = Path(__file__).resolve().parent.parent / "src" / "ostack_agent" / "tui" / "scroll.py"
BAD_VALUES = (-1, -100, 0, True, False, None, "3", 2.5, float("nan"), object())
# 0 rows is a valid total.
BAD_TOTALS = tuple(v for v in BAD_VALUES if not (type(v) is int and v == 0))


def _scrolled(total: int = 100, page: int = 1, up: int = 10) -> ChatScroll:
    s = ChatScroll()
    s.update(total, page)
    s.page_up(up)
    return s


def test_initial_state_follows() -> None:
    s = ChatScroll()
    assert s.follow is True and s.position == 0 and s.total == 0
    assert s.has_new is False and s.at_top is False


def test_follow_keeps_the_last_row() -> None:
    s = ChatScroll()
    s.update(5)
    assert s.position == 4 and s.follow
    s.update(50)
    assert s.position == 49 and s.follow and not s.has_new


def test_update_zero_rows() -> None:
    s = ChatScroll()
    s.update(0)
    assert s.position == 0 and s.follow
    for op in (s.line_up, s.top, lambda: s.page_up(5), s.line_down, s.bottom):
        op()
        assert s.position == 0 and s.follow and not s.has_new


def test_page_up_and_down() -> None:
    s = ChatScroll()
    s.update(100)
    s.page_up(30)
    assert not s.follow and s.position == 69
    s.page_up(30)
    assert s.position == 39
    s.page_down(10)
    assert s.position == 49 and not s.follow
    s.page_down(1000)
    assert s.follow and s.position == 99


def test_line_up_and_down() -> None:
    s = ChatScroll()
    s.update(10)
    s.line_up()
    assert s.position == 8 and not s.follow
    s.line_up()
    s.line_down()
    assert s.position == 8 and not s.follow
    # Down to the last row follows again.
    s.line_down()
    assert s.position == 9 and s.follow


def test_line_down_while_following_does_nothing() -> None:
    s = ChatScroll()
    s.update(10)
    s.line_down()
    s.page_down(3)
    assert s.position == 9 and s.follow


def test_clamp_to_zero() -> None:
    s = _scrolled(total=20, up=5)
    s.page_up(1000)
    assert s.position == 0 and not s.follow
    s.line_up()
    assert s.position == 0


def test_top_and_bottom() -> None:
    s = ChatScroll()
    s.update(100, 20)
    s.top()
    assert not s.follow and s.position == 19 and s.at_top
    s.bottom()
    assert s.follow and s.position == 99 and not s.at_top


def test_page_floor_keeps_a_full_top_page() -> None:
    s = ChatScroll()
    s.update(100, 20)
    s.page_up(95)
    # Never below the last row of the top page: every move shows a change.
    assert s.position == 19 and s.at_top
    s.line_down()
    assert s.position == 20 and not s.at_top


def test_everything_fits_on_one_page_never_scrolls() -> None:
    s = ChatScroll()
    s.update(10, 30)
    s.page_up(5)
    assert s.follow and s.position == 9
    s.line_up()
    s.top()
    assert s.follow and s.position == 9 and not s.has_new


def test_added_rows_never_move_the_position_while_scrolled_up() -> None:
    s = _scrolled(total=100, page=10, up=30)
    assert s.position == 69 and not s.has_new
    for total in (101, 150, 400):
        s.update(total, 10)
        assert s.position == 69 and not s.follow
    assert s.has_new


def test_has_new_only_when_rows_added_after_leaving() -> None:
    s = ChatScroll()
    s.update(100)
    assert not s.has_new
    s.update(120)
    assert not s.has_new  # following: no marker
    s.line_up()
    assert not s.has_new
    s.update(120)
    assert not s.has_new
    s.update(121)
    assert s.has_new
    # Moving while scrolled up keeps the marker.
    s.line_up()
    assert s.has_new
    s.bottom()
    assert not s.has_new and s.follow and s.position == 120


def test_moving_down_to_the_last_row_clears_the_marker() -> None:
    s = _scrolled(total=50, up=5)
    s.update(60)
    assert s.has_new
    s.page_down(100)
    assert s.follow and not s.has_new and s.position == 59


def test_total_shrinks_clamps_and_follows_at_the_last_row() -> None:
    s = _scrolled(total=100, up=50)
    assert s.position == 49
    s.update(60)
    assert s.position == 49 and not s.follow
    s.update(10)  # e.g. a collapsed tool block
    assert s.position == 9 and s.follow and not s.has_new
    s.update(30)
    assert s.position == 29 and s.follow


def test_shrink_then_grow_while_scrolled_up_counts_new_rows() -> None:
    s = _scrolled(total=100, up=60)
    s.update(80)
    assert not s.has_new
    s.update(81)
    assert s.has_new


def test_reset_after_clear() -> None:
    s = _scrolled(total=100, up=60)
    s.update(130)
    assert s.has_new
    s.reset()
    assert s.follow and s.position == 0 and s.total == 0 and not s.has_new
    s.update(12)  # /clear: only the banner and a few lines left
    assert s.follow and s.position == 11


@pytest.mark.parametrize("bad", BAD_VALUES)
def test_invalid_page_counts_as_one(bad: Any) -> None:
    s = ChatScroll()
    s.update(100, bad)
    s.page_up(bad)
    assert s.position == 98
    s.page_down(bad)
    assert s.follow and s.position == 99


@pytest.mark.parametrize("bad", BAD_TOTALS)
def test_invalid_total_keeps_the_last_total(bad: Any) -> None:
    s = ChatScroll()
    s.update(40)
    s.update(bad)
    assert s.total == 40 and s.position == 39
    s.line_up()
    s.update(bad, bad)
    assert s.total == 40 and s.position == 38


def test_huge_values_do_not_raise() -> None:
    s = ChatScroll()
    s.update(10**30, 10**25)
    s.page_up(10**40)
    assert s.position == 10**25 - 1
    s.page_down(10**40)
    assert s.follow and s.position == 10**30 - 1


def test_marker_line_ascii_and_cut_to_width() -> None:
    assert SCROLL_MARKER.isascii() and SCROLL_MARKER.isprintable()
    assert "End" in SCROLL_MARKER
    assert marker_line(200) == SCROLL_MARKER
    assert marker_line(5) == SCROLL_MARKER[:5]
    assert marker_line(1) == SCROLL_MARKER[:1]
    for bad in (0, -3, True, None, "9"):
        assert marker_line(bad) == SCROLL_MARKER[: scroll_mod.DEFAULT_COLUMNS]


def test_page_rows_fallback_is_positive() -> None:
    assert isinstance(PAGE_ROWS_FALLBACK, int) and PAGE_ROWS_FALLBACK > 0


def test_scroll_module_is_pure_stdlib_and_ascii() -> None:
    source = SCROLL.read_text(encoding="utf-8")
    assert source.isascii()
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"typing"}, imported


def test_every_tui_module_is_ascii() -> None:
    for path in SCROLL.parent.glob("*.py"):
        assert path.read_text(encoding="utf-8").isascii(), path.name
