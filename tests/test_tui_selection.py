"""Tests of the pure mouse selection of the full-screen chat (R5-7)."""

import ast
from enum import Enum
from pathlib import Path
from typing import Any

import pytest

from ostack_agent.tui import selection as sel
from ostack_agent.tui.selection import (
    SELECT_END,
    SELECT_EXTEND,
    SELECT_START,
    STYLE_SELECTED,
    TextSelection,
    highlight,
    pad_empty_lines,
    selected_text,
    selection_event,
)

MODULE = Path(sel.__file__)


class _Type(Enum):
    MOUSE_DOWN = "MOUSE_DOWN"
    MOUSE_MOVE = "MOUSE_MOVE"
    MOUSE_UP = "MOUSE_UP"
    SCROLL_UP = "SCROLL_UP"


class _Button(Enum):
    LEFT = "LEFT"
    RIGHT = "RIGHT"
    NONE = "NONE"


class _Point:
    def __init__(self, x: Any, y: Any) -> None:
        self.x = x
        self.y = y


FRAGMENTS = [
    ("class:banner", "banner line"),
    ("", "\n"),
    ("", ""),
    ("", "\n"),
    ("class:prompt", "> "),
    ("class:user", "why"),
    ("", "\n"),
    ("class:answer", "the answer   "),
]


# -- selection_event -------------------------------------------------------------


@pytest.mark.parametrize(
    "event, button, expected",
    [
        (_Type.MOUSE_DOWN, _Button.LEFT, SELECT_START),
        (_Type.MOUSE_MOVE, _Button.LEFT, SELECT_EXTEND),
        (_Type.MOUSE_UP, _Button.LEFT, SELECT_END),
        (_Type.MOUSE_UP, _Button.NONE, SELECT_END),
        ("MOUSE_DOWN", "LEFT", SELECT_START),
        (_Type.MOUSE_DOWN, _Button.RIGHT, None),
        (_Type.MOUSE_MOVE, _Button.NONE, None),
        (_Type.SCROLL_UP, _Button.LEFT, None),
        (None, None, None),
        (1, object(), None),
    ],
)
def test_selection_event(event: Any, button: Any, expected: Any) -> None:
    assert selection_event(event, button) == expected


def test_selection_event_never_raises() -> None:
    class Broken:
        @property
        def value(self) -> str:
            raise RuntimeError("x")

    assert selection_event(Broken(), _Button.LEFT) is None
    assert selection_event(_Type.MOUSE_DOWN, Broken()) is None


# -- TextSelection ---------------------------------------------------------------


def test_drag_gives_an_ordered_span() -> None:
    s = TextSelection()
    assert s.span is None and not s.dragging
    s.start(_Point(5, 3))
    assert s.dragging and s.span is None
    s.extend(_Point(2, 1))  # backwards: reading order anyway
    assert s.span == ((1, 2), (3, 5))
    assert s.end(_Point(1, 1)) == ((1, 1), (3, 5))
    assert not s.dragging and s.span == ((1, 1), (3, 5))


def test_click_without_drag_selects_nothing_and_clears() -> None:
    s = TextSelection()
    s.start((0, 0))
    s.extend((0, 4))
    s.end()
    assert s.span == ((0, 0), (0, 4))
    s.start((2, 2))  # a new press drops the old selection
    assert s.span is None
    assert s.end((2, 2)) is None
    assert s.span is None and not s.dragging


def test_ui_point_is_read_by_name_not_as_a_tuple() -> None:
    from collections import namedtuple

    point = namedtuple("Point", "x y")  # like prompt_toolkit's Point
    s = TextSelection()
    s.start(point(x=0, y=52))
    s.extend(point(x=5, y=52))
    assert s.span == ((52, 0), (52, 5))


def test_invalid_positions_are_ignored() -> None:
    s = TextSelection()
    s.extend((1, 1))  # no drag
    assert s.span is None
    for bad in (None, (-1, 0), (0, True), ("a", 1), _Point(None, 1), (1, 2, 3)):
        s.start(bad)
        assert not s.dragging and s.span is None
    s.start((0, 0))
    s.extend((0, -3))
    s.extend(object())
    assert s.span is None and s.dragging
    assert s.end(None) is None
    assert s.end((0, 3)) is None  # no drag any more


# -- highlight / selected_text ---------------------------------------------------


def _plain(fragments: Any) -> str:
    return "".join(text for _style, text in fragments)


def test_highlight_keeps_text_and_marks_only_the_span() -> None:
    out = highlight(FRAGMENTS, ((2, 4), (3, 2)))
    # Same text (no empty line in the span).
    assert _plain(out) == _plain(FRAGMENTS)
    picked = [(s, t) for s, t in out if STYLE_SELECTED in s]
    assert picked == [
        ("class:user " + STYLE_SELECTED, "y"),
        ("class:answer " + STYLE_SELECTED, "the"),
    ]
    # The rest keeps its own style.
    assert ("class:prompt", "> ") in out and ("class:user", "wh") in out
    assert ("class:answer", " answer   ") in out


def test_highlight_across_a_fragment_border_and_empty_line() -> None:
    out = highlight(pad_empty_lines(FRAGMENTS), ((0, 7), (2, 1)))
    picked = [(s, t) for s, t in out if STYLE_SELECTED in s]
    assert picked == [
        ("class:banner " + STYLE_SELECTED, "line"),
        (STYLE_SELECTED, " "),  # the padded empty line shows
        ("class:prompt " + STYLE_SELECTED, "> "),
    ]
    assert _plain(out).count("\n") == _plain(FRAGMENTS).count("\n")


@pytest.mark.parametrize("span", [None, (), ((2, 0),), ((3, 0), (1, 0)), ((-1, 0), (1, 1)), "x"])
def test_highlight_invalid_span_is_unchanged(span: Any) -> None:
    assert highlight(FRAGMENTS, span) == list(FRAGMENTS)
    assert selected_text(FRAGMENTS, span) == ""


def test_selected_text() -> None:
    assert selected_text(FRAGMENTS, ((2, 2), (3, 9))) == "why\nthe answer"
    # Trailing padding is dropped, columns past the end are clamped.
    assert selected_text(FRAGMENTS, ((3, 4), (3, 99))) == "answer"
    assert selected_text(FRAGMENTS, ((0, 7), (2, 1))) == "line\n\n>"
    assert selected_text(FRAGMENTS, ((9, 0), (9, 5))) == ""


def test_pad_empty_lines() -> None:
    padded = pad_empty_lines(FRAGMENTS)
    assert _plain(padded) == "banner line\n \n> why\nthe answer   "
    assert pad_empty_lines([("", "a\n\n"), ("x", "b")]) == [
        ("", "a"),
        ("", "\n"),
        ("", " "),
        ("", "\n"),
        ("x", "b"),
    ]
    assert pad_empty_lines([]) == [("", " ")]
    # The padding is never copied.
    assert selected_text(padded, ((0, 7), (2, 1))) == selected_text(FRAGMENTS, ((0, 7), (2, 1)))


def test_ui_window_maps_a_padded_empty_line_to_its_row() -> None:
    """Reviewer R5-7: an empty line has no mapped cell (reported as 0, 0); padded it has."""
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.application import Application
    from prompt_toolkit.application.current import set_app
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.layout import Layout, Window
    from prompt_toolkit.layout.controls import FormattedTextControl
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen, WritePosition
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
    from prompt_toolkit.output import DummyOutput

    got: list = []

    class Control(FormattedTextControl):  # type: ignore[misc]
        def mouse_handler(self, event: Any) -> Any:
            got.append(TextSelection())
            got[-1].start(event.position)
            got[-1].extend((99, 99))
            return None

    window = Window(Control(lambda: pad_empty_lines([("", "banner\n\nanswer")])))
    app = Application(layout=Layout(window), input=DummyInput(), output=DummyOutput())
    with set_app(app):
        handlers = MouseHandlers()
        window.write_to_screen(Screen(), handlers, WritePosition(0, 0, 20, 5), "", False, None)
        down, left = MouseEventType.MOUSE_DOWN, MouseButton.LEFT
        for y in range(3):
            handlers.mouse_handlers[y][5](MouseEvent(Point(x=5, y=y), down, left, frozenset()))
    # Row 1 is the empty line: its row, never row 0.
    assert [s.span[0][0] for s in got] == [0, 1, 2]


def test_module_is_pure() -> None:
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"typing"}
    source = MODULE.read_text(encoding="utf-8")
    for word in ("open(", "print(", "subprocess", "\\x1b", "\\033", "sys."):
        assert word not in source, word
