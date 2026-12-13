"""Tests for the full-screen chat application ``ostack_agent.tui.app``.

The key actions, the fragments and the controller follow-ups are tested
without ``prompt_toolkit``; the end-to-end tests drive the real application
through a pipe input and a dummy output and are skipped when the optional
``[tui]`` extra is not installed. Fake ``run_turn`` functions only: no
network, no process, no real terminal. Every secret below is a fake value.
"""

import ast
import builtins
import importlib
import io
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional, Tuple

import pytest

from ostack_agent import __version__, agent_app
from ostack_agent.agent.loop import STOP_CANCELLED, STOP_DONE, ToolOutput, TurnResult
from ostack_agent.agent.provider import ROLE_ASSISTANT, Message, TextDelta, ToolCall, Usage
from ostack_agent.config import AgentConfig, Config
from ostack_agent.tui import app as app_mod
from ostack_agent.tui.app import (
    EXIT_CONFIRM_NOTE,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_WAIT_S,
    Action,
    ExitConfirm,
    chat_fragments,
    enter_action,
    eof_action,
    escape_action,
    finish,
    interrupt_action,
    toggle_action,
    tui_available,
)
from ostack_agent.tui.banner import ASCII_ART, banner_lines
from ostack_agent.tui.controller import THREAD_NAME, TURN_FAILED, ChatController
from ostack_agent.tui.input import INPUT_MAX_ROWS, INPUT_PLACEHOLDER, SLASH_COMMANDS, InputHistory
from ostack_agent.tui.scroll import PAGE_ROWS_FALLBACK, WHEEL_ROWS, ChatScroll, marker_line
from ostack_agent.tui.view import (
    STYLE_ANSWER,
    STYLE_NOTE,
    STYLE_TOOL,
    STYLE_TOOL_BODY,
    STYLE_TOOL_DENIED,
    STYLE_TOOL_FAILED,
    STYLE_USER,
    TURN_CANCELLED,
)
from ostack_agent.tui.view import status_line as view_status_line
from tests.test_agent_app import Scripted
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
APP = PKG / "tui" / "app.py"

FAKE_URL = "https://llm.example.invalid/v1"
WAIT = 5.0
STATUS = "platform: rhosp | cloud: - | provider: openai-compat | model: fake-model"
TOOL_OUTPUT = "<b>x</b>\n\x1b[31mred\npassword=hunter2\n"


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    for thread in threading.enumerate():
        if thread.name == THREAD_NAME:
            thread.join(WAIT)
    alive = [t for t in threading.enumerate() if t.name == THREAD_NAME and t.is_alive()]
    assert alive == []


def _make(run_turn: Optional[Callable[..., TurnResult]] = None, **kw: Any) -> ChatController:
    agent_cfg = AgentConfig(
        provider="openai-compat", model="fake-model", base_url=FAKE_URL, api_key_env="OSTACK_K"
    )
    cfg = Config(platform="rhosp", agent=agent_cfg)
    return ChatController(Scripted([]), None, agent_cfg, cfg, (), run_turn=run_turn, **kw)


def _texts(c: ChatController) -> List[str]:
    return [text for _, text in c.lines()]


def _result(messages: Any, stop: str = STOP_DONE) -> TurnResult:
    return TurnResult(messages=tuple(messages), text="", stop_reason=stop, steps=1, usage=Usage())


def _until(predicate: Callable[[], bool], timeout: float = WAIT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeTurns:
    """``run_turn`` fake: answers, waits for cancel or shows a tool call.

    ``mode`` per call: ``"answer"`` (one line, done), ``"block"`` (one line,
    then waits for ``cancel``: cancelled), ``"tool"`` (a tool call with
    :data:`TOOL_OUTPUT`, then done). Records the message count of each call.
    """

    def __init__(self, *modes: str) -> None:
        self.modes = list(modes)
        self.calls: List[int] = []
        self.started = threading.Event()

    def __call__(self, provider: Any, messages: Any, **kw: Any) -> TurnResult:
        self.calls.append(len(messages))
        mode = self.modes.pop(0) if self.modes else "answer"
        on_event, cancel = kw["on_event"], kw["cancel"]
        if mode == "block":
            on_event(TextDelta("thinking\n"))
            self.started.set()
            cancel.wait(WAIT)
            return _result(messages, STOP_CANCELLED)
        if mode == "tool":
            on_event(ToolCall(id="t1", name="ostack", arguments={"argv": ["detect"]}))
            on_event(ToolOutput(tool_call_id="t1", exit_code=0, output=TOOL_OUTPUT))
        on_event(TextDelta("the answer\n"))
        done = list(messages) + [Message(role=ROLE_ASSISTANT, content="the answer")]
        return _result(done)


# --------------------------------------------------------------------------
# import without prompt_toolkit
# --------------------------------------------------------------------------


def test_import_and_tui_available_without_prompt_toolkit(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "prompt_toolkit", None)
    monkeypatch.delitem(sys.modules, "ostack_agent.tui.app")
    fresh = importlib.import_module("ostack_agent.tui.app")
    assert fresh is not app_mod
    assert fresh.tui_available() is False


def test_tui_available_never_raises(monkeypatch) -> None:
    real_import = builtins.__import__

    def broken(name: str, *args: Any, **kw: Any) -> Any:
        if name.split(".")[0] == "prompt_toolkit":
            raise RuntimeError("broken installation")
        return real_import(name, *args, **kw)

    monkeypatch.delitem(sys.modules, "prompt_toolkit", raising=False)
    monkeypatch.setattr(builtins, "__import__", broken)
    assert tui_available() is False


def test_tui_available_with_prompt_toolkit() -> None:
    pytest.importorskip("prompt_toolkit")
    assert tui_available() is True


def test_module_constants() -> None:
    assert (EXIT_OK, EXIT_INTERRUPTED) == (0, 130)
    assert EXIT_INTERRUPTED == agent_app.INTERRUPTED_EXIT
    assert 0 < EXIT_WAIT_S <= 10


# --------------------------------------------------------------------------
# status bar text (str or callable)
# --------------------------------------------------------------------------


def test_status_source_string_is_flattened_once() -> None:
    source = app_mod.status_source("a\nb\r\nc")
    assert source() == "a b  c" and source() == "a b  c"
    assert app_mod.status_source(STATUS)() == STATUS


def test_status_source_callable_evaluated_every_time() -> None:
    values = ["model: one", "model: two\nnext\rline"]
    calls: List[int] = []

    def status() -> str:
        calls.append(1)
        return values[0]

    source = app_mod.status_source(status)
    assert calls == []  # nothing evaluated before the first render
    assert source() == "model: one"
    values[0] = values[1]
    assert source() == "model: two next line"
    assert len(calls) == 2


def test_status_source_failure_keeps_last_text_without_traceback() -> None:
    state = {"fail": True}

    def status() -> str:
        if state["fail"]:
            raise RuntimeError(f"boom {FAKE_URL}")
        return "model: ok"

    source = app_mod.status_source(status)
    assert source() == app_mod.STATUS_UNKNOWN == "-"
    state["fail"] = False
    assert source() == "model: ok"
    state["fail"] = True
    assert source() == "model: ok"


def test_status_source_bad_str_keeps_last_text() -> None:
    class Bad:
        def __str__(self) -> str:
            raise ValueError("no text")

    assert app_mod.status_source(lambda: Bad())() == "-"


# --------------------------------------------------------------------------
# pure key actions
# --------------------------------------------------------------------------


def test_enter_starts_turn_and_clears_input() -> None:
    turns = FakeTurns("answer")
    c = _make(turns)
    assert enter_action(c, "what is up?") == Action(exit_code=None, clear_input=True)
    assert c.wait(WAIT)
    assert _texts(c) == ["what is up?", "the answer"]


@pytest.mark.parametrize("text", ["", "   ", "/help", "/nope", "/clear"])
def test_enter_other_input_clears_and_stays(text: str) -> None:
    c = _make(FakeTurns())
    assert enter_action(c, text) == Action(exit_code=None, clear_input=True)
    assert not c.busy


@pytest.mark.parametrize("line", ["/exit", "/quit"])
def test_enter_exit_idle(line: str) -> None:
    c = _make(FakeTurns())
    assert enter_action(c, line) == Action(exit_code=EXIT_OK, clear_input=True)


def test_enter_exit_cancels_and_waits_for_active_turn() -> None:
    turns = FakeTurns("block", "answer")
    c = _make(turns)
    assert enter_action(c, "q1").exit_code is None
    assert turns.started.wait(WAIT)
    assert enter_action(c, "/exit") == Action(exit_code=EXIT_OK, clear_input=True)
    # The bounded wait already happened: the turn thread is gone.
    assert not c.busy
    assert not any(t.name == THREAD_NAME and t.is_alive() for t in threading.enumerate())
    assert TURN_CANCELLED in _texts(c)
    assert agent_app.TURN_STOPPED.format(reason="cancelled") not in _texts(c)


def test_interrupt_cancels_running_turn_and_stays_open() -> None:
    turns = FakeTurns("block", "answer")
    c = _make(turns)
    enter_action(c, "q1")
    assert turns.started.wait(WAIT)
    assert interrupt_action(c) == Action()
    assert c.wait(WAIT)
    assert TURN_CANCELLED in _texts(c)
    assert agent_app.TURN_STOPPED.format(reason="cancelled") not in _texts(c)
    # History unchanged by the cancelled turn: the next turn starts afresh.
    enter_action(c, "q2")
    assert c.wait(WAIT)
    assert turns.calls == [2, 2]


def test_interrupt_idle_exits_130() -> None:
    c = _make(FakeTurns())
    assert interrupt_action(c) == Action(exit_code=EXIT_INTERRUPTED)


def test_eof_empty_idle_asks_then_exits_0() -> None:
    c = _make(FakeTurns())
    confirm = ExitConfirm()
    assert eof_action(c, "", confirm) == Action()
    assert _texts(c) == [EXIT_CONFIRM_NOTE]
    confirm.key_done()  # the first Ctrl-D keeps it armed
    assert confirm.armed
    assert eof_action(c, "", confirm) == Action(exit_code=EXIT_OK)
    assert _texts(c) == [EXIT_CONFIRM_NOTE]


def test_eof_empty_cancels_active_turn_first() -> None:
    turns = FakeTurns("block")
    c = _make(turns)
    enter_action(c, "q1")
    assert turns.started.wait(WAIT)
    confirm = ExitConfirm()
    assert eof_action(c, "", confirm) == Action()
    # Only asked: the turn still runs.
    assert c.busy
    confirm.key_done()
    assert eof_action(c, "", confirm) == Action(exit_code=EXIT_OK)
    assert not c.busy
    assert TURN_CANCELLED in _texts(c)
    assert agent_app.TURN_STOPPED.format(reason="cancelled") not in _texts(c)


def test_eof_with_text_does_nothing() -> None:
    turns = FakeTurns("block")
    c = _make(turns)
    enter_action(c, "q1")
    assert turns.started.wait(WAIT)
    assert eof_action(c, "partial", ExitConfirm()) is None
    assert c.busy
    assert interrupt_action(c) == Action()
    assert c.wait(WAIT)


def test_escape_cancels_running_turn_then_a_new_turn_is_accepted() -> None:
    turns = FakeTurns("block", "answer")
    c = _make(turns)
    enter_action(c, "q1")
    assert turns.started.wait(WAIT)
    assert escape_action(c) == Action(exit_code=None, clear_input=False)
    assert c.wait(WAIT)
    assert not c.busy
    texts = _texts(c)
    assert texts.count(TURN_CANCELLED) == 1 and texts[-1] == TURN_CANCELLED
    # Back to the input: the next question starts a turn (history unchanged).
    assert enter_action(c, "q2") == Action(clear_input=True)
    assert c.wait(WAIT)
    assert _texts(c)[-1] == "the answer"
    assert turns.calls == [2, 2]


def test_escape_idle_does_nothing() -> None:
    c = _make(FakeTurns())
    assert escape_action(c) == Action(exit_code=None, clear_input=False)
    assert _texts(c) == []
    assert not c.busy


def test_interrupt_and_escape_give_the_same_cancel_note() -> None:
    for action in (interrupt_action, escape_action):
        turns = FakeTurns("block")
        c = _make(turns)
        enter_action(c, "q1")
        assert turns.started.wait(WAIT)
        assert action(c) == Action()
        assert c.wait(WAIT)
        assert _texts(c) == ["q1", "thinking", TURN_CANCELLED]


def test_exit_confirm_pure_state() -> None:
    confirm = ExitConfirm()
    assert confirm.armed is False
    assert confirm.eof() is False and confirm.armed
    confirm.key_done()  # after the first Ctrl-D: still armed
    assert confirm.armed
    assert confirm.eof() is True and not confirm.armed
    confirm.key_done()
    assert not confirm.armed


def test_exit_confirm_any_other_key_disarms() -> None:
    confirm = ExitConfirm()
    confirm.eof()
    confirm.key_done()
    confirm.key_done()  # another key (typed text, Enter, Esc, Ctrl-T ...)
    assert not confirm.armed
    assert confirm.eof() is False  # asks again
    confirm.disarm()
    assert not confirm.armed
    assert confirm.eof() is False


def test_eof_with_text_disarms_and_asks_again() -> None:
    c = _make(FakeTurns())
    confirm = ExitConfirm()
    assert eof_action(c, "", confirm) == Action()
    confirm.key_done()
    assert eof_action(c, "x", confirm) is None  # deletes a character instead
    confirm.key_done()
    assert not confirm.armed
    assert eof_action(c, "", confirm) == Action()
    assert _texts(c) == [EXIT_CONFIRM_NOTE, EXIT_CONFIRM_NOTE]


def test_eof_then_enter_disarms() -> None:
    c = _make(FakeTurns())
    confirm = ExitConfirm()
    eof_action(c, "", confirm)
    confirm.key_done()
    assert enter_action(c, "") == Action(clear_input=True)
    confirm.key_done()  # the Enter key press
    assert eof_action(c, "", confirm) == Action()
    assert _texts(c).count(EXIT_CONFIRM_NOTE) == 2


@pytest.mark.parametrize("line", ["/exit", "/quit"])
def test_exit_commands_need_no_confirmation(line: str) -> None:
    c = _make(FakeTurns())
    assert enter_action(c, line) == Action(exit_code=EXIT_OK, clear_input=True)
    assert EXIT_CONFIRM_NOTE not in _texts(c)


def test_exit_confirm_note_is_fixed_ascii() -> None:
    assert EXIT_CONFIRM_NOTE == "press Ctrl-D again to exit"
    assert EXIT_CONFIRM_NOTE.isascii()


def test_line_mode_help_unchanged() -> None:
    # The line-based chats keep Ctrl-D (EOF) as a direct exit.
    for help_lines in (agent_app.CHAT_HELP, agent_app.CLAUDE_CHAT_HELP):
        assert "  /exit             leave (also /quit or Ctrl-D)" in help_lines
        joined = " ".join(help_lines)
        assert "Esc" not in joined and "twice" not in joined


def test_toggle_action_toggles_last_tool() -> None:
    c = _make(FakeTurns("tool"))
    enter_action(c, "q")
    assert c.wait(WAIT)
    assert "<b>x</b>" not in _texts(c)
    assert toggle_action(c) == Action()
    assert "<b>x</b>" in _texts(c)
    toggle_action(c)
    assert "<b>x</b>" not in _texts(c)


def test_toggle_action_without_tool_is_noop() -> None:
    c = _make(FakeTurns())
    assert toggle_action(c) == Action()
    assert _texts(c) == []


def test_finish_is_bounded() -> None:
    release = threading.Event()

    def stubborn(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        kw["on_event"](TextDelta("busy\n"))
        release.wait(WAIT)  # ignores cancel
        return _result(messages, STOP_CANCELLED)

    c = _make(stubborn)
    enter_action(c, "q")
    start = time.monotonic()
    assert finish(c, timeout=0.05) is False
    assert time.monotonic() - start < 2.0
    release.set()
    assert finish(c, timeout=WAIT) is True


# --------------------------------------------------------------------------
# chat fragments
# --------------------------------------------------------------------------


def test_chat_fragments_plain_text_and_known_styles() -> None:
    lines = [
        (STYLE_USER, "q"),
        (STYLE_ANSWER, "<b>x</b>"),
        ("bg:ansired", "odd"),
        (STYLE_NOTE, "a\nb\rc"),
    ]
    assert chat_fragments(lines) == [
        (app_mod.STYLE_PROMPT, "> "),
        (STYLE_USER, "q"),
        ("", "\n"),
        (STYLE_ANSWER, "<b>x</b>"),
        ("", "\n"),
        ("", "odd"),
        ("", "\n"),
        (STYLE_NOTE, "a b c"),
    ]
    assert chat_fragments([]) == []


def test_every_view_style_has_a_rule() -> None:
    for style in (
        STYLE_USER,
        STYLE_ANSWER,
        STYLE_TOOL,
        STYLE_TOOL_FAILED,
        STYLE_TOOL_DENIED,
        STYLE_TOOL_BODY,
        STYLE_NOTE,
    ):
        assert style.split(":", 1)[1] in app_mod.STYLE_RULES
        # Every view style is passed through by chat_fragments (a
        # question line after the "> " prompt).
        prompt = [(app_mod.STYLE_PROMPT, "> ")] if style == STYLE_USER else []
        assert chat_fragments([(style, "x")]) == prompt + [(style, "x")]
    # The separate status line of a tool block is gone (M5.2 item 4).
    assert "tool-status" not in app_mod.STYLE_RULES
    assert "status" in app_mod.STYLE_RULES
    assert app_mod.STYLE_RULES["banner"] == "bold ansicyan"


def test_every_markdown_style_has_a_rule() -> None:
    from ostack_agent.tui import markdown as md
    from ostack_agent.tui.view import ANSWER_STYLES

    assert set(md.MD_STYLES) <= set(ANSWER_STYLES)
    for style in ANSWER_STYLES:
        assert style.split(":", 1)[1] in app_mod.STYLE_RULES
        assert chat_fragments([(style, "x")]) == [(style, "x")]
    # Every md-* rule is used by the view (no stale rule).
    md_rules = {name for name in app_mod.STYLE_RULES if name.startswith("md-")}
    assert md_rules == {style.split(":", 1)[1] for style in md.MD_STYLES}
    mono = app_mod.style_rules({"NO_COLOR": "1"})
    # Without color the heading stays bold and code stays apart (italic).
    assert mono["md-heading"] == "bold"
    assert mono["md-code"] == "italic"
    # The table header stays bold; the table body needs no color.
    assert mono["md-table-head"] == "bold"
    assert "class:md-table-head" in app_mod._KNOWN_STYLES
    assert "class:md-table" in app_mod._KNOWN_STYLES
    for name in md_rules - {"md-table"}:
        assert any(w.startswith("ansi") for w in app_mod.STYLE_RULES[name].split()), name


# --------------------------------------------------------------------------
# launch banner (M5.2 item 1)
# --------------------------------------------------------------------------


def test_chat_fragments_with_banner_then_empty_line() -> None:
    lines = [(STYLE_USER, "q"), (STYLE_ANSWER, "a")]
    assert app_mod.chat_fragments(lines, ["b1", "b\x1b2\n"]) == [
        (app_mod.STYLE_BANNER, "b1"),
        ("", "\n"),
        (app_mod.STYLE_BANNER, "b\x1b2 "),
        ("", "\n"),
        ("", ""),
        ("", "\n"),
        (app_mod.STYLE_PROMPT, "> "),
        (STYLE_USER, "q"),
        ("", "\n"),
        (STYLE_ANSWER, "a"),
    ]
    assert app_mod.chat_rows(lines, ["b1", "b2"]) == 5
    assert app_mod.chat_rows(lines) == 2
    assert app_mod.chat_fragments([], ["b"]) == [
        (app_mod.STYLE_BANNER, "b"),
        ("", "\n"),
        ("", ""),
    ]
    assert app_mod.chat_rows([], ["b"]) == 2


def test_tui_tips_name_only_existing_keys() -> None:
    tips = app_mod.TUI_TIPS
    assert tips == "/help, Esc or Ctrl-C cancels, Ctrl-D twice exits, PgUp/PgDn scrolls, F2 mouse"
    assert tips.isascii() and tips.isprintable()
    # One line that fits the full banner (80 columns) without a cut.
    assert len(tips) <= 80
    assert "F2" in tips and "PgUp/PgDn" in tips
    source = APP.read_text(encoding="utf-8")
    assert "Esc comes with the interrupt key work" not in source


@pytest.mark.parametrize("environ", [{}, {"NO_COLOR": ""}, {"OTHER": "1"}])
def test_style_rules_with_color(environ) -> None:
    assert app_mod.style_rules(environ) == app_mod.STYLE_RULES
    assert app_mod.style_rules(environ) is not app_mod.STYLE_RULES


@pytest.mark.parametrize("value", ["1", "true", "0"])
def test_style_rules_no_color(value) -> None:
    rules = app_mod.style_rules({"NO_COLOR": value})
    assert set(rules) == set(app_mod.STYLE_RULES)
    for rule in rules.values():
        for word in rule.split():
            assert not word.startswith(("ansi", "fg:", "bg:", "#")), rule
    assert rules["banner"] == "bold"
    assert rules["tool"] == ""
    assert rules["status"] == ""
    assert rules["note"] == "italic"
    # The three tool states stay apart without color.
    assert rules["tool-failed"] == "bold"
    assert rules["tool-denied"] == "bold underline"


def test_tool_state_styles_are_distinct_with_color() -> None:
    rules = app_mod.STYLE_RULES
    assert len({rules["tool"], rules["tool-failed"], rules["tool-denied"]}) == 3
    assert "ansired" in rules["tool-failed"]


def test_output_columns_fallback() -> None:
    class Size:
        def __init__(self, columns: Any) -> None:
            self.columns = columns

    class Out:
        def __init__(self, columns: Any) -> None:
            self.columns = columns

        def get_size(self) -> Size:
            if isinstance(self.columns, BaseException):
                raise self.columns
            return Size(self.columns)

    assert app_mod.output_columns(Out(132)) == 132
    for bad in (0, -3, True, None, "90", OSError("gone")):
        assert app_mod.output_columns(Out(bad)) == 80
    assert app_mod.output_columns(None) == 80


def _banner_window(application: Any) -> Any:
    return list(application.layout.find_all_windows())[0].content


def test_banner_follows_width_and_survives_clear() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output.vt100 import Vt100_Output

    size = {"columns": 120}
    output = Vt100_Output(
        io.StringIO(), lambda: Size(rows=30, columns=size["columns"]), enable_cpr=False
    )
    c = _make(FakeTurns("answer"))
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=output)
    chat = _banner_window(application)

    def banner() -> List[str]:
        return [t for s, t, *_ in to_formatted_text(chat.text) if s == app_mod.STYLE_BANNER]

    assert banner() == banner_lines(__version__, STATUS, 120, app_mod.TUI_TIPS)
    size["columns"] = 40
    compact = banner()
    assert compact == banner_lines(__version__, STATUS, 40, app_mod.TUI_TIPS)
    assert ASCII_ART[0][:40] not in compact and all(len(t) <= 40 for t in compact)
    c.submit("q")
    assert c.wait(WAIT)
    c.submit("/clear")
    assert banner() == compact
    assert chat.get_cursor_position().y == len(compact) + 1 + len(c.lines()) - 1


def test_banner_never_shows_secrets_of_the_status() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output import DummyOutput

    fake_key = "sk-fake-BANNER-key-1234567"  # noqa: S105  # fake value
    status = view_status_line(
        "rhosp", "cloud password=hunter2", "openai-compat", f"m-{fake_key}", [fake_key]
    )
    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, status, input=inp, output=DummyOutput())
    texts = "\n".join(t for _, t, *_ in to_formatted_text(_banner_window(application).text))
    assert "hunter2" not in texts and fake_key not in texts
    assert "\x1b" not in texts


def test_build_application_no_color_style() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        plain = app_mod.build_application(
            c, STATUS, input=inp, output=DummyOutput(), environ={"NO_COLOR": "1"}
        )
        colored = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput(), environ={})
    attrs = plain.style.get_attrs_for_style_str("class:banner")
    assert attrs.color in (None, "") and attrs.bold
    assert colored.style.get_attrs_for_style_str("class:banner").color == "ansicyan"


# --------------------------------------------------------------------------
# controller follow-ups (4b-2a)
# --------------------------------------------------------------------------


def test_set_on_change_installs_and_removes() -> None:
    calls: List[int] = []
    c = _make(FakeTurns())
    c.set_on_change(lambda: calls.append(1))
    c.submit("/help")
    assert calls
    c.set_on_change(None)
    count = len(calls)
    c.submit("/help")
    assert len(calls) == count
    with pytest.raises(TypeError):
        c.set_on_change("not callable")  # type: ignore[arg-type]


def test_set_on_change_errors_swallowed() -> None:
    def broken() -> None:
        raise RuntimeError("redraw broke")

    c = _make(FakeTurns("answer"))
    c.set_on_change(broken)
    c.submit("q")
    assert c.wait(WAIT)
    assert _texts(c) == ["q", "the answer"]


def test_wait_includes_final_on_change() -> None:
    entered = threading.Event()
    release = threading.Event()
    finished: List[bool] = []

    def on_change() -> None:
        if threading.current_thread().name == THREAD_NAME and not c.busy:
            entered.set()
            release.wait(WAIT)
            finished.append(True)

    c = _make(FakeTurns("answer"), on_change=on_change)
    c.submit("q")
    assert entered.wait(WAIT)
    assert not c.busy
    assert c.wait(0.05) is False  # the final on_change still runs
    release.set()
    assert c.wait(WAIT) is True
    assert finished == [True]
    assert c.wait(0) is True


@pytest.mark.parametrize("exc", [TypeError, ValueError])
def test_type_error_after_event_is_turn_failed(exc: type) -> None:
    def fake(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        kw["on_event"](TextDelta("some text\n"))
        raise exc("bad password=hunter2")

    c = _make(fake)
    c.submit("q")
    assert c.wait(WAIT)
    assert _texts(c) == ["q", "some text", TURN_FAILED.format(name=exc.__name__)]


@pytest.mark.parametrize("exc", [TypeError, ValueError])
def test_type_error_before_event_is_not_started(exc: type) -> None:
    calls: List[int] = []

    def fake(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        calls.append(1)
        if len(calls) == 1:
            kw["on_event"](TextDelta("first\n"))
            return _result(messages)
        raise exc("bad")

    c = _make(fake)
    c.submit("q1")
    assert c.wait(WAIT)
    c.submit("q2")
    assert c.wait(WAIT)
    assert _texts(c)[-1] == agent_app.TURN_NOT_STARTED.format(name=exc.__name__)


# --------------------------------------------------------------------------
# isolation
# --------------------------------------------------------------------------


def test_only_app_imports_prompt_toolkit() -> None:
    offenders = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel == "tui/app.py":
            continue
        text = path.read_text(encoding="utf-8")
        # doctor.py only names it for importlib.util.find_spec (the [tui]
        # extra check of `ostack-agent doctor`); the import check below
        # still covers it (tests/test_doctor.py: no import, no prompt_toolkit
        # loaded).
        if rel != "doctor.py" and ("prompt_toolkit" in text or "prompt-toolkit" in text):
            offenders.append(rel)
        for name in _imported_modules(path):
            if name.split(".")[0] == "prompt_toolkit":
                offenders.append((rel, name))
    assert offenders == []


def test_app_imports_prompt_toolkit_only_inside_functions() -> None:
    tree = ast.parse(APP.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            assert not any(n.split(".")[0] == "prompt_toolkit" for n in names), names


def test_app_has_no_process_network_or_file_writer() -> None:
    names = _imported_modules(APP)
    assert names
    # NO_COLOR only: the environment mapping, never another os function.
    assert {n for n in names if n.split(".")[0] == "os"} == {"os", "os.environ"}
    tree = ast.parse(APP.read_text(encoding="utf-8"))
    os_imports = [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.Import, ast.ImportFrom))
        and "os" in ([a.name for a in n.names] if isinstance(n, ast.Import) else [n.module])
    ]
    assert len(os_imports) == 1 and isinstance(os_imports[0], ast.ImportFrom)
    names = names - {"os", "os.environ"}
    for name in names:
        for word in ("subprocess", "socket", "claude_runner", "export", "agent_cli"):
            assert word not in name.split("."), name
        assert name.split(".")[0] not in ("os", "pty", "http", "urllib", "ssl"), name
    tree = ast.parse(APP.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "os":
                assert node.attr != "system" and not node.attr.startswith("exec"), node.attr
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("open", "eval", "exec", "__import__"), node.func.id


# --------------------------------------------------------------------------
# prompt_toolkit application (optional extra)
# --------------------------------------------------------------------------


@contextmanager
def _pipe_input() -> Iterator[Any]:
    inputs = pytest.importorskip("prompt_toolkit.input")
    pipe = inputs.create_pipe_input()
    if hasattr(pipe, "__enter__"):
        with pipe as inp:
            yield inp
    else:  # pragma: no cover  # very old prompt_toolkit 3.0.x
        try:
            yield pipe
        finally:
            pipe.close()


def _drive(
    c: ChatController,
    script: Callable[[Any], None],
    output: Any = None,
    status: Any = STATUS,
) -> int:
    """Run the application while ``script(send)`` types keys in a thread."""
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.output import DummyOutput

    errors: List[BaseException] = []
    with _pipe_input() as inp:

        def feeder() -> None:
            try:
                script(inp.send_text)
            except BaseException as exc:  # reported after the app exits
                errors.append(exc)
                inp.send_text("\x03\x03\x04")  # never leave the app running

        thread = threading.Thread(target=feeder, name="test-feeder", daemon=True)
        thread.start()
        code = app_mod.run_app(c, status, input=inp, output=output or DummyOutput())
        thread.join(WAIT)
    assert not errors, errors
    return code


def test_e2e_question_then_answer_then_exit() -> None:
    turns = FakeTurns("answer")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("what is up?\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("/exit\r")

    assert _drive(c, script) == EXIT_OK
    assert _texts(c) == ["what is up?", "the answer"]
    assert turns.calls == [2]


def test_e2e_ctrl_c_cancels_turn_and_keeps_history() -> None:
    turns = FakeTurns("answer", "block", "answer")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("q1\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("q2\r")
        assert turns.started.wait(WAIT)
        send("\x03")
        assert _until(lambda: not c.busy)
        send("q3\r")
        assert _until(lambda: len(turns.calls) == 3 and not c.busy)
        send("/exit\r")

    assert _drive(c, script) == EXIT_OK
    assert TURN_CANCELLED in _texts(c)
    assert agent_app.TURN_STOPPED.format(reason="cancelled") not in _texts(c)
    # q2 was cancelled: q3 continues from the history of q1 only.
    assert turns.calls == [2, 4, 4]


def test_e2e_ctrl_c_idle_exits_130() -> None:
    c = _make(FakeTurns())
    assert _drive(c, lambda send: send("\x03")) == EXIT_INTERRUPTED


def test_e2e_ctrl_d_twice_on_empty_input_exits_0() -> None:
    c = _make(FakeTurns())

    def script(send: Callable[[str], None]) -> None:
        send("\x04")
        assert _until(lambda: _texts(c) == [EXIT_CONFIRM_NOTE])
        send("\x04")

    assert _drive(c, script) == EXIT_OK
    assert _texts(c) == [EXIT_CONFIRM_NOTE]


def test_e2e_exit_command_and_input_cleared() -> None:
    c = _make(FakeTurns())

    def script(send: Callable[[str], None]) -> None:
        send("/help\r")
        assert _until(lambda: len(_texts(c)) > 0)
        send("/quit\r")

    assert _drive(c, script) == EXIT_OK
    assert _texts(c)  # the help lines; "/quit" was not appended to "/help"


def test_e2e_exit_with_active_turn_cancels_and_waits() -> None:
    turns = FakeTurns("block")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("q1\r")
        assert turns.started.wait(WAIT)
        send("\x04")
        assert _until(lambda: EXIT_CONFIRM_NOTE in _texts(c))
        assert c.busy
        send("\x04")

    assert _drive(c, script) == EXIT_OK
    assert not c.busy
    assert c.wait(0) is True


def test_e2e_ctrl_t_opens_last_tool_block_redacted() -> None:
    c = _make(FakeTurns("tool"))

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("\x14")
        assert _until(lambda: "<b>x</b>" in _texts(c))
        send("/exit\r")

    assert _drive(c, script) == EXIT_OK
    texts = _texts(c)
    assert "<b>x</b>" in texts
    assert "password=***" in texts
    joined = "\n".join(texts)
    assert "hunter2" not in joined and "\x1b" not in joined


def test_e2e_screen_shows_literal_markup_without_escape_or_secret() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    screen = io.StringIO()
    output = Vt100_Output(screen, lambda: Size(rows=30, columns=100), enable_cpr=False)
    c = _make(FakeTurns("tool"))

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("\x14")
        assert _until(lambda: "<b>x</b>" in _texts(c))
        time.sleep(0.2)  # let the redraw reach the screen
        send("/exit\r")

    assert _drive(c, script, output=output) == EXIT_OK
    shown = screen.getvalue()
    assert "<b>x</b>" in shown
    assert "password=***" in shown
    assert "hunter2" not in shown
    assert "\x1b[31m" not in shown
    assert STATUS in shown


def _drive_app(
    c: ChatController,
    script: Callable[[Any], None],
    holder: Optional[List[Any]] = None,
    **build_kw: Any,
) -> Tuple[int, Any]:
    """Like :func:`_drive` with a short escape timeout; the code and the application."""
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.output import DummyOutput

    errors: List[BaseException] = []
    build_kw.setdefault("output", DummyOutput())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, **build_kw)
        application.ttimeoutlen = 0.05
        application.timeoutlen = 0.05
        if holder is not None:
            holder.append(application)

        def feeder() -> None:
            try:
                script(inp.send_text)
            except BaseException as exc:  # reported after the app exits
                errors.append(exc)
                inp.send_text("\x03\x03")

        thread = threading.Thread(target=feeder, name="test-feeder", daemon=True)
        thread.start()
        try:
            code = application.run()
        finally:
            finish(c)
            c.set_on_change(None)
        thread.join(WAIT)
    assert not errors, errors
    return code, application


def test_escape_binding_exists_and_is_not_eager() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    found = [b for b in application.key_bindings.bindings if tuple(b.keys) == (Keys.Escape,)]
    assert len(found) == 1
    assert found[0].eager() is False
    ctrl_d = [b for b in application.key_bindings.bindings if tuple(b.keys) == (Keys.ControlD,)]
    assert len(ctrl_d) == 1


def test_e2e_escape_cancels_turn_then_new_question() -> None:
    turns = FakeTurns("block", "answer")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("q1\r")
        assert turns.started.wait(WAIT)
        send("\x1b")
        assert _until(lambda: not c.busy and TURN_CANCELLED in _texts(c))
        send("q2\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("/exit\r")

    code, _ = _drive_app(c, script)
    assert code == EXIT_OK
    assert _texts(c) == ["q1", "thinking", TURN_CANCELLED, "q2", "the answer"]
    assert turns.calls == [2, 2]


def test_e2e_escape_idle_keeps_input_and_stays_open() -> None:
    turns = FakeTurns("answer")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("abc")
        send("\x1b")
        time.sleep(0.3)  # past the escape timeout: Esc alone was handled
        send("\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("/exit\r")

    code, _ = _drive_app(c, script)
    assert code == EXIT_OK
    assert _texts(c) == ["abc", "the answer"]


def test_e2e_ctrl_d_other_key_disarms() -> None:
    c = _make(FakeTurns())

    def script(send: Callable[[str], None]) -> None:
        send("\x04")
        assert _until(lambda: _texts(c) == [EXIT_CONFIRM_NOTE])
        send("a")
        send("\x7f")  # backspace: the input is empty again
        send("\x04")  # asks again instead of exiting
        assert _until(lambda: _texts(c) == [EXIT_CONFIRM_NOTE] * 2)
        send("\r")  # Enter on the empty input disarms too
        send("\x04")
        assert _until(lambda: _texts(c) == [EXIT_CONFIRM_NOTE] * 3)
        send("\x04")

    code, _ = _drive_app(c, script)
    assert code == EXIT_OK
    assert _texts(c) == [EXIT_CONFIRM_NOTE] * 3


def test_e2e_ctrl_d_with_text_deletes_under_cursor() -> None:
    turns = FakeTurns("answer")
    c = _make(turns)

    def script(send: Callable[[str], None]) -> None:
        send("abc")
        send("\x1b[D")  # left: the cursor is on "c"
        send("\x04")
        send("\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("/quit\r")

    code, _ = _drive_app(c, script)
    assert code == EXIT_OK
    assert _texts(c) == ["ab", "the answer"]


# --------------------------------------------------------------------------
# input: history, multi-line, slash completion, placeholder (item 5)
# --------------------------------------------------------------------------


class RecordingController:
    """Fake controller: records what Enter submits and the notes."""

    def __init__(self) -> None:
        self.submitted: List[str] = []
        self.notes: List[str] = []

    def submit(self, text: str) -> str:
        self.submitted.append(text)
        return "handled"

    def add_note(self, text: str) -> None:
        self.notes.append(text)


def test_enter_action_sends_multiline_text_whole_and_keeps_history() -> None:
    fake = RecordingController()
    history = InputHistory()
    text = "why is web-01 in ERROR?\nit was resized at 10:00"
    action = enter_action(fake, text, history)  # type: ignore[arg-type]
    assert action == Action(clear_input=True)
    assert fake.submitted == [text]
    assert history.entries == (text,)
    enter_action(fake, "   ", history)  # type: ignore[arg-type]
    assert history.entries == (text,)
    assert enter_action(fake, "q") == Action(clear_input=True)  # type: ignore[arg-type]


def test_clear_keeps_the_input_history() -> None:
    c = _make(FakeTurns("answer"))
    history = InputHistory()
    enter_action(c, "q1", history)
    assert c.wait(WAIT)
    enter_action(c, "/clear", history)
    assert history.entries == ("q1", "/clear")
    assert history.previous("") == "/clear"
    assert history.previous("/clear") == "q1"


def test_menu_text() -> None:
    assert app_mod.menu_text("/he", 0) == "/help"
    assert app_mod.menu_text("/e", 0) == "/export"
    assert app_mod.menu_text("/e", 1) == "/exit"
    assert app_mod.menu_text("/e", 2) == "/export"
    assert app_mod.menu_text("/help", 0) == "/help"
    assert app_mod.menu_text("/zz", 0) is None
    assert app_mod.menu_text("why", 0) is None
    assert app_mod.menu_text("/he lo", 0) is None
    assert app_mod.menu_text("", 0) is None


def test_chat_fragments_question_lines_prompt_then_indent() -> None:
    lines = [(STYLE_USER, "a"), (STYLE_USER, "b"), (STYLE_ANSWER, "c"), (STYLE_USER, "d")]
    assert [t for _, t in chat_fragments(lines) if t != "\n"] == [
        "> ",
        "a",
        "  ",
        "b",
        "c",
        "> ",
        "d",
    ]
    assert app_mod.chat_rows(lines) == 4


def test_placeholder_style_rule_and_no_color() -> None:
    assert app_mod.STYLE_PLACEHOLDER == "class:placeholder"
    assert app_mod.STYLE_RULES["placeholder"]
    assert app_mod.style_rules({"NO_COLOR": "1"})["placeholder"] == "italic"


def _input_window(application: Any) -> Any:
    from prompt_toolkit.layout.controls import BufferControl

    (window,) = [
        w for w in application.layout.find_all_windows() if isinstance(w.content, BufferControl)
    ]
    return window


def test_input_window_placeholder_and_height() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.layout.processors import ConditionalProcessor
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    window = _input_window(application)
    control = window.content
    buffer = control.buffer
    assert buffer.multiline()
    first = window.preferred_height(80, 100)
    assert (first.preferred, first.max) == (1, 1)
    buffer.text = "a\nb\nc"
    assert window.preferred_height(80, 100).preferred == 3
    buffer.text = "\n" * 40
    assert window.preferred_height(80, 100).preferred == INPUT_MAX_ROWS
    [processor] = control.input_processors
    assert isinstance(processor, ConditionalProcessor)
    assert processor.filter() is False  # text in the buffer: no placeholder
    buffer.text = ""
    assert processor.filter() is True
    assert processor.processor.text == [(app_mod.STYLE_PLACEHOLDER, INPUT_PLACEHOLDER)]
    plain = app_mod.build_application(
        c, STATUS, input=inp, output=DummyOutput(), environ={"NO_COLOR": "1"}
    )
    attrs = plain.style.get_attrs_for_style_str(app_mod.STYLE_PLACEHOLDER)
    assert attrs.color in (None, "") and attrs.italic


def test_alt_enter_binding_and_escape_still_alone() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    keys = [tuple(b.keys) for b in application.key_bindings.bindings]
    assert keys.count((Keys.Escape, Keys.ControlM)) == 1
    escape = [b for b in application.key_bindings.bindings if tuple(b.keys) == (Keys.Escape,)]
    assert len(escape) == 1 and escape[0].eager() is False
    enter = [b for b in application.key_bindings.bindings if tuple(b.keys) == (Keys.ControlM,)]
    assert len(enter) == 1 and enter[0].eager() is True


def test_e2e_history_up_down() -> None:
    turns = FakeTurns("answer", "answer")
    c = _make(turns)
    seen: List[str] = []

    def script(send: Callable[[str], None]) -> None:
        send("first question\r")
        assert _until(lambda: len(turns.calls) == 1 and not c.busy)
        send("second question\r")
        assert _until(lambda: len(turns.calls) == 2 and not c.busy)
        send("draft")
        send("\x1b[A")  # Up
        send("\x1b[A")  # Up
        time.sleep(0.2)
        seen.append(application_holder[0].current_buffer.text)
        send("\x1b[A")  # Up at the oldest entry: kept
        send("\x1b[B")  # Down
        time.sleep(0.2)
        seen.append(application_holder[0].current_buffer.text)
        send("\x1b[B")  # Down: back to the draft
        time.sleep(0.2)
        seen.append(application_holder[0].current_buffer.text)
        send("\x03")  # clear nothing: idle Ctrl-C exits 130

    application_holder: List[Any] = []
    code, _ = _drive_app(c, script, application_holder)
    assert code == EXIT_INTERRUPTED
    assert seen == ["first question", "second question", "draft"]


def test_e2e_up_down_move_between_lines_first() -> None:
    turns = FakeTurns("answer")
    c = _make(turns)
    seen: List[Any] = []

    def script(send: Callable[[str], None]) -> None:
        send("old\r")
        assert _until(lambda: len(turns.calls) == 1 and not c.busy)
        send("line one")
        send("\x1b\r")  # Alt+Enter
        send("line two")
        send("\x1b[A")  # Up: to the first line, not the history
        time.sleep(0.2)
        buffer = application_holder[0].current_buffer
        seen.append((buffer.text, buffer.document.cursor_position_row))
        send("\x1b[A")  # Up on the first line: the history
        time.sleep(0.2)
        seen.append(buffer.text)
        send("\x1b[B")  # Down: back to the two-line draft
        time.sleep(0.2)
        seen.append(buffer.text)
        send("\x03")

    application_holder: List[Any] = []
    code, _ = _drive_app(c, script, application_holder)
    assert code == EXIT_INTERRUPTED
    assert seen == [("line one\nline two", 0), "old", "line one\nline two"]


def test_e2e_alt_enter_sends_two_lines_whole() -> None:
    turns = FakeTurns("answer")
    c = _make(turns)
    texts: List[str] = []

    def script(send: Callable[[str], None]) -> None:
        send("line one")
        send("\x1b\r")  # Alt+Enter: a line break, nothing sent
        send("line two")
        time.sleep(0.2)
        texts.append(application_holder[0].current_buffer.text)
        assert turns.calls == []
        send("\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        send("/exit\r")

    application_holder: List[Any] = []
    code, _ = _drive_app(c, script, application_holder)
    assert code == EXIT_OK
    assert texts == ["line one\nline two"]
    assert turns.calls == [2]
    assert c.lines()[0][1].startswith("line one")


def test_e2e_tab_completes_slash_command() -> None:
    c = _make(FakeTurns())
    seen: List[str] = []

    def script(send: Callable[[str], None]) -> None:
        send("/he")
        send("\t")
        time.sleep(0.2)
        seen.append(application_holder[0].current_buffer.text)
        send("\r")
        assert _until(lambda: len(_texts(c)) > 1)
        send("why\t")
        time.sleep(0.2)
        seen.append(application_holder[0].current_buffer.text)
        send("\x15")  # Ctrl-U: clear the line
        send("/quit\r")

    application_holder: List[Any] = []
    code, _ = _drive_app(c, script, application_holder)
    assert code == EXIT_OK
    assert seen == ["/help", "why"]
    assert _texts(c)[0] == agent_app.CHAT_HELP[0]  # "/help" ran


def test_build_application_layout_and_fragments() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns("tool"), clock=_Clock(10.0, 11.5))
    c.submit("q")
    assert c.wait(WAIT)
    c.toggle_last_tool()
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    assert application.full_screen is True
    windows = list(application.layout.find_all_windows())
    # Chat, the input box (rule, input, rule), slash menu, status, filler.
    assert len(windows) == 7
    chat, top, input_line, bottom, menu, status_bar, filler = (w.content for w in windows)
    assert isinstance(menu, FormattedTextControl)
    assert isinstance(chat, FormattedTextControl)
    assert windows[0].dont_extend_height()
    for rule in (windows[1], windows[3]):
        assert rule.char == app_mod.INPUT_RULE_CHAR and rule.style == app_mod.STYLE_INPUT_RULE
        assert rule.preferred_height(80, 100).preferred == 1
    assert windows[5].style == app_mod.STYLE_STATUS
    assert not windows[6].dont_extend_height()
    assert isinstance(input_line, BufferControl)
    assert application.layout.current_control is input_line
    fragments = to_formatted_text(chat.text)
    texts = [text for _, text in fragments]
    assert "<b>x</b>" in texts and "password=***" in texts
    assert all("\x1b" not in t and "hunter2" not in t for t in texts)
    styles = {style for style, _ in fragments}
    assert styles <= set(app_mod._KNOWN_STYLES) | {"", app_mod.STYLE_BANNER, app_mod.STYLE_PROMPT}
    # After the turn: the status, then the duration (usage() is zero: no tokens).
    assert [(s, t) for s, t, *_ in to_formatted_text(status_bar.text)] == [
        ("class:status", f"{STATUS}  |  last: 1.5s")
    ]
    # The banner (DummyOutput: 80 columns, so with the art) comes first.
    banner = banner_lines(__version__, STATUS, 80, app_mod.TUI_TIPS)
    assert [t for s, t in fragments if s == app_mod.STYLE_BANNER] == banner
    assert ASCII_ART[0] in banner
    # The chat pane follows the last line, banner and its empty line included.
    assert chat.get_cursor_position().y == len(banner) + 1 + len(c.lines()) - 1


def test_build_application_callable_status_follows_each_render() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output import DummyOutput

    current = {"text": "model: one", "fail": False}

    def status() -> str:
        if current["fail"]:
            raise LookupError("broken")
        return current["text"]

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, status, input=inp, output=DummyOutput())
    status_bar = _status_window(application)

    def shown() -> List[Tuple[str, str]]:
        return [(s, t) for s, t, *_ in to_formatted_text(status_bar.text)]

    assert shown() == [("class:status", "model: one")]
    current["text"] = "model: two\nx"
    assert shown() == [("class:status", "model: two x")]
    current["fail"] = True
    assert shown() == [("class:status", "model: two x")]


def test_e2e_callable_status_redrawn() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    screen = io.StringIO()
    output = Vt100_Output(screen, lambda: Size(rows=20, columns=100), enable_cpr=False)
    c = _make(FakeTurns())
    current = {"model": "first-model"}

    def script(send: Callable[[str], None]) -> None:
        assert _until(lambda: "first-model" in screen.getvalue())
        current["model"] = "second-model"
        send("/help\r")  # any change of the view redraws the screen
        assert _until(lambda: "second-model" in screen.getvalue())
        send("/exit\r")

    def status() -> str:
        return f"model: {current['model']}"

    assert _drive(c, script, output=output, status=status) == EXIT_OK


def test_view_changes_from_turn_thread_invalidate(monkeypatch) -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.application import Application
    from prompt_toolkit.output import DummyOutput

    threads: List[str] = []
    monkeypatch.setattr(
        Application, "invalidate", lambda self: threads.append(threading.current_thread().name)
    )
    c = _make(FakeTurns("answer"))
    with _pipe_input() as inp:
        app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    c.submit("q")
    assert c.wait(WAIT)
    assert THREAD_NAME in threads


def test_run_app_removes_on_change_and_maps_keyboard_interrupt(monkeypatch) -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.application import Application
    from prompt_toolkit.output import DummyOutput

    def interrupted(self: Any, *args: Any, **kw: Any) -> Any:
        raise KeyboardInterrupt

    redraws: List[int] = []
    monkeypatch.setattr(Application, "run", interrupted)
    monkeypatch.setattr(Application, "invalidate", lambda self: redraws.append(1))
    c = _make(FakeTurns())
    with _pipe_input() as inp:
        assert app_mod.run_app(c, STATUS, input=inp, output=DummyOutput()) == EXIT_INTERRUPTED
    c.submit("/help")  # the application is gone: no redraw requested
    assert redraws == []


# --------------------------------------------------------------------------
# status bar: last-turn statistics
# --------------------------------------------------------------------------


class _Clock:
    """Monotonic fake: gives ``values`` in turn, then repeats the last one."""

    def __init__(self, *values: float) -> None:
        self.values = list(values)

    def __call__(self) -> float:
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


def _usage_turn(usage: Usage, answer: str = "answer password=hunter2 sk-leak-1234567890") -> Any:
    def fake(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        kw["on_event"](TextDelta(answer + "\n"))
        done = list(messages) + [Message(role=ROLE_ASSISTANT, content=answer)]
        return TurnResult(
            messages=tuple(done), text=answer, stop_reason=STOP_DONE, steps=1, usage=usage
        )

    return fake


class _FakeController:
    def __init__(self, last: Any = None, error: Optional[BaseException] = None) -> None:
        self._last = last
        self._error = error

    @property
    def last_turn(self) -> Any:
        if self._error is not None:
            raise self._error
        return self._last


def test_status_bar_text_before_any_turn_is_the_status() -> None:
    c = _make(FakeTurns())
    assert app_mod.status_bar_text(c, STATUS) is STATUS


def test_status_bar_text_after_turn() -> None:
    c = _make(_usage_turn(Usage(1234, 567)), clock=_Clock(100.0, 112.34))
    c.submit("q")
    assert c.wait(WAIT)
    assert (
        app_mod.status_bar_text(c, STATUS)
        == f"{STATUS}  |  last: 12.3s | tokens: 1234 in / 567 out"
    )


def test_status_bar_text_without_usage_shows_duration_only() -> None:
    c = _make(_usage_turn(Usage()), clock=_Clock(1.0, 3.5))
    c.submit("q")
    assert c.wait(WAIT)
    text = app_mod.status_bar_text(c, STATUS)
    assert text == f"{STATUS}  |  last: 2.5s"
    assert "tokens" not in text


def test_status_bar_text_never_shows_provider_text() -> None:
    c = _make(_usage_turn(Usage(1, 2)), clock=_Clock(1.0, 2.0))
    c.submit("q")
    assert c.wait(WAIT)
    text = app_mod.status_bar_text(c, STATUS)
    stats = text[len(STATUS) :]
    assert stats == "  |  last: 1.0s | tokens: 1 in / 2 out"
    assert "hunter2" not in text and "sk-leak" not in text and "answer" not in text


def test_status_bar_text_clear_restores_the_status() -> None:
    c = _make(_usage_turn(Usage(1, 2)), clock=_Clock(1.0, 2.0))
    c.submit("q")
    assert c.wait(WAIT)
    c.submit("/clear")
    assert app_mod.status_bar_text(c, STATUS) == STATUS


@pytest.mark.parametrize(
    "controller",
    [
        object(),  # no last_turn
        _FakeController(error=RuntimeError("password=hunter2")),
        _FakeController(last="last: 99s"),  # not a LastTurn: no free text
        _FakeController(last=(1.0, Usage(1, 2))),
        _FakeController(last=app_mod.LastTurn(seconds=None, usage=Usage())),
        _FakeController(last=app_mod.LastTurn(seconds=float("nan"), usage="tokens")),
    ],
)
def test_status_bar_text_falls_back_to_the_status(controller: Any) -> None:
    assert app_mod.status_bar_text(controller, STATUS) == STATUS


def test_status_bar_text_turn_stats_failure_falls_back(monkeypatch) -> None:
    def broken(seconds: Any, usage: Any) -> str:
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(app_mod, "turn_stats", broken)
    last = app_mod.LastTurn(seconds=1.0, usage=Usage(1, 2))
    assert app_mod.status_bar_text(_FakeController(last), STATUS) == STATUS


def test_status_bar_text_one_line_and_capped() -> None:
    last = app_mod.LastTurn(seconds=1.0, usage=Usage(1, 2))
    long_status = "a\nb\r" + "x" * 1000
    text = app_mod.status_bar_text(_FakeController(last), long_status)
    assert "\n" not in text and "\r" not in text
    assert len(text) == agent_app.MAX_LINE_CHARS
    assert text.startswith("a b ")
    short = app_mod.status_bar_text(_FakeController(last), "s\nt")
    assert short == "s t  |  last: 1.0s | tokens: 1 in / 2 out"


def _status_window(application: Any) -> Any:
    windows = [w for w in application.layout.find_all_windows() if w.style == app_mod.STYLE_STATUS]
    assert len(windows) == 1
    return windows[0].content


def test_status_bar_window_shows_statistics_but_banner_never_does() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output import DummyOutput

    c = _make(_usage_turn(Usage(10, 20)), clock=_Clock(1.0, 4.0))
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    status = _status_window(application)

    def bar() -> List[Tuple[str, str]]:
        return [(s, t) for s, t, *_ in to_formatted_text(status.text)]

    def banner() -> List[str]:
        chat = _banner_window(application)
        return [t for s, t, *_ in to_formatted_text(chat.text) if s == app_mod.STYLE_BANNER]

    # Before the first turn: byte for byte the status text.
    assert bar() == [(app_mod.STYLE_STATUS, STATUS)]
    before_banner = banner()
    c.submit("q")
    assert c.wait(WAIT)
    assert bar() == [(app_mod.STYLE_STATUS, f"{STATUS}  |  last: 3.0s | tokens: 10 in / 20 out")]
    after_banner = banner()
    assert after_banner == before_banner
    assert not any("last:" in t or "tokens:" in t for t in after_banner)
    c.submit("/clear")
    assert bar() == [(app_mod.STYLE_STATUS, STATUS)]


def test_status_bar_window_callable_status_and_no_color() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output import DummyOutput

    c = _make(_usage_turn(Usage(1, 1)), clock=_Clock(1.0, 2.0))
    with _pipe_input() as inp:
        application = app_mod.build_application(
            c, lambda: "line1\nline2", input=inp, output=DummyOutput(), environ={"NO_COLOR": "1"}
        )
    c.submit("q")
    assert c.wait(WAIT)
    texts = [t for _, t, *_ in to_formatted_text(_status_window(application).text)]
    assert texts == ["line1 line2  |  last: 1.0s | tokens: 1 in / 1 out"]
    attrs = application.style.get_attrs_for_style_str(app_mod.STYLE_STATUS)
    assert not attrs.reverse and attrs.color in (None, "")


# --------------------------------------------------------------------------
# chat scroll (keyboard) and the "new messages" marker
# --------------------------------------------------------------------------


def test_chat_fragments_marker_and_last_row() -> None:
    lines = [(STYLE_ANSWER, f"l{i}") for i in range(5)]
    fragments = chat_fragments(lines, ["B"], "P", marker="M", last_row=3)
    texts = [t for _, t in fragments if t != "\n"]
    # banner, empty line, l0, l1 (rows 0..3), then the marker and the progress.
    assert texts == ["B", "", "l0", "l1", "M", "P"]
    assert (app_mod.STYLE_SCROLL_MARKER, "M") in fragments
    assert app_mod.chat_rows(lines, ["B"], "P", "M", 3) == 6
    # Without last_row every row; a last_row past the end changes nothing.
    assert app_mod.chat_rows(lines, ["B"]) == 7
    assert chat_fragments(lines, ["B"], last_row=99) == chat_fragments(lines, ["B"])
    assert app_mod.chat_rows(lines, ["B"], last_row=99) == 7
    # The marker text is flattened like every other line.
    assert (app_mod.STYLE_SCROLL_MARKER, "a b") in chat_fragments([], marker="a\nb")


def test_scroll_marker_style_rule_and_no_color() -> None:
    assert app_mod.STYLE_SCROLL_MARKER == "class:scroll-marker"
    assert "scroll-marker" in app_mod.STYLE_RULES
    plain = app_mod.style_rules({"NO_COLOR": "1"})["scroll-marker"]
    assert plain == "bold"


def test_pane_rows_fallback() -> None:
    class Info:
        def __init__(self, rows: Any) -> None:
            self.window_height = rows

    class Win:
        def __init__(self, info: Any) -> None:
            self.render_info = info

    assert app_mod.pane_rows(Win(Info(33))) == 33
    for bad in (0, -1, True, None, "20"):
        assert app_mod.pane_rows(Win(Info(bad))) == PAGE_ROWS_FALLBACK
    assert app_mod.pane_rows(Win(None)) == PAGE_ROWS_FALLBACK
    assert app_mod.pane_rows(None) == PAGE_ROWS_FALLBACK


def test_scroll_after_enter() -> None:
    def scrolled() -> ChatScroll:
        s = ChatScroll()
        s.update(100)
        s.page_up(30)
        s.update(110)
        return s

    for blank in ("", "   ", "\n"):
        s = scrolled()
        app_mod.scroll_after_enter(s, blank)
        assert not s.follow and s.position == 69 and s.has_new
    for sent in ("why?", "/help", "/export x.md", "/nope"):
        s = scrolled()
        app_mod.scroll_after_enter(s, sent)
        assert s.follow and s.position == 109 and not s.has_new
    s = scrolled()
    app_mod.scroll_after_enter(s, " /clear ")
    assert s.follow and s.total == 0 and s.position == 0


def test_scroll_bindings_exist() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    keys = [tuple(b.keys) for b in application.key_bindings.bindings]
    for key in (Keys.PageUp, Keys.PageDown, Keys.ShiftUp, Keys.ShiftDown, Keys.Home, Keys.End):
        assert keys.count((key,)) == 1, key
    # Up/Down without Shift stay the input keys: one binding each for the
    # input/history and one for the slash menu (filtered, never both).
    assert keys.count((Keys.Up,)) == 2 and keys.count((Keys.Down,)) == 2


class _Stream:
    """``run_turn`` fake: ``first`` answer lines, then ``more`` lines once asked.

    Waits for the cancel at the end (the turn keeps running meanwhile).
    """

    def __init__(self, first: int = 80, more: int = 20) -> None:
        self.first = first
        self.more = more
        self.started = threading.Event()
        self.go_on = threading.Event()
        self.emitted = threading.Event()

    def __call__(self, provider: Any, messages: Any, **kw: Any) -> TurnResult:
        on_event, cancel = kw["on_event"], kw["cancel"]
        for i in range(self.first):
            on_event(TextDelta(f"line {i}\n"))
        self.started.set()
        if self.go_on.wait(WAIT):
            for i in range(self.more):
                on_event(TextDelta(f"more {i}\n"))
        self.emitted.set()
        cancel.wait(WAIT)
        return _result(messages, STOP_CANCELLED)


def _chat_window(application: Any) -> Any:
    return list(application.layout.find_all_windows())[0]


def _shown_line(application: Any, index: int) -> List[Tuple[str, str]]:
    """The non-empty fragments of one line of the last rendered chat pane."""
    info = _chat_window(application).render_info
    if info is None:
        return []
    content = info.ui_content
    if index < 0:
        index += content.line_count
    return [(f[0], f[1]) for f in content.get_line(index) if f[1]]


def _last_shown_style(application: Any) -> Optional[str]:
    fragments = _shown_line(application, -1)
    return fragments[0][0] if fragments else None


PAGE_UP = "\x1b[5~"
PAGE_DOWN = "\x1b[6~"
SHIFT_UP = "\x1b[1;2A"
SHIFT_DOWN = "\x1b[1;2B"
HOME = "\x1b[H"
END = "\x1b[F"


def test_e2e_page_up_keeps_position_while_streaming_then_end() -> None:
    turns = _Stream()
    c = _make(turns)
    scroll = ChatScroll()
    holder: List[Any] = []
    seen: dict = {}

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert turns.started.wait(WAIT)
        assert _until(lambda: scroll.total > 80 and scroll.follow)
        send(PAGE_UP)
        assert _until(lambda: not scroll.follow)
        position = scroll.position
        seen["page_up"] = (position, scroll.total)
        send(PAGE_DOWN)
        send(PAGE_UP)
        assert _until(lambda: scroll.position == position and not scroll.follow)
        # The turn keeps streaming: the position stays, the marker shows.
        turns.go_on.set()
        assert turns.emitted.wait(WAIT)
        assert _until(lambda: scroll.total >= seen["page_up"][1] + 20)
        assert _until(lambda: _last_shown_style(holder[0]) == app_mod.STYLE_PROGRESS)
        assert scroll.position == position and scroll.has_new
        window = _chat_window(holder[0])
        assert _until(lambda: window.render_info.ui_content.line_count == position + 3)
        info = window.render_info
        marker = _shown_line(holder[0], position + 1)
        assert marker == [(app_mod.STYLE_SCROLL_MARKER, marker_line(80))]
        # The kept row is the last conversation row shown, the progress below.
        assert info.last_visible_line() == position + 2
        send(END)
        assert _until(lambda: scroll.follow and not scroll.has_new)
        assert _until(lambda: window.render_info.ui_content.line_count == scroll.total + 1)
        assert all(
            _shown_line(holder[0], i)[:1] != [(app_mod.STYLE_SCROLL_MARKER, marker_line(80))]
            for i in range(window.render_info.ui_content.line_count)
        )
        seen["end"] = scroll.position
        send("\x03")  # cancel the turn
        assert _until(lambda: not c.busy)
        send("/exit\r")

    code, _ = _drive_app(c, script, holder, scroll=scroll)
    assert code == EXIT_OK
    position, total = seen["page_up"]
    # One page: the 40 rows of DummyOutput less the two lines of the input
    # box, the input, the status bar and the progress line.
    assert position == total - 1 - (40 - 4 - 1)
    assert seen["end"] >= total - 1
    texts = "\n".join(_texts(c))
    assert "more 19" in texts


def test_e2e_shift_arrows_home_end_and_clear() -> None:
    def tall(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        for i in range(80):
            kw["on_event"](TextDelta(f"line {i}\n"))
        done = list(messages) + [Message(role=ROLE_ASSISTANT, content="x")]
        return _result(done)

    c = _make(tall)
    scroll = ChatScroll()
    holder: List[Any] = []
    seen: List[Any] = []

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert _until(lambda: not c.busy and scroll.total > 80 and scroll.follow)
        last = scroll.position
        send(SHIFT_UP)
        assert _until(lambda: scroll.position == last - 1 and not scroll.follow)
        send(SHIFT_DOWN)
        assert _until(lambda: scroll.follow and scroll.position == last)
        # Home/End with text in the input move the input cursor only.
        buffer = holder[0].current_buffer
        send("abc")
        send(HOME)
        assert _until(lambda: buffer.text == "abc" and buffer.cursor_position == 0)
        send(END)
        assert _until(lambda: buffer.cursor_position == 3)
        seen.append(scroll.follow)
        send("\x15")  # Ctrl-U: clear the input
        assert _until(lambda: buffer.text == "")
        # On an empty input Home goes to the top of the chat (row 0 shown).
        send(HOME)
        assert _until(lambda: scroll.at_top)
        assert _until(lambda: _chat_window(holder[0]).render_info.first_visible_line() == 0)
        send(END)
        assert _until(lambda: scroll.follow)
        send(PAGE_UP)
        assert _until(lambda: not scroll.follow)
        # /clear resets the scroll to follow.
        send("/clear\r")
        assert _until(lambda: scroll.follow and len(_texts(c)) == 1)
        assert "line 79" not in _texts(c)
        send("\x03")

    code, _ = _drive_app(c, script, holder, scroll=scroll)
    assert code == EXIT_INTERRUPTED
    assert seen == [True]


# --------------------------------------------------------------------------
# chat scroll (mouse wheel) and a click on the "new messages" marker
# --------------------------------------------------------------------------


def _sgr(button: int, x: int, y: int, release: bool = False) -> str:
    """An xterm SGR mouse report; ``x``/``y`` 0-based screen cells."""
    return f"\x1b[<{button};{x + 1};{y + 1}{'m' if release else 'M'}"


WHEEL_UP_AT_TOP = _sgr(64, 0, 0)
WHEEL_DOWN_AT_TOP = _sgr(65, 0, 0)


def _marker_screen_row(application: Any) -> Optional[int]:
    """The screen row of the marker in the last render (no wrapped lines); None without it."""
    window = _chat_window(application)
    info = window.render_info
    if info is None:
        return None
    content = info.ui_content
    for index in range(content.line_count):
        if _shown_line(application, index)[:1] == [(app_mod.STYLE_SCROLL_MARKER, marker_line(80))]:
            return index - window.vertical_scroll
    return None


def test_mouse_support_off_at_start_and_mouse_binding_loaded() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    # R5-5: selection first; the mouse scroll is one F2 away.
    assert application.mouse_support() is False


def test_e2e_mouse_wheel_scroll_marker_and_click() -> None:
    turns = _Stream()
    c = _make(turns)
    scroll = ChatScroll()
    holder: List[Any] = []
    seen: dict = {}

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert turns.started.wait(WAIT)
        assert _until(lambda: scroll.total > 80 and scroll.follow)
        last = scroll.position
        send(WHEEL_UP_AT_TOP)
        assert _until(lambda: not scroll.follow and scroll.position == last - WHEEL_ROWS)
        send(WHEEL_UP_AT_TOP)
        assert _until(lambda: scroll.position == last - 2 * WHEEL_ROWS)
        position = scroll.position
        # Streaming more rows keeps the position and shows the marker.
        turns.go_on.set()
        assert turns.emitted.wait(WAIT)
        assert _until(lambda: scroll.total >= last + 1 + 20)
        assert _until(lambda: _marker_screen_row(holder[0]) is not None)
        assert scroll.position == position and scroll.has_new and not scroll.follow
        row = _marker_screen_row(holder[0])
        # A click elsewhere (first row) and a button press alone on the
        # marker change nothing.
        send(_sgr(0, 0, 0) + _sgr(0, 0, 0, release=True))
        send(_sgr(0, 2, row))
        time.sleep(0.2)
        assert scroll.position == position and scroll.has_new
        # Wheel down moves down but not yet to the bottom.
        send(WHEEL_DOWN_AT_TOP)
        assert _until(lambda: scroll.position == position + WHEEL_ROWS)
        assert not scroll.follow
        # The release of the click on the marker goes back to the bottom.
        assert _until(lambda: _marker_screen_row(holder[0]) is not None)
        row = _marker_screen_row(holder[0])
        send(_sgr(0, 2, row) + _sgr(0, 2, row, release=True))
        assert _until(lambda: scroll.follow and not scroll.has_new)
        assert _until(lambda: _marker_screen_row(holder[0]) is None)
        # Wheel up then wheel down until the last row follows again.
        send(WHEEL_UP_AT_TOP)
        assert _until(lambda: not scroll.follow)
        send(WHEEL_DOWN_AT_TOP)
        assert _until(lambda: scroll.follow and not scroll.has_new)
        seen["done"] = True
        send("\x03")  # cancel the turn
        assert _until(lambda: not c.busy)
        send("/exit\r")

    code, _ = _drive_app(c, script, holder, scroll=scroll)
    assert code == EXIT_OK
    assert seen == {"done": True}


def test_e2e_mouse_wheel_over_input_keeps_text_and_esc_still_cancels() -> None:
    turns = _Stream()
    c = _make(turns)
    scroll = ChatScroll()
    holder: List[Any] = []

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert turns.started.wait(WAIT)
        assert _until(lambda: scroll.total > 80 and scroll.follow)
        buffer = holder[0].current_buffer
        send("abc")
        assert _until(lambda: buffer.text == "abc")
        # DummyOutput: 40 rows; the input is the last one.
        send(_sgr(64, 1, 39))
        send(_sgr(65, 1, 39))
        time.sleep(0.2)
        assert buffer.text == "abc" and scroll.follow
        # A wheel report on the chat and then Esc alone: the mouse report
        # (which also starts with ESC) is no Esc, the Esc cancels the turn.
        send(WHEEL_UP_AT_TOP)
        assert _until(lambda: not scroll.follow)
        assert c.busy
        send("\x1b")
        assert _until(lambda: not c.busy and TURN_CANCELLED in _texts(c))
        assert buffer.text == "abc"
        send("\x15")
        send("/exit\r")

    code, _ = _drive_app(c, script, holder, scroll=scroll)
    assert code == EXIT_OK
    assert "q" in _texts(c)


def test_readme_documents_mouse_wheel_marker_click_and_shift_drag() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    text = " ".join(readme.split())
    assert "Mouse wheel scrolling is not supported" not in text
    assert f"scrolls it by {WHEEL_ROWS} lines per notch" in text
    assert f"a click on the `{marker_line(80)}` line jumps back to the bottom" in text
    assert "Shift held down while dragging" in text
    # R5-5: the selection mode is the default and F2 turns the wheel on.
    assert "on when the chat opens" in text and "plain drag (no Shift" in text
    assert "`mouse scroll (F2: back to text selection)`" in text


# --------------------------------------------------------------------------
# banner credential line (M5.5 R4-e5c)
# --------------------------------------------------------------------------

CREDENTIAL_LINES = [
    agent_app.CREDENTIAL_ADMIN,
    "credential: reader",
    "credential: member",
    "credential: unknown",
    agent_app.CREDENTIAL_UNREADABLE,
]


def _pane_lines(application: Any) -> List[str]:
    from prompt_toolkit.formatted_text import to_formatted_text

    texts = to_formatted_text(_banner_window(application).text)
    return "".join(t for _, t, *_ in texts).split("\n")


@pytest.mark.parametrize("line", CREDENTIAL_LINES)
def test_banner_credential_line_right_after_status(line: str) -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(
            c, STATUS, input=inp, output=DummyOutput(), credential=line
        )
    expected = banner_lines(__version__, STATUS, 80, app_mod.TUI_TIPS, line)
    fragments = to_formatted_text(_banner_window(application).text)
    assert [t for s, t, *_ in fragments if s == app_mod.STYLE_BANNER] == expected
    pane = _pane_lines(application)
    assert pane[pane.index(STATUS) + 1] == line
    assert pane[pane.index(STATUS) + 2] == app_mod.TUI_TIPS
    assert pane.count(line) == 1


def test_banner_without_credential_is_unchanged() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        default = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
        none = app_mod.build_application(
            c, STATUS, input=inp, output=DummyOutput(), credential=None
        )
    expected = banner_lines(__version__, STATUS, 80, app_mod.TUI_TIPS)
    assert _pane_lines(default)[: len(expected)] == expected
    assert _pane_lines(none) == _pane_lines(default)
    assert not any(text.startswith("credential:") for text in _pane_lines(default))


@pytest.mark.parametrize("bad", [b"credential: reader", 1, ["credential: reader"], object()])
def test_build_application_refuses_a_credential_that_is_not_text(bad: Any) -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp, pytest.raises(TypeError, match="^banner credential must be a"):
        app_mod.build_application(c, STATUS, input=inp, output=DummyOutput(), credential=bad)


def test_run_app_passes_the_credential_line(monkeypatch) -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.application import Application
    from prompt_toolkit.output import DummyOutput

    seen: List[List[str]] = []

    def run(self: Any, *args: Any, **kw: Any) -> int:
        seen.append(_pane_lines(self))
        return EXIT_OK

    monkeypatch.setattr(Application, "run", run)
    c = _make(FakeTurns())
    line = "credential: reader"
    with _pipe_input() as inp:
        code = app_mod.run_app(
            c, STATUS, input=inp, output=DummyOutput(), credential=line, inline=False
        )
    assert code == EXIT_OK
    (pane,) = seen
    assert pane[pane.index(STATUS) + 1] == line


# --------------------------------------------------------------------------
# slash menu under the input box (both providers share build_application)
# --------------------------------------------------------------------------


def _menu_window(application: Any) -> Any:
    windows = list(application.layout.find_all_windows())
    assert windows[4].style == app_mod.STYLE_MENU
    return windows[4]


def _menu_state(application: Any) -> Tuple[bool, List[Tuple[str, str]]]:
    """Whether the last render showed the menu, and its (style, text) rows."""
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text

    window = _menu_window(application)
    shown = window in application.layout.visible_windows
    rows = [(st, t) for st, t, *_ in to_formatted_text(window.content.text) if t != "\n"]
    return shown, rows


def _claude_controller() -> Any:
    from tests.test_tui_claude_controller import FakeSession
    from tests.test_tui_claude_controller import _make as make_claude

    return make_claude(FakeSession())


DOWN = "\x1b[B"
UP = "\x1b[A"


@pytest.mark.parametrize("provider", ["openai-compat", "claude-code"])
def test_e2e_slash_menu(provider: str) -> None:
    c = _make(FakeTurns()) if provider == "openai-compat" else _claude_controller()
    seen: List[Tuple[bool, List[Tuple[str, str]]]] = []
    inputs: List[str] = []

    def look() -> None:
        time.sleep(0.3)  # let the redraw of the last key run
        seen.append(_menu_state(application_holder[0]))
        inputs.append(_input_window(application_holder[0]).content.buffer.text)

    def script(send: Callable[[str], None]) -> None:
        look()  # 0: empty input, no menu
        send("/")
        look()  # 1: every command, the first selected
        send(DOWN)
        look()  # 2: the second selected
        send(UP + UP)
        look()  # 3: wrapped to the last
        send("\x15")  # Ctrl-U
        send("/e")
        look()  # 4: /export /exit, selection back to the first
        send(DOWN + "\t")
        look()  # 5: Tab took /exit, one row left
        send("\x15")
        send("/he\r")  # Enter runs the selected /help
        assert _until(lambda: len(c.lines()) > 0)
        look()  # 6: input cleared, no menu
        send("why is /help LEAKMARK")
        look()  # 7: a question: no menu
        send("\x15")
        send("/zzLEAKMARK")
        look()  # 8: no match
        send("\x1b")  # Esc closes the menu (clears the input)
        look()  # 9
        send("\x03")  # idle Ctrl-C exits 130

    application_holder: List[Any] = []
    code, application = _drive_app(c, script, application_holder)
    assert code == EXIT_INTERRUPTED
    sel, plain = app_mod.STYLE_MENU_SELECTED, app_mod.STYLE_MENU

    def names(rows: List[Tuple[str, str]]) -> List[str]:
        return [t.split()[1] if t.startswith("> ") else t.split()[0] for _, t in rows]

    assert seen[0][0] is False
    assert seen[1][0] is True and names(seen[1][1]) == list(SLASH_COMMANDS)
    assert [st for st, _ in seen[1][1]] == [sel] + [plain] * (len(SLASH_COMMANDS) - 1)
    assert seen[2][1][1][0] == sel and seen[2][1][1][1].startswith("> /clear")
    assert seen[3][1][-1][0] == sel and seen[3][1][-1][1].startswith("> /copy")
    assert names(seen[4][1]) == ["/export", "/exit"] and seen[4][1][0][0] == sel
    assert inputs[5] == "/exit" and names(seen[5][1]) == ["/exit"]
    assert _texts(c)[0] == agent_app.CHAT_HELP[0] or "/help" in " ".join(_texts(c))
    assert seen[6][0] is False and inputs[6] == ""
    assert seen[7][0] is False
    assert seen[8] == (True, [(plain, "no matching command; /help lists commands")])
    assert seen[9][0] is False and inputs[9] == ""
    assert all("LEAKMARK" not in t for _, rows in seen for _, t in rows)


def test_slash_menu_window_style_and_no_color() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.layout import ConditionalContainer
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(
            c, STATUS, input=inp, output=DummyOutput(), environ={"NO_COLOR": "1"}
        )
    children = application.layout.container.get_children()
    assert len(children) == 7
    menu = children[4]
    assert isinstance(menu, ConditionalContainer)
    window = _menu_window(application)
    buffer = _input_window(application).content.buffer
    assert menu.filter() is False
    buffer.text = "/e"
    assert menu.filter() is True
    height = window.preferred_height(80, 100)
    assert (height.preferred, height.max) == (2, 2)
    buffer.text = "/"
    assert window.preferred_height(80, 100).preferred == len(SLASH_COMMANDS)
    buffer.text = "/e "
    assert menu.filter() is False
    attrs = application.style.get_attrs_for_style_str(app_mod.STYLE_MENU_SELECTED)
    assert attrs.color in (None, "") and attrs.bold
    prompt = application.style.get_attrs_for_style_str(app_mod.STYLE_PROMPT)
    assert prompt.color in (None, "") and prompt.bold


def test_input_line_prompt_prefix() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    window = _input_window(application)
    assert window.get_line_prefix(0, 0) == [(app_mod.STYLE_PROMPT, "> ")]
    assert window.get_line_prefix(1, 0) == [(app_mod.STYLE_PROMPT, "  ")]
    assert window.get_line_prefix(0, 1) == [(app_mod.STYLE_PROMPT, "  ")]


def test_e2e_input_box_follows_the_conversation() -> None:
    c = _make(FakeTurns())
    holder: List[Any] = []
    rows: List[int] = []

    def chat_height() -> int:
        return holder[0].layout.container.get_children()[0].render_info.window_height

    def script(send: Callable[[str], None]) -> None:
        time.sleep(0.3)
        rows.append(chat_height())
        send("q\r")
        assert _until(lambda: len(c.lines()) >= 2)
        time.sleep(0.3)
        rows.append(chat_height())
        send("\x03")

    _drive_app(c, script, holder)
    banner = banner_lines(__version__, STATUS, 80, app_mod.TUI_TIPS)
    # Only as high as the banner, its empty line and the conversation.
    assert rows[0] == len(banner) + 1
    assert rows[1] == len(banner) + 1 + len(c.lines())


# --------------------------------------------------------------------------
# selection mode (on at start, R5-5): mouse capture off so the terminal can
# select text; F2 turns the mouse scroll on and off
# --------------------------------------------------------------------------

F2 = "\x1bOQ"


def test_selection_mode_pure_state() -> None:
    mode = app_mod.SelectionMode()
    assert mode.active is True and mode.mouse_enabled() is False
    assert mode.toggle() is False
    assert mode.active is False and mode.mouse_enabled() is True
    assert mode.toggle() is True
    assert mode.active is True and mode.mouse_enabled() is False


def test_selection_mode_marker_is_fixed_ascii() -> None:
    marker = app_mod.MOUSE_MODE_MARKER
    assert marker == "mouse scroll (F2: back to text selection)"
    assert marker.isascii() and marker.isprintable()


def test_status_bar_text_mouse_off_is_unchanged() -> None:
    last = app_mod.LastTurn(seconds=1.0, usage=Usage(1, 2))
    for controller in (object(), _FakeController(last)):
        assert app_mod.status_bar_text(controller, STATUS, False) == app_mod.status_bar_text(
            controller, STATUS
        )
    assert app_mod.status_bar_text(object(), STATUS, False) is STATUS
    # Anything but True is "off".
    assert app_mod.status_bar_text(object(), STATUS, 1) is STATUS  # type: ignore[arg-type]


def test_status_bar_text_mouse_on() -> None:
    marker = app_mod.MOUSE_MODE_MARKER
    assert app_mod.status_bar_text(object(), STATUS, True) == f"{marker}  |  {STATUS}"
    last = app_mod.LastTurn(seconds=1.0, usage=Usage(1, 2))
    assert (
        app_mod.status_bar_text(_FakeController(last), STATUS, True)
        == f"{marker}  |  {STATUS}  |  last: 1.0s | tokens: 1 in / 2 out"
    )
    broken = _FakeController(error=RuntimeError("password=hunter2"))
    text = app_mod.status_bar_text(broken, STATUS, True)
    assert text == f"{marker}  |  {STATUS}" and "hunter2" not in text


def test_status_bar_text_mouse_on_one_line_and_capped() -> None:
    last = app_mod.LastTurn(seconds=1.0, usage=Usage(1, 2))
    text = app_mod.status_bar_text(_FakeController(last), "a\nb\r" + "x" * 1000, True)
    assert "\n" not in text and "\r" not in text
    assert len(text) == agent_app.MAX_LINE_CHARS
    # The marker comes first: the cut never hides it.
    assert text.startswith(app_mod.MOUSE_MODE_MARKER + "  |  a b ")
    short = app_mod.status_bar_text(object(), "s\nt", True)
    assert short == app_mod.MOUSE_MODE_MARKER + "  |  s t"


def test_status_bar_text_mouse_never_raises(monkeypatch) -> None:
    # A failing flatten of the joined line gives the marker alone.
    monkeypatch.setattr(app_mod, "_LINE_BREAKS", None)
    text = app_mod.status_bar_text(object(), STATUS, True)
    assert text == app_mod.MOUSE_MODE_MARKER


def test_f2_binding_exists_once_and_mouse_support_is_a_filter() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.filters import Filter
    from prompt_toolkit.keys import Keys
    from prompt_toolkit.output import DummyOutput

    c = _make(FakeTurns())
    with _pipe_input() as inp:
        application = app_mod.build_application(c, STATUS, input=inp, output=DummyOutput())
    found = [b for b in application.key_bindings.bindings if tuple(b.keys) == (Keys.F2,)]
    assert len(found) == 1
    assert isinstance(application.mouse_support, Filter)
    # R5-5: the chat opens in the selection mode (mouse capture off).
    assert application.mouse_support() is False


def test_e2e_f2_toggles_mouse_support_marker_and_keeps_input() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text

    turns = FakeTurns("answer")
    c = _make(turns)
    holder: List[Any] = []
    seen: List[Any] = []

    def bar() -> str:
        status = _status_window(holder[0])
        return "".join(t for _, t, *_ in to_formatted_text(status.text))

    def script(send: Callable[[str], None]) -> None:
        assert _until(lambda: bool(holder))
        application = holder[0]
        buffer = application.current_buffer
        assert application.mouse_support() is False
        assert bar() == STATUS
        send("half typed")
        assert _until(lambda: buffer.text == "half typed")
        send(F2)
        assert _until(lambda: application.mouse_support() is True)
        assert _until(lambda: bar() == f"{app_mod.MOUSE_MODE_MARKER}  |  {STATUS}")
        assert buffer.text == "half typed" and buffer.cursor_position == len("half typed")
        # Typing and Enter work as before while the mouse scroll is on.
        send(" q\r")
        assert _until(lambda: "the answer" in _texts(c) and not c.busy)
        assert application.mouse_support() is True
        with_stats = app_mod.status_bar_text(c, STATUS)
        assert with_stats.startswith(STATUS + "  |  last: ")
        assert _until(lambda: bar() == f"{app_mod.MOUSE_MODE_MARKER}  |  {with_stats}")
        send(F2)
        assert _until(lambda: application.mouse_support() is False)
        # Selection again: byte for byte the status bar without the marker.
        assert _until(lambda: bar() == with_stats)
        seen.append(buffer.text)
        send("/exit\r")

    code, _ = _drive_app(c, script, holder)
    assert code == EXIT_OK
    assert _texts(c) == ["half typed q", "the answer"]
    assert seen == [""]
    assert turns.calls == [2]


def test_e2e_f2_during_a_turn_does_not_cancel_and_keys_still_work() -> None:
    pytest.importorskip("prompt_toolkit")
    turns = _Stream()
    c = _make(turns)
    scroll = ChatScroll()
    holder: List[Any] = []
    seen: List[Any] = []

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert turns.started.wait(WAIT)
        assert _until(lambda: scroll.total > 80 and scroll.follow)
        application = holder[0]
        assert application.mouse_support() is False
        send(F2)
        assert _until(lambda: application.mouse_support() is True)
        send(F2)
        assert _until(lambda: application.mouse_support() is False)
        time.sleep(0.1)
        assert c.busy  # F2 never cancels the turn
        # Keyboard scroll keys work in the selection mode.
        send(PAGE_UP)
        assert _until(lambda: not scroll.follow)
        send(PAGE_DOWN)
        send(END)
        assert _until(lambda: scroll.follow)
        send(SHIFT_UP)
        assert _until(lambda: not scroll.follow)
        send(SHIFT_DOWN)
        assert _until(lambda: scroll.follow)
        # Esc still cancels the turn.
        send("\x1b")
        assert _until(lambda: not c.busy and TURN_CANCELLED in _texts(c))
        seen.append(application.mouse_support())
        send(F2)
        assert _until(lambda: application.mouse_support() is True)
        # The wheel scrolls again once the mode is off.
        send(WHEEL_UP_AT_TOP)
        assert _until(lambda: not scroll.follow)
        send("/exit\r")

    code, _ = _drive_app(c, script, holder, scroll=scroll)
    assert code == EXIT_OK
    assert seen == [False]


def test_selection_toggle_has_no_io_process_or_escape() -> None:
    source = APP.read_text(encoding="utf-8")
    tree = ast.parse(source)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SelectionMode")
    segment = ast.get_source_segment(source, cls) or ""
    for word in ("open(", "write", "subprocess", "\\x1b", "\\033", "print(", "os."):
        assert word not in segment, word


def test_menu_enter() -> None:
    assert app_mod.menu_enter("why", 0, False) == (None, True)
    assert app_mod.menu_enter("/zz", 0, False) == (None, True)
    assert app_mod.menu_enter("/he", 0, False) == ("/help", True)
    assert app_mod.menu_enter("/exit", 0, False) == ("/exit", True)
    # Several candidates, the selection untouched: only completes.
    assert app_mod.menu_enter("/e", 0, False) == ("/export", False)
    assert app_mod.menu_enter("/ex", 0, False) == ("/export", False)
    # Chosen with Up/Down: runs.
    assert app_mod.menu_enter("/e", 1, True) == ("/exit", True)
    assert app_mod.menu_enter("/e", 0, 1) == ("/export", False)  # type: ignore[arg-type]


def test_e2e_enter_on_ambiguous_prefix_only_completes() -> None:
    c = _make(FakeTurns())
    holder: List[Any] = []
    seen: List[Tuple[str, int]] = []

    def look() -> None:
        time.sleep(0.3)
        seen.append((_input_window(holder[0]).content.buffer.text, len(c.lines())))

    def script(send: Callable[[str], None]) -> None:
        send("/e\r")
        look()  # /export in the input, nothing ran
        send("\x15/e" + DOWN + "\r")
        look()  # /exit chosen with Down: runs (the application exits)

    code, _ = _drive_app(c, script, holder)
    assert code == EXIT_OK
    assert seen[0] == ("/export", 0)


def test_e2e_history_walks_past_slash_commands() -> None:
    c = _make(FakeTurns())
    holder: List[Any] = []
    seen: List[str] = []

    def look() -> None:
        time.sleep(0.3)
        seen.append(_input_window(holder[0]).content.buffer.text)

    def script(send: Callable[[str], None]) -> None:
        send("first question\r")
        assert _until(lambda: not c.busy and len(c.lines()) >= 2)
        send("/help\r")
        assert _until(lambda: any("commands:" in t for t in _texts(c)))
        send("draft")
        send(UP)
        look()
        send(UP)
        look()
        send(DOWN)
        look()
        send(DOWN)
        look()
        send("\x15\x03")

    _drive_app(c, script, holder)
    assert seen == ["/help", "first question", "/help", "draft"]
