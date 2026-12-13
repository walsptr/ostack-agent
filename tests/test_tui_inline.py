"""Tests for the inline chat screen (R5-6): ``ostack_agent.tui.inline`` and
the ``inline`` mode of ``ostack_agent.tui.app``.

The pure parts are tested without ``prompt_toolkit``; the end-to-end tests
drive the real application through a pipe input and a VT100 output written
to memory (no real terminal) and are skipped without the ``[tui]`` extra.
Fake ``run_turn`` functions only. Every secret below is a fake value.
"""

import io
import re
import threading
from typing import Any, Callable, List

import pytest

from ostack_agent.tui import app as app_mod
from ostack_agent.tui.app import EXIT_OK
from ostack_agent.tui.inline import (
    CHAT_MODE_ENV,
    CHAT_MODE_FULL_SCREEN,
    CHAT_MODE_INLINE,
    INLINE_TIPS,
    Transcript,
    chat_mode,
    live_tail,
)
from ostack_agent.tui.view import TURN_CANCELLED
from tests.test_tui_app import STATUS, WAIT, FakeTurns, _make, _pipe_input, _texts, _until

A = ("class:answer", "a")
B = ("class:answer", "b")
C = ("class:answer", "c")
Q = ("class:user", "q")
TOOL = ("class:tool", "> ostack detect")
BODY = ("class:tool-body", "body")

_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


# -- chat_mode -----------------------------------------------------------------


@pytest.mark.parametrize(
    "value, mode",
    [
        # R5-7: the full screen is the default again, inline is opt-in.
        (None, CHAT_MODE_FULL_SCREEN),
        ("", CHAT_MODE_FULL_SCREEN),
        ("fullscreen", CHAT_MODE_FULL_SCREEN),
        ("inlined", CHAT_MODE_FULL_SCREEN),
        ("inline", CHAT_MODE_INLINE),
        (" InLine \n", CHAT_MODE_INLINE),
    ],
)
def test_chat_mode(value: Any, mode: str) -> None:
    env = {} if value is None else {CHAT_MODE_ENV: value}
    assert chat_mode(env) == mode


def test_chat_mode_never_raises() -> None:
    class Broken(dict):
        def get(self, *args: Any) -> Any:
            raise RuntimeError("broken")

    assert chat_mode(Broken()) == CHAT_MODE_FULL_SCREEN
    assert chat_mode({CHAT_MODE_ENV: 1}) == CHAT_MODE_FULL_SCREEN  # type: ignore[dict-item]


def test_inline_tips_fit_the_banner() -> None:
    assert INLINE_TIPS.isascii() and len(INLINE_TIPS) <= 80
    assert "F2" not in INLINE_TIPS and "PgUp" not in INLINE_TIPS


# -- Transcript ----------------------------------------------------------------


def test_transcript_prints_only_new_lines() -> None:
    t = Transcript()
    assert t.live([Q, A]) == [Q, A]
    assert t.commit([Q, A]) == [Q, A]
    assert t.live([Q, A]) == []
    assert t.commit([Q, A]) == []
    assert t.live([Q, A, B]) == [B]
    assert t.commit([Q, A, B]) == [B]
    # The same line once more at the end is still a new line.
    assert t.commit([Q, A, B, B]) == [B]


def test_transcript_expanded_block_prints_the_inserted_lines_only() -> None:
    t = Transcript()
    t.commit([Q, TOOL, A])
    assert t.commit([Q, TOOL, BODY, A]) == [BODY]
    # Collapsed again: nothing to print, the scrollback keeps the body.
    assert t.commit([Q, TOOL, A]) == []
    assert t.live([Q, TOOL, A]) == []


def test_transcript_clear_prints_only_the_new_lines() -> None:
    t = Transcript()
    t.commit([Q, A, B])
    assert t.commit([]) == []
    assert t.commit([C]) == [C]
    assert t.live([C, A]) == [A]


def test_transcript_changed_line_in_the_middle() -> None:
    t = Transcript()
    t.commit([Q, A, C])
    assert t.commit([Q, B, C]) == [B]


# -- live_tail -----------------------------------------------------------------


def test_live_tail_keeps_the_last_rows() -> None:
    lines = [("", str(i)) for i in range(10)]
    assert live_tail(lines, 80, 3) == lines[-3:]
    assert live_tail(lines, 80, 100) == lines
    assert live_tail([], 80, 3) == []


def test_live_tail_counts_wrapped_rows_and_keeps_one_line() -> None:
    long = ("", "x" * 200)  # 3 rows of 78 columns (80 less the prefix)
    short = ("", "y")
    assert live_tail([short, long], 80, 3) == [long]
    assert live_tail([short, long], 80, 4) == [short, long]
    # Taller than the screen: still the last line.
    assert live_tail([short, long], 80, 1) == [long]
    assert live_tail([long], 0, 0) == [long]


# -- the application -------------------------------------------------------------


def _vt100() -> Any:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    raw = io.StringIO()
    return raw, Vt100_Output(raw, lambda: Size(rows=24, columns=80), enable_cpr=False)


def _run_inline(c: Any, script: Callable[[Callable[[str], None]], None], **kw: Any) -> Any:
    raw, output = _vt100()
    errors: List[BaseException] = []
    with _pipe_input() as inp:

        def feeder() -> None:
            try:
                script(inp.send_text)
            except BaseException as exc:  # reported after the app exits
                errors.append(exc)
                inp.send_text("\x03\x03\x04")

        thread = threading.Thread(target=feeder, name="test-feeder", daemon=True)
        thread.start()
        code = app_mod.run_app(c, STATUS, input=inp, output=output, **kw)
        thread.join(WAIT)
    assert not errors, errors
    return code, raw.getvalue()


def test_build_inline_application_no_alternate_screen_no_mouse() -> None:
    raw, output = _vt100()
    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=output, inline=True)
    assert application.full_screen is False
    assert application.erase_when_done is True
    assert application.mouse_support() is False
    assert callable(application.ostack_print_rest)
    # The full screen keeps its own (alternate screen, no rest printer).
    with _pipe_input() as inp:
        full = app_mod.build_application(c, STATUS, input=inp, output=output)
    assert full.full_screen is True
    assert getattr(full, "ostack_print_rest", None) is None


def test_scroll_keys_inactive_inline() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.keys import Keys

    raw, output = _vt100()
    c = _make(FakeTurns())
    for inline, active in ((True, False), (False, True)):
        with _pipe_input() as inp:
            application = app_mod.build_application(
                c, STATUS, input=inp, output=output, inline=inline
            )
        assert application.mouse_support() is (not inline)
        for key in (Keys.PageUp, Keys.PageDown, Keys.ShiftUp, Keys.ShiftDown):
            (binding,) = [b for b in application.key_bindings.bindings if b.keys == (key,)]
            assert binding.filter() is active, (inline, key)


def test_run_app_picks_fullscreen_unless_inline(monkeypatch) -> None:
    seen: List[Any] = []

    class Stop(Exception):
        pass

    def build(*args: Any, **kw: Any) -> Any:
        seen.append(kw["inline"])
        raise Stop

    monkeypatch.setattr(app_mod, "build_application", build)
    c = _make(FakeTurns())
    for environ in ({}, {CHAT_MODE_ENV: "fullscreen"}, {CHAT_MODE_ENV: "inline"}):
        with pytest.raises(Stop):
            app_mod.run_app(c, STATUS, environ=environ)
    with pytest.raises(Stop):
        app_mod.run_app(c, STATUS, environ={CHAT_MODE_ENV: "fullscreen"}, inline=True)
    monkeypatch.setenv(CHAT_MODE_ENV, "inline")
    with pytest.raises(Stop):
        app_mod.run_app(c, STATUS)
    assert seen == [False, False, True, True, True]


def test_e2e_inline_prints_banner_and_conversation_into_the_scrollback() -> None:
    turns = FakeTurns("tool", "answer")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("first q\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("\x14")  # Ctrl-T: the tool output, printed below
        send("second q\r")
        assert _until(lambda: _texts(c).count("the answer") == 2 and not c.busy)
        send("/exit\r")

    code, raw = _run_inline(c, script, inline=True, credential="credential: reader")
    assert code == EXIT_OK
    assert "\x1b[?1049h" not in raw  # no alternate screen
    assert "\x1b[?1000h" not in raw and "\x1b[?1003h" not in raw  # no mouse capture
    text = _ESCAPES.sub("", raw)
    for expected in (STATUS, INLINE_TIPS, "credential: reader", "first q", "second q"):
        assert expected in text
    assert "the answer" in text and "password=***" in text
    assert "hunter2" not in text
    assert "F2" not in text


def test_e2e_inline_prints_the_cancelled_note_after_the_exit() -> None:
    turns = FakeTurns("block")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert turns.started.wait(WAIT)
        send("\x04")  # Ctrl-D twice on the empty input: exit, the turn cancelled
        send("\x04")

    code, raw = _run_inline(c, script, inline=True)
    assert code == EXIT_OK
    tail = _ESCAPES.sub("", raw).rsplit("thinking", 1)[-1]
    assert TURN_CANCELLED in tail
