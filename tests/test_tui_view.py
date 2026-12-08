"""Tests for the pure chat view model ``ostack_agent.tui.view``.

Fake events only: no network, no process, no terminal. Every key, URL and
password below is a fake value that must never appear in a rendered line.
"""

import ast
import re
import time
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, List, Optional, Tuple

import pytest

from ostack_agent import agent_app, cli
from ostack_agent.agent import live_text, tools
from ostack_agent.agent.loop import (
    STOP_CANCELLED,
    STOP_DONE,
    STOP_ERROR,
    STOP_MAX_STEPS,
    STOP_TIMEOUT,
    ToolOutput,
    TurnResult,
)
from ostack_agent.agent.provider import Message, TextDelta, ToolCall, Usage
from ostack_agent.config import AgentConfig
from ostack_agent.tui import view
from ostack_agent.tui.view import (
    CMD_CLEAR,
    CMD_EMPTY,
    CMD_EXIT,
    CMD_EXPORT,
    CMD_HELP,
    CMD_MODEL,
    CMD_QUESTION,
    CMD_UNKNOWN,
    LIVE_REPLACED,
    MAX_TOOL_BODY_LINES,
    STYLE_ANSWER,
    STYLE_NOTE,
    STYLE_TOOL,
    STYLE_TOOL_BODY,
    STYLE_TOOL_DENIED,
    STYLE_TOOL_FAILED,
    STYLE_USER,
    TURN_CANCELLED,
    ChatView,
    Command,
    parse_command,
    status_line,
)
from tests.test_agent_app import Scripted
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"

FAKE_KEY = "sk-view-FAKEKEY-0123456789abcdef"  # noqa: S105  # fake
FAKE_URL = "https://llm.example.invalid/v1"
SECRETS = (FAKE_KEY, FAKE_URL)
LEAKS = (
    FAKE_KEY,
    FAKE_URL,
    "FAKEKEY",
    "llm.example.invalid",
    "hunter2",
    "MIIEfakeViewBody1",
    "fakeViewBody2",
    "\x1b",
    "\x9b",
    "\x07",
)


def _result(text: str = "", reason: str = STOP_DONE, error: Optional[str] = None) -> TurnResult:
    return TurnResult(
        messages=(), text=text, stop_reason=reason, steps=1, usage=Usage(), error=error
    )


def _texts(v: ChatView) -> List[str]:
    return [text for _, text in v.render()]


def _assert_clean(v: ChatView) -> None:
    for style, text in v.render():
        assert isinstance(style, str) and isinstance(text, str)
        for leak in LEAKS:
            assert leak not in text, (leak, text)
        assert "\n" not in text and "\r" not in text
        assert not re.search(r"[\x00-\x1f\x7f-\x9f  ]", text), repr(text)


def _expected_answer(raw: str) -> List[str]:
    scrub = agent_app._scrub
    printed = scrub(agent_app.answer_text(scrub(raw, SECRETS)), SECRETS)
    return printed.split("\n") if printed else []


def _call(call_id: str, argv: Any = ("info", "server")) -> ToolCall:
    return ToolCall(id=call_id, name="ostack", arguments={"argv": list(argv)})


# --------------------------------------------------------------------------
# construction and turns
# --------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["abc", [1], (b"x",), None, 5])
def test_secrets_must_be_a_sequence_of_strings(bad: Any) -> None:
    with pytest.raises(TypeError):
        ChatView(secrets=bad)


def test_default_secrets_and_empty_render() -> None:
    v = ChatView()
    assert v.render() == []
    assert not v.turn_active and v.tool_count == 0


def test_begin_turn_adds_one_user_line() -> None:
    v = ChatView(SECRETS)
    v.begin_turn(f"why\tdid  it\nfail? key {FAKE_KEY} password=hunter2")
    rendered = v.render()
    assert len(rendered) == 1
    style, text = rendered[0]
    assert style == STYLE_USER
    assert text == agent_app.display_line(
        f"why\tdid  it\nfail? key {FAKE_KEY} password=hunter2", secrets=SECRETS
    )
    assert v.turn_active
    _assert_clean(v)


def test_begin_turn_twice_is_a_static_error() -> None:
    v = ChatView()
    v.begin_turn("q")
    with pytest.raises(RuntimeError) as info:
        v.begin_turn("other question with password=hunter2")
    assert str(info.value) == view.TURN_ACTIVE


def test_begin_turn_needs_text() -> None:
    with pytest.raises(TypeError):
        ChatView().begin_turn(None)  # type: ignore[arg-type]


def test_end_turn_without_turn_and_bad_result() -> None:
    v = ChatView()
    with pytest.raises(RuntimeError):
        v.end_turn(_result())
    v.begin_turn("q")
    with pytest.raises(TypeError):
        v.end_turn("done")  # type: ignore[arg-type]


def test_events_outside_a_turn_are_ignored() -> None:
    v = ChatView()
    v.on_event(TextDelta("hello\n"))
    v.on_event(_call("c1"))
    assert v.render() == []
    v.begin_turn("q")
    v.end_turn(_result("x"))
    v.on_event(TextDelta("late\n"))
    assert "late" not in _texts(v)


# --------------------------------------------------------------------------
# text deltas
# --------------------------------------------------------------------------


def test_only_released_lines_are_shown_during_the_turn() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta("first line\nsecond"))
    assert _texts(v)[1:] == ["first line"]
    v.on_event(TextDelta(" part\nthird"))
    assert _texts(v)[1:] == ["first line", "second part"]
    v.end_turn(_result())
    assert _texts(v)[1:] == ["first line", "second part", "third"]
    assert all(style == STYLE_ANSWER for style, _ in v.render()[1:])


def test_usage_and_unknown_events_are_ignored() -> None:
    v = ChatView()
    v.begin_turn("q")
    for event in (Usage(1, 2), object(), "raw password=hunter2", None, 42):
        v.on_event(event)
    v.on_event(TextDelta(""))
    assert _texts(v) == ["q"]
    _assert_clean(v)


def test_answer_lines_match_line_based_chat_per_segment() -> None:
    raw1 = "\n\nIntro\twith tab\nKey follows: password=hunter2\n\n"
    raw2 = "Done.\r\nline two three\n"
    v = ChatView(SECRETS)
    v.begin_turn("q")
    for ch in raw1:
        v.on_event(TextDelta(ch))
    v.on_event(_call("c1"))
    for ch in raw2:
        v.on_event(TextDelta(ch))
    v.end_turn(_result(raw2))
    expected = (
        ["q"]
        + [line.replace("\t", view.TAB) for line in _expected_answer(raw1)]
        + [agent_app.tool_call_line(_call("c1"), SECRETS)]
        + _expected_answer(raw2)
    )
    assert _texts(v) == expected
    _assert_clean(v)


def test_tool_call_closes_the_segment_with_its_final_lines() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(TextDelta("partial line without break"))
    assert _texts(v) == ["q"]
    v.on_event(_call("c1"))
    assert _texts(v) == ["q", "partial line without break", agent_app.tool_call_line(_call("c1"))]


def test_diverged_segment_is_replaced_with_a_static_line(monkeypatch: pytest.MonkeyPatch) -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(TextDelta("alpha\n"))
    assert _texts(v) == ["q", "alpha"]
    real = live_text.redact_text

    def disagree(text: str) -> str:
        return real(text).replace("alpha", "ALPHA")

    monkeypatch.setattr(live_text, "redact_text", disagree)
    v.on_event(TextDelta("beta\n"))
    v.end_turn(_result("alpha\nbeta\n"))
    assert _texts(v) == ["q", "ALPHA", "beta", LIVE_REPLACED]
    assert v.render()[-1] == (STYLE_NOTE, LIVE_REPLACED)


def test_truncated_answer_gets_the_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_text, "MAX_LIVE_CHARS", 10)
    v = ChatView()
    v.begin_turn("q")
    v.on_event(TextDelta("abc\n"))
    v.on_event(TextDelta("0123456789\n"))
    v.end_turn(_result())
    assert _texts(v) == ["q", "abc", live_text.TRUNCATED_LINE]


def test_blank_answer_shows_nothing() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(TextDelta("\n  \n\t\n"))
    v.end_turn(_result())
    assert _texts(v) == ["q"]


# --------------------------------------------------------------------------
# tool blocks
# --------------------------------------------------------------------------


def test_tool_block_collapsed_by_default_then_expanded() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    call = _call("c1", ["info", "server", "web-1"])
    v.on_event(call)
    assert v.render()[-1] == (STYLE_TOOL, agent_app.tool_call_line(call, SECRETS))
    output = ToolOutput("c1", 0, "ID   Name\n1    web-1\n")
    v.on_event(output)
    # No clock: one compact line without a duration.
    compact = agent_app.tool_call_line(call, SECRETS) + "  exit 0, 2 lines"
    assert v.render()[1:] == [(STYLE_TOOL, compact)]
    assert v.toggle_tool(0) is True
    assert v.render()[1:] == [
        (STYLE_TOOL, compact),
        (STYLE_TOOL_BODY, "ID   Name"),
        (STYLE_TOOL_BODY, "1    web-1"),
    ]
    assert v.toggle_last_tool() is False
    assert len(v.render()) == 2


def test_tool_header_never_shows_raw_model_data() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(ToolCall(id="c1", name="evil\x1b]0;x\x07", arguments={"password": "hunter2"}))
    v.on_event(ToolCall(id="c2", name="ostack", arguments={"argv": "password=hunter2"}))
    assert _texts(v)[1:] == [agent_app.UNKNOWN_TOOL_LINE, "> ostack " + agent_app.INVALID_ARGUMENTS]
    _assert_clean(v)


def test_tool_output_attaches_by_id() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("a"))
    v.on_event(_call("b", ["detect"]))
    v.on_event(ToolOutput("b", 1, "bee\n"))
    v.on_event(ToolOutput("a", 0, "ay\n"))
    v.toggle_tool(0)
    v.toggle_tool(1)
    assert v.render()[1:] == [
        (STYLE_TOOL, "> ostack info server  exit 0, 1 lines"),
        (STYLE_TOOL_BODY, "ay"),
        (STYLE_TOOL_FAILED, "> ostack detect  exit 1, 1 lines"),
        (STYLE_TOOL_BODY, "bee"),
    ]


@pytest.mark.parametrize(
    "event",
    [
        ToolOutput("unknown-id", 0, "password=hunter2 raw output"),
        ToolOutput(None, 0, "hunter2"),  # type: ignore[arg-type]
        ToolOutput("c1", "0", "hunter2"),  # type: ignore[arg-type]
        ToolOutput("c1", True, "hunter2"),  # type: ignore[arg-type]
    ],
)
def test_unknown_or_malformed_tool_output_is_ignored(event: ToolOutput) -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("c1"))
    v.on_event(event)
    assert _texts(v) == ["q", "> ostack info server"]


def test_second_output_for_the_same_id_is_ignored() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("c1"))
    v.on_event(ToolOutput("c1", 0, "one\n"))
    v.on_event(ToolOutput("c1", 3, "two\n"))
    v.toggle_last_tool()
    assert _texts(v)[1:] == ["> ostack info server  exit 0, 1 lines", "one"]


def test_non_text_tool_output_has_an_empty_body() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("c1"))
    v.on_event(ToolOutput("c1", 0, b"bytes"))  # type: ignore[arg-type]
    v.toggle_last_tool()
    assert _texts(v)[1:] == ["> ostack info server  exit 0, 0 lines"]


def test_tool_body_is_redacted_cut_and_capped() -> None:
    long_line = "x" * (agent_app.MAX_LINE_CHARS + 50)
    lines = [f"line {i}" for i in range(MAX_TOOL_BODY_LINES + 7)]
    output = "\n".join(
        [
            f"password=hunter2 key={FAKE_KEY}",
            "\x1b[31mred\x1b[0m \x1b]0;title\x07after",
            "\ttabbed",
            long_line,
        ]
        + lines
    )
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(_call("c1"))
    v.on_event(ToolOutput("c1", 0, output))
    v.toggle_last_tool()
    body = [text for style, text in v.render() if style == STYLE_TOOL_BODY]
    assert len(body) == MAX_TOOL_BODY_LINES + 1
    assert body[-1] == "[11 more lines]"
    assert body[1] == "red after"
    assert body[2] == view.TAB + "tabbed"
    assert body[3] == "x" * agent_app.MAX_LINE_CHARS
    assert all(len(text) <= agent_app.MAX_LINE_CHARS for text in body)
    _assert_clean(v)


class FakeClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self, now: Any = 100.0) -> None:
        self.now = now

    def __call__(self) -> Any:
        if isinstance(self.now, BaseException):
            raise self.now
        return self.now


def test_compact_tool_line_with_duration() -> None:
    clock = FakeClock()
    v = ChatView(SECRETS, clock=clock)
    v.begin_turn("q")
    call = _call("c1", ["cp-health"])
    v.on_event(call)
    # Running: the header alone, no duration or status.
    assert v.render()[1:] == [(STYLE_TOOL, "> ostack cp-health")]
    clock.now = 102.15
    v.on_event(ToolOutput("c1", 0, "a\nb\n"))
    assert v.render()[1:] == [(STYLE_TOOL, "> ostack cp-health  2.1s  exit 0, 2 lines")]
    # The phase of item 2 is unchanged.
    assert v.phase == view.PHASE_THINKING


def test_compact_tool_line_claude_code() -> None:
    from ostack_agent.providers.claude_code import ToolResultView as TRV
    from ostack_agent.providers.claude_code import ToolUseView as TUV

    clock = FakeClock(5)
    v = ChatView(clock=clock)
    v.begin_turn("q")
    v.on_event(TUV("t1", "Bash", "ostack detect"))
    v.on_event(TUV("t2", "Bash", "ostack cp-health"))
    clock.now = 5.8
    v.on_event(TRV("t1", False, "rhosp\n"))
    clock.now = 75
    v.on_event(TRV("t2", True, "boom\n"))
    assert v.render()[1:] == [
        (STYLE_TOOL, "> ostack detect  0.8s  exit ok, 1 lines"),
        (STYLE_TOOL_FAILED, "> ostack cp-health  1m10s  exit error, 1 lines"),
    ]


@pytest.mark.parametrize(
    "seconds, shown",
    [
        (0, "0.0s"),
        (0.85, "0.8s"),
        (2.1, "2.1s"),
        (59.99, "59.9s"),
        (59.99999999, "59.9s"),
        (5.8 - 5, "0.8s"),
        (60, "1m00s"),
        (65.7, "1m05s"),
        (3723, "1h02m03s"),
        (-0.1, None),
        (float("nan"), None),
        (float("inf"), None),
        (10**400, None),
        (True, None),
        ("2", None),
        (None, None),
    ],
)
def test_format_duration(seconds: Any, shown: Optional[str]) -> None:
    assert view.format_duration(seconds) == shown


@pytest.mark.parametrize(
    "clock",
    [
        None,
        FakeClock(RuntimeError("broken clock")),
        FakeClock(float("nan")),
        FakeClock(float("inf")),
        FakeClock("100"),
        FakeClock(True),
        FakeClock(10**400),
    ],
)
def test_duration_left_out_without_a_usable_clock(clock: Any) -> None:
    v = ChatView(clock=clock)
    v.begin_turn("q")
    v.on_event(_call("c1", ["detect"]))
    v.on_event(ToolOutput("c1", 0, "x\n"))
    v.end_turn(_result())
    assert _texts(v)[1:] == ["> ostack detect  exit 0, 1 lines"]


def test_duration_left_out_when_negative_or_clock_fails_at_the_result() -> None:
    clock = FakeClock(100.0)
    v = ChatView(clock=clock)
    v.begin_turn("q")
    v.on_event(_call("c1", ["detect"]))
    v.on_event(_call("c2", ["cp-health"]))
    clock.now = 99.0  # the clock went backwards
    v.on_event(ToolOutput("c1", 0, ""))
    clock.now = ValueError("gone")
    v.on_event(ToolOutput("c2", 0, ""))
    assert _texts(v)[1:] == [
        "> ostack detect  exit 0, 0 lines",
        "> ostack cp-health  exit 0, 0 lines",
    ]


def test_clock_must_be_callable() -> None:
    with pytest.raises(TypeError):
        ChatView(clock=5)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ChatView((), (), 5)  # type: ignore[misc]  # keyword-only


@pytest.mark.parametrize(
    "code, output, style",
    [
        (0, "fine\n", STYLE_TOOL),
        # exit 0 is a success even when the text looks like a refusal
        (0, tools.REFUSED_METACHAR, STYLE_TOOL),
        (1, "ostack info: no such server\n", STYLE_TOOL_FAILED),
        (1, tools.INTERNAL_ERROR.format(name="KeyError"), STYLE_TOOL_FAILED),
        (2, "Usage: ostack [OPTIONS]\n", STYLE_TOOL_FAILED),
        (2, tools.REFUSED_METACHAR, STYLE_TOOL_DENIED),
        (2, tools.REFUSED_SUBCOMMAND, STYLE_TOOL_DENIED),
        (2, tools.REFUSED_AGENT, STYLE_TOOL_DENIED),
        (1, tools.GUARD_REFUSED + "\n", STYLE_TOOL_DENIED),
        # the refusal must come first
        (1, "partial\n" + tools.GUARD_REFUSED, STYLE_TOOL_FAILED),
        (1, b"bytes", STYLE_TOOL_FAILED),
    ],
)
def test_tool_states_have_their_own_style(code: int, output: Any, style: str) -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("c1", ["detect"]))
    v.on_event(ToolOutput("c1", code, output))
    v.end_turn(_result())
    (got_style, text) = v.render()[1]
    assert got_style == style
    assert text.startswith("> ostack detect  exit " + str(code) + ", ")


def test_real_refusal_from_run_ostack_is_denied() -> None:
    result = tools.run_ostack(["info", "a;b"])
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("c1", ["info", "a"]))
    v.on_event(ToolOutput("c1", result.exit_code, result.output))
    v.end_turn(_result())
    assert v.render()[1] == (STYLE_TOOL_DENIED, "> ostack info a  exit 2, 1 lines")


def test_compact_line_never_leaks_and_stays_in_width() -> None:
    clock = FakeClock(1.0)
    v = ChatView(SECRETS, clock=clock)
    v.begin_turn("q")
    long_arg = "x" * (agent_app.MAX_LINE_CHARS * 2)
    v.on_event(_call("c1", ["info", "server", FAKE_KEY, "password=hunter2", long_arg]))
    v.on_event(_call("c2", ["info", FAKE_URL, "password=hunter2"]))
    clock.now = 4.5
    output = f"{FAKE_KEY}\npassword=hunter2\n\x1b[2J{FAKE_URL}\n"
    v.on_event(ToolOutput("c1", 1, output))
    v.on_event(ToolOutput("c2", 0, output))
    v.end_turn(_result())
    v.toggle_tool(0)
    v.toggle_tool(1)
    _assert_clean(v)
    lines = v.render()
    for _, text in lines:
        assert len(text) <= agent_app.MAX_LINE_CHARS
    first = lines[1]
    assert first[0] == STYLE_TOOL_FAILED
    # The header is cut, the duration and status stay visible.
    assert first[1].endswith("x  3.5s  exit 1, 3 lines")
    assert len(first[1]) == agent_app.MAX_LINE_CHARS
    second = [t for s, t in lines if s == STYLE_TOOL]
    assert second and second[0].endswith("  3.5s  exit 0, 3 lines")


def test_line_mode_status_lines_unchanged() -> None:
    # The compact TUI line never changes the stderr lines of the line-based chat.
    from ostack_agent.providers.claude_code import ToolResultView as TRV

    assert agent_app.tool_output_line(ToolOutput("c1", 0, "a\nb\n")) == "  exit_code 0, 2 lines"
    assert agent_app.tool_result_line(TRV("t1", True, "a\n")) == "  exit error, 1 lines"


def test_empty_tool_output_has_no_body() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("c1"))
    v.on_event(ToolOutput("c1", 0, "\n \n"))
    v.toggle_last_tool()
    assert [s for s, _ in v.render()] == [STYLE_USER, STYLE_TOOL]


def test_toggle_tool_index_rules() -> None:
    v = ChatView()
    assert v.toggle_last_tool() is None
    with pytest.raises(IndexError):
        v.toggle_tool(0)
    v.begin_turn("q")
    v.on_event(_call("c1"))
    assert v.tool_count == 1
    with pytest.raises(IndexError):
        v.toggle_tool(1)
    with pytest.raises(IndexError):
        v.toggle_tool(-1)
    with pytest.raises(TypeError):
        v.toggle_tool(True)
    with pytest.raises(TypeError):
        v.toggle_tool("0")  # type: ignore[arg-type]
    # Expanding a block without output shows the header only.
    assert v.toggle_tool(0) is True
    assert _texts(v) == ["q", "> ostack info server"]


def test_clear_empties_the_view_but_not_during_a_turn() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(_call("c1"))
    with pytest.raises(RuntimeError):
        v.clear()
    v.end_turn(_result())
    v.clear()
    assert v.render() == [] and v.tool_count == 0
    v.begin_turn("again")
    assert _texts(v) == ["again"]


# --------------------------------------------------------------------------
# stop line
# --------------------------------------------------------------------------


class _Lines:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def __call__(self, text: str) -> None:
        self.lines.append(text)


@pytest.mark.parametrize(
    "reason, error",
    [
        (STOP_TIMEOUT, None),
        (STOP_MAX_STEPS, None),
        (STOP_ERROR, "provider error (URLError)"),
        (STOP_ERROR, f"provider error at {FAKE_URL} password=hunter2"),
    ],
)
def test_stop_line_matches_report_stop(reason: str, error: Optional[str]) -> None:
    err = _Lines()
    console = agent_app.Console(_Lines(), err, SECRETS)
    result = _result("partial", reason, error)
    agent_app._report_stop(console, result)
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.end_turn(result)
    assert v.render()[-1] == (STYLE_NOTE, err.lines[0])
    _assert_clean(v)


@pytest.mark.parametrize(
    "error", [None, "claude-code: cancelled", f"cancelled at {FAKE_URL} password=hunter2"]
)
def test_cancelled_turn_adds_one_fixed_note(error: Optional[str]) -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta("partial line\n"))
    v.end_turn(_result("partial", STOP_CANCELLED, error))
    notes = [text for style, text in v.render() if style == STYLE_NOTE]
    assert notes == [TURN_CANCELLED]
    assert TURN_CANCELLED == "cancelled - back to the input"
    assert TURN_CANCELLED.isascii()
    assert not any("turn stopped" in text for _, text in v.render())
    _assert_clean(v)
    # The view accepts the next turn.
    v.begin_turn("q2")
    assert v.turn_active


def test_line_mode_cancel_line_is_unchanged() -> None:
    err = _Lines()
    console = agent_app.Console(_Lines(), err, SECRETS)
    agent_app._report_stop(console, _result("", STOP_CANCELLED))
    assert err.lines == ["ostack-agent: turn stopped (cancelled)"]
    assert agent_app.TURN_STOPPED == "ostack-agent: turn stopped ({reason})"


def test_done_adds_no_stop_line() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.end_turn(_result("", STOP_DONE, "ignored"))
    assert _texts(v) == ["q"]


# --------------------------------------------------------------------------
# security
# --------------------------------------------------------------------------

PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEfakeViewBody1\nfakeViewBody2\n"
    "-----END RSA PRIVATE KEY-----\n"
)
ANSWER = (
    "Checking. password=hunter2 here\n"
    f"key {FAKE_KEY} via {FAKE_URL}/chat\n"
    "\x1b[31mred\x1b[0m and \x1b]8;;http://x\x07link\x1b]8;;\x07\n"
    "Key:\n" + PEM + "after the key\n"
)


@pytest.mark.parametrize("size", [1, 2, 3, 5, 7, 13, 64])
def test_no_secret_in_render_after_any_event(size: int) -> None:
    v = ChatView(SECRETS)
    v.begin_turn(f"q {FAKE_KEY} password=hunter2")
    _assert_clean(v)
    chunks = [ANSWER[i : i + size] for i in range(0, len(ANSWER), size)]
    for chunk in chunks[: len(chunks) // 2]:
        v.on_event(TextDelta(chunk))
        _assert_clean(v)
    v.on_event(_call("c1", ["logs", "nova-api", f"--x={FAKE_KEY}"]))
    _assert_clean(v)
    v.on_event(ToolOutput("c1", 0, "transport_url=rabbit://u:hunter2@h/\n" + PEM + FAKE_URL))
    v.toggle_last_tool()
    _assert_clean(v)
    for chunk in chunks[len(chunks) // 2 :]:
        v.on_event(TextDelta(chunk))
        _assert_clean(v)
    v.end_turn(_result(ANSWER, STOP_ERROR, f"boom {FAKE_KEY} password=hunter2"))
    _assert_clean(v)
    assert "after the key" in _texts(v)


def test_secret_split_across_deltas_never_shown() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    half = len(FAKE_KEY) // 2
    for chunk in ("start\nk=" + FAKE_KEY[:half], FAKE_KEY[half:] + "\nend\n"):
        v.on_event(TextDelta(chunk))
        _assert_clean(v)
    v.end_turn(_result())
    assert _texts(v) == ["q", "start", "k=***", "end"]


# --------------------------------------------------------------------------
# status line and commands
# --------------------------------------------------------------------------


def test_status_line_format() -> None:
    assert status_line("rhosp", "overcloud", "openai-compat", "example-model") == (
        "platform: rhosp | cloud: overcloud | provider: openai-compat | model: example-model"
    )
    assert status_line(None, "", "  ", None) == ("platform: - | cloud: - | provider: - | model: -")


def test_status_line_is_one_clean_bounded_line() -> None:
    line = status_line("rh\nosp\x1b[31m", "c" * 500, FAKE_URL, f"m {FAKE_KEY}", secrets=SECRETS)
    assert "\n" not in line and "\x1b" not in line
    assert FAKE_KEY not in line and FAKE_URL not in line
    assert len(line) <= agent_app.MAX_LINE_CHARS
    assert line.startswith("platform: rh osp | cloud: ccc")
    with pytest.raises(TypeError):
        status_line("a", "b", "c", "d", secrets="abc")


def test_status_line_scrubs_before_the_cut() -> None:
    # A secret spanning a value boundary, with the length cut inside it.
    spanning = "pp | cloud: cc"
    line = status_line("x" * 180 + "pp", "cc" + "y" * 50, "p", "m", secrets=(spanning,))
    assert len(line) <= agent_app.MAX_LINE_CHARS
    assert "pp | cloud" not in line
    assert "x" * 180 + "***" in line


@pytest.mark.parametrize(
    "line, expected",
    [
        ("", Command(CMD_EMPTY)),
        ("   \t ", Command(CMD_EMPTY)),
        ("/exit", Command(CMD_EXIT)),
        ("  /quit  ", Command(CMD_EXIT)),
        ("/help", Command(CMD_HELP)),
        ("/clear", Command(CMD_CLEAR)),
        ("/export", Command(CMD_EXPORT, "")),
        ("/export   notes.md  ", Command(CMD_EXPORT, "notes.md")),
        ("/export ./a b.md", Command(CMD_EXPORT, "./a b.md")),
        ("/HELP", Command(CMD_UNKNOWN)),
        ("/exit now", Command(CMD_UNKNOWN)),
        ("/export\tx.md", Command(CMD_UNKNOWN)),
        ("/exports", Command(CMD_UNKNOWN)),
        ("/", Command(CMD_UNKNOWN)),
        ("/model", Command(CMD_MODEL, "")),
        ("  /model  ", Command(CMD_MODEL, "")),
        ("/model x", Command(CMD_MODEL, "x")),
        ("/model   big-model  ", Command(CMD_MODEL, "big-model")),
        ("/model a b", Command(CMD_MODEL, "a b")),
        ("/modelx", Command(CMD_UNKNOWN)),
        ("/MODEL", Command(CMD_UNKNOWN)),
        ("/Model x", Command(CMD_UNKNOWN)),
        ("/model\tx", Command(CMD_UNKNOWN)),
        ("what is /help?", Command(CMD_QUESTION, "what is /help?")),
        ("  show servers  ", Command(CMD_QUESTION, "show servers")),
    ],
)
def test_parse_command(line: str, expected: Command) -> None:
    assert parse_command(line) == expected


def test_parse_command_needs_text() -> None:
    with pytest.raises(TypeError):
        parse_command(None)  # type: ignore[arg-type]


class _Exporter:
    def __init__(self) -> None:
        self.calls: List[Tuple[Any, str]] = []

    def export(self, history: Any, path: str) -> None:
        self.calls.append((history, path))


def _chat_loop_outcome(line: str) -> Command:
    """What the line-based ``_chat_loop`` does with one input line."""
    out, err = _Lines(), _Lines()
    console = agent_app.Console(out, err, ())
    provider = Scripted([[TextDelta("ok")]])
    exporter = _Exporter()
    reads: List[str] = []

    def read_line(prompt: str) -> str:
        reads.append(prompt)
        if len(reads) > 1:
            raise EOFError
        return line

    cfg = AgentConfig(
        provider="openai-compat",
        model="model-a",
        models=("model-b",),
        max_steps=2,
        timeout_s=30.0,
    )
    code = agent_app._chat_loop(
        console,
        provider,
        None,
        cfg,
        read_line,
        time.monotonic,
        exporter,  # type: ignore[arg-type]
        lambda name: provider,
    )
    assert code == agent_app.OK_EXIT
    if len(reads) == 1:
        return Command(CMD_EXIT)
    if exporter.calls:
        return Command(CMD_EXPORT, exporter.calls[0][1])
    if agent_app.MODEL_LINE.format(model="model-a") in err.lines:
        return Command(CMD_MODEL, "")
    if agent_app.MODEL_SET.format(model="model-b") in err.lines:
        return Command(CMD_MODEL, "model-b")
    if agent_app.UNKNOWN_MODEL in err.lines:
        # The refused argument is never echoed: not "model-b" and not empty.
        return Command(CMD_MODEL, "<refused>")
    if agent_app.UNKNOWN_COMMAND in err.lines:
        return Command(CMD_UNKNOWN)
    if agent_app.CONVERSATION_CLEARED in err.lines:
        return Command(CMD_CLEAR)
    if agent_app.CHAT_HELP[0] in err.lines:
        return Command(CMD_HELP)
    if provider.calls:
        asked = provider.calls[0][-1]
        assert isinstance(asked, Message)
        return Command(CMD_QUESTION, asked.content)
    if any(text.startswith(f"{agent_app.PROG} chat: ") for text in err.lines):
        return Command(CMD_QUESTION, line.strip())  # refused by question_problem
    assert err.lines == [] and out.lines == []
    return Command(CMD_EMPTY)


EQUIVALENCE_INPUTS = (
    "",
    "  ",
    "\t",
    "/exit",
    " /quit ",
    "/exit now",
    "/EXIT",
    "/help",
    "/HELP",
    "/help me",
    "/clear",
    "/clear\t",
    "/export",
    "/export out.md",
    "/export   spaced name.md   ",
    "/export\tout.md",
    "/exporter",
    "/",
    "//",
    "/model",
    " /model ",
    "/model model-b",
    "/model   model-b  ",
    "/modelx",
    "/MODEL",
    "/model\tmodel-b",
    "is web-1 up?",
    "  why did req-1 fail?  ",
    "x" * (cli.MAX_QUESTION_LEN + 1),
)


@pytest.mark.parametrize("line", EQUIVALENCE_INPUTS)
def test_parse_command_matches_line_based_chat(line: str) -> None:
    assert parse_command(line) == _chat_loop_outcome(line)


@pytest.mark.parametrize("line", ["/model nope", "/model model-b x", "/model model-a\x01"])
def test_parse_command_model_refused_names_match_line_based_chat(line: str) -> None:
    assert parse_command(line).kind == CMD_MODEL
    assert _chat_loop_outcome(line) == Command(CMD_MODEL, "<refused>")


# --------------------------------------------------------------------------
# isolation
# --------------------------------------------------------------------------

_ALLOWED_STDLIB = {"dataclasses", "math", "re", "typing"}
_ALLOWED_PACKAGE = (
    "ostack_agent.agent",
    "ostack_agent.agent_app",
    "ostack_agent.redact",
    # Pure progress-line helpers (format_elapsed), standard library only.
    "ostack_agent.tui.progress",
    # Pure markdown block styling of answers, standard library only.
    "ostack_agent.tui.markdown",
)


def _allowed(name: str) -> bool:
    if name.split(".")[0] in _ALLOWED_STDLIB:
        return True
    return any(name == prefix or name.startswith(prefix + ".") for prefix in _ALLOWED_PACKAGE)


def test_view_imports_only_pure_modules() -> None:
    path = PKG / "tui" / "view.py"
    names = _imported_modules(path)
    assert names, "no imports found"
    for name in names:
        assert _allowed(name), name
    text = path.read_text(encoding="utf-8")
    for word in ("prompt_toolkit", "subprocess", "socket", "threading", "open("):
        assert word not in text, word
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert called not in ("open", "exec", "eval", "system", "Popen", "run"), called


def test_tui_package_init_imports_nothing() -> None:
    assert _imported_modules(PKG / "tui" / "__init__.py") == set()


def _imports_tui(name: str) -> bool:
    if name.startswith("."):
        bare = name.lstrip(".")
        return bare == "tui" or bare.startswith("tui.")
    return name == "ostack_agent.tui" or name.startswith("ostack_agent.tui.")


def test_tui_import_matcher() -> None:
    assert _imports_tui("ostack_agent.tui")
    assert _imports_tui("ostack_agent.tui.view")
    assert _imports_tui(".tui")
    assert _imports_tui("..tui.view")
    assert not _imports_tui("ostack_agent.tuis")
    assert not _imports_tui(".tuix")


def test_no_other_module_imports_tui() -> None:
    offenders = []
    checked = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if rel.startswith("tui/"):
            continue
        checked.add(rel)
        if rel == "agent_cli.py":
            # The one lazy import of the entry point (tests/test_agent_cli.py
            # proves it is inside _chat_openai_compat only).
            continue
        if rel == "agent_app.py":
            # The line-based chat banner: two lazy imports inside chat_banner
            # only, and the line-mode spinner inside default_line_spinner only
            # (tests/test_agent_app.py proves it).
            names = {n for n in _imported_modules(path) if _imports_tui(n)}
            assert names == {
                "ostack_agent.tui.banner",
                "ostack_agent.tui.banner.banner_lines",
                "ostack_agent.tui.view",
                "ostack_agent.tui.view.status_line",
                "ostack_agent.tui.line_spinner",
                "ostack_agent.tui.line_spinner.make_line_spinner",
            }, names
            continue
        for name in _imported_modules(path):
            if _imports_tui(name):
                offenders.append((rel, name))
        if re.search(r"ostack_agent\.tui\b", path.read_text(encoding="utf-8")):
            offenders.append((rel, "string reference"))
    assert offenders == []
    for required in (
        "cli.py",
        "normalize.py",
        "cphealth.py",
        "readonly.py",
        "redact.py",
        "config.py",
        "detect.py",
        "launcher.py",
        "api/client.py",
        "platform/base.py",
        "agent/loop.py",
        "providers/openai_compat.py",
        "agent_app.py",
        "claude_runner.py",
        "export.py",
    ):
        assert required in checked


def test_pyproject_prompt_toolkit_only_in_tui_extra() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "prompt-toolkit" not in text
    assert text.count("prompt_toolkit") == 1
    assert 'tui = [\n    "prompt_toolkit>=3.0,<4",\n]' in text
    core = text[text.index("dependencies = [") :]
    core = core[: core.index("]")]
    assert "prompt_toolkit" not in core


# --------------------------------------------------------------------------
# add_note and the 4b-1 follow-ups
# --------------------------------------------------------------------------


def test_add_note_between_and_during_turns() -> None:
    v = ChatView(SECRETS)
    v.add_note(f"note {FAKE_KEY} password=hunter2\x1b[31m\nsecond\tline")
    v.begin_turn("q")
    v.on_event(TextDelta("live\n"))
    v.add_note("during the turn")
    v.end_turn(_result("live\n"))
    texts = _texts(v)
    assert texts[0].startswith("note ")
    assert texts[0] == agent_app.display_line(texts[0])
    assert texts[1:] == ["q", "live", "during the turn"]
    assert all(style == STYLE_NOTE for style, text in v.render() if text.startswith("note"))
    _assert_clean(v)


def test_add_note_is_one_bounded_line() -> None:
    v = ChatView()
    v.add_note("x" * 1000 + "\n" + "y" * 10)
    assert len(v.render()) == 1
    assert len(_texts(v)[0]) == agent_app.MAX_LINE_CHARS


def test_add_note_needs_text() -> None:
    with pytest.raises(TypeError):
        ChatView().add_note(None)  # type: ignore[arg-type]


def test_tool_output_only_matches_current_turn() -> None:
    v = ChatView()
    v.begin_turn("q1")
    v.on_event(_call("reused"))  # no output: the turn was stopped
    v.end_turn(_result("", STOP_CANCELLED))
    v.begin_turn("q2")
    v.on_event(ToolOutput("reused", 0, "must not attach\n"))
    v.end_turn(_result())
    assert _texts(v)[:2] == ["q1", "> ostack info server"]  # still running
    v.begin_turn("q3")
    v.on_event(_call("reused", ["detect"]))
    v.on_event(ToolOutput("reused", 0, "mine\n"))
    v.end_turn(_result())
    v.toggle_tool(0)
    v.toggle_tool(1)
    texts = _texts(v)
    assert sum("exit 0" in text for text in texts) == 1
    assert texts[texts.index("> ostack detect  exit 0, 1 lines") + 1] == "mine"
    assert "must not attach" not in texts


def test_end_turn_keeps_lines_built_by_close_segment() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta("before the tool\n"))
    v.on_event(_call("c1"))
    closed = v._blocks[1]  # noqa: SLF001 - the first answer segment
    lines = closed.lines
    assert lines == ["before the tool"]
    v.on_event(TextDelta("after"))
    v.end_turn(_result("after"))
    assert closed.lines is lines
    assert _texts(v) == ["q", "before the tool", "> ostack info server", "after"]


# --------------------------------------------------------------------------
# claude-code stream items (4c-1)
# --------------------------------------------------------------------------

DEPLOY_ROOT = "/srv/fake-deploy/ostack-agent"
ALIASES = agent_app.path_aliases(DEPLOY_ROOT, "/home/fake-operator")


def test_claude_tool_use_and_result_blocks() -> None:
    from ostack_agent.providers.claude_code import ResultInfo, SessionInfo
    from ostack_agent.providers.claude_code import ToolResultView as TRV
    from ostack_agent.providers.claude_code import ToolUseView as TUV

    v = ChatView(SECRETS, ALIASES)
    v.begin_turn("q")
    v.on_event(SessionInfo("0b1c2d3e-4f50-4617-8899-aabbccddeeff", "fake-model"))
    use = TUV("t1", "Read", f'{{"file_path":"{DEPLOY_ROOT}/a {FAKE_KEY}"}}')
    v.on_event(use)
    v.on_event(TUV("t2", "Bash", "ostack detect password=hunter2"))
    result = TRV("t1", True, f"{DEPLOY_ROOT}/a\npassword=hunter2\n\x1b[2J{FAKE_URL}")
    v.on_event(result)
    v.on_event(TRV("unknown", False, "x"))
    v.on_event(Usage(1, 2))
    v.on_event(ResultInfo(False, "success", 1))
    v.end_turn(_result())
    assert v.tool_count == 2
    v.toggle_tool(0)
    assert v.render() == [
        (STYLE_USER, "q"),
        (
            STYLE_TOOL_FAILED,
            agent_app.tool_use_line(use, SECRETS, ALIASES) + "  exit error, 3 lines",
        ),
        (STYLE_TOOL_BODY, "./a"),
        (STYLE_TOOL_BODY, "password=***"),
        (STYLE_TOOL_BODY, "***"),
        (STYLE_TOOL, "> ostack detect password=***"),
    ]
    assert "./a" in _texts(v)[1]
    _assert_clean(v)


def test_claude_tool_result_malformed_ignored() -> None:
    from ostack_agent.providers.claude_code import ToolResultView as TRV
    from ostack_agent.providers.claude_code import ToolUseView as TUV

    v = ChatView()
    v.begin_turn("q")
    v.on_event(TUV("t1", "Bash", "ostack detect"))
    v.on_event(TUV(None, "Bash", "ostack x"))  # type: ignore[arg-type]
    v.on_event(TUV("t3", 5, "ostack x"))  # type: ignore[arg-type]
    v.on_event(TRV(5, False, "x"))  # type: ignore[arg-type]
    v.on_event(TRV("t1", 1, "x"))  # type: ignore[arg-type]
    v.on_event(TRV("t1", False, 7))  # type: ignore[arg-type]
    v.end_turn(_result())
    assert v.tool_count == 2
    v.toggle_tool(0)
    assert _texts(v) == ["q", "> ostack detect  exit ok, 0 lines", "> ostack x"]


@pytest.mark.parametrize(
    "texts",
    [
        ["one", "two\n\nthree"],
        ["a\n", "b"],
        ["\n\n  \n"],
        [
            f"key {FAKE_KEY}\n-----BEGIN RSA PRIVATE KEY-----",
            "MIIEfakeViewBody1\n-----END RSA PRIVATE KEY-----",
        ],
    ],
)
def test_end_turn_with_answer_replaces_segments(texts: List[str]) -> None:
    from ostack_agent.providers.claude_code import ToolUseView as TUV

    raw = "\n\n".join(texts)
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TextDelta(texts[0]))
    v.on_event(TUV("t1", "Bash", "ostack detect"))
    for text in texts[1:]:
        v.on_event(TextDelta("\n\n" + text))
    v.end_turn(_result(reason=STOP_ERROR, error="claude-code: timed out"), answer=raw)
    expected = _expected_answer(raw)
    assert _texts(v) == [
        "q",
        "> ostack detect",
        *expected,
        "ostack-agent: turn stopped (error): claude-code: timed out",
    ]
    assert LIVE_REPLACED not in _texts(v)
    _assert_clean(v)


def test_end_turn_answer_must_be_text() -> None:
    v = ChatView()
    v.begin_turn("q")
    with pytest.raises(TypeError):
        v.end_turn(_result(), answer=5)  # type: ignore[arg-type]


@pytest.mark.parametrize("aliases", ["/a", [("/a",)], [("/a", 1)], [5], 7])
def test_aliases_checked(aliases: Any) -> None:
    with pytest.raises(TypeError):
        ChatView((), aliases)


# --------------------------------------------------------------------------
# M5.2 item 11: resource status of `ostack os ... show` in the tool line
# --------------------------------------------------------------------------

OS_SHOW_ID = "00000000-0000-0000-0000-000000000001"
OS_SHOW_OUTPUT = f"id: {OS_SHOW_ID}\nstatus: ACTIVE\nlocked: false\nname: web-01\n"


def _os_line(argv: Any, code: int, output: Any, clock: Any = None) -> Tuple[str, str]:
    v = ChatView(SECRETS, clock=clock)
    v.begin_turn("q")
    v.on_event(_call("c1", argv))
    if clock is not None:
        clock.now = 100.8
    v.on_event(ToolOutput("c1", code, output))
    v.end_turn(_result())
    return v.render()[1]


def _claude_line(command: str, is_error: bool, output: Any) -> Tuple[str, str]:
    from ostack_agent.providers.claude_code import ToolResultView as TRV
    from ostack_agent.providers.claude_code import ToolUseView as TUV

    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(TUV("t1", "Bash", command))
    v.on_event(TRV("t1", is_error, output))
    v.end_turn(_result())
    return v.render()[1]


def test_os_show_status_with_duration_openai_compat() -> None:
    line = _os_line(["os", "server", "show", "web-01"], 0, OS_SHOW_OUTPUT, FakeClock())
    assert line == (STYLE_TOOL, "> ostack os server show web-01  ACTIVE  0.8s  exit 0, 4 lines")


def test_os_show_status_without_clock() -> None:
    line = _os_line(["os", "server", "show", "web-01"], 0, OS_SHOW_OUTPUT)
    assert line == (STYLE_TOOL, "> ostack os server show web-01  ACTIVE  exit 0, 4 lines")


def test_os_show_status_claude_code() -> None:
    line = _claude_line("ostack os volume show vol-01", False, "Status: in-use\nsize: 1\n")
    assert line == (STYLE_TOOL, "> ostack os volume show vol-01  in-use  exit ok, 2 lines")


@pytest.mark.parametrize(
    "argv, output, status",
    [
        (["os", "network", "agent", "show", "a1"], "id: a1\nstatus: UP\nalive: true\n", "UP"),
        (["os", "server", "show", "--long", "s1"], "status: SHUTOFF\n", "SHUTOFF"),
        (["os", "server", "show", "s1"], "id: x\nSTATUS: error_state\n", "error_state"),
        (["os", "server", "show", "s1"], "status:   ACTIVE  \r\n", "ACTIVE"),
        (["os", "server", "show", "s1"], "status: " + "A" * 32 + "\n", "A" * 32),
        # only the first status line counts
        (["os", "server", "show", "s1"], "status: BUILD\nstatus: ACTIVE\n", "BUILD"),
    ],
)
def test_os_show_status_values(argv: Any, output: str, status: str) -> None:
    assert view.os_show_status(" ".join(["ostack"] + argv), output) == status
    (_, text) = _os_line(argv, 0, output)
    assert f"  {status}  exit 0, " in text


@pytest.mark.parametrize(
    "output",
    [
        "status: \n",
        "status: -\n",
        "status: --\n",
        "status: ACTIVE NOW\n",
        "status: " + "A" * 33 + "\n",
        "status: ACT\x1bIVE\n",
        "status: ACT\x07\n",
        "status: AKTÍF\n",
        "status: ＡＣＴＩＶＥ\n",
        "status: ACTIVE;rm\n",
        "status: ACTIVE\x85\n",
        # first status line is bad: no later fallback
        "status: -\nstatus: ACTIVE\n",
        # not a status key
        "  status: ACTIVE\n",
        "vm_status: ACTIVE\n",
        "ſtatus: ACTIVE\n",
        "status ACTIVE\n",
        '{\n  "status": "ACTIVE"\n}\n',
        "",
        b"status: ACTIVE\n",
        None,
        123,
    ],
)
def test_os_show_status_bad_values_are_left_out(output: Any) -> None:
    assert view.os_show_status("ostack os server show s1", output) is None
    (_, text) = _os_line(["os", "server", "show", "s1"], 0, output)
    assert text.startswith("> ostack os server show s1  exit 0, ")


@pytest.mark.parametrize(
    "argv",
    [
        ["os", "server", "list"],
        ["os", "server", "list", "--long"],
        ["os", "server", "show", "s1", "--json"],
        ["os", "--json", "server", "show", "s1"],
        ["os", "show", "s1"],
        ["os", "server", "list", "show"],
        ["info", "server", "s1"],
        ["info", "server", "show"],
        ["detect"],
        ["os", "server", "show", "a;b"],
        ["os", "server", "show", "a|b"],
    ],
)
def test_other_commands_are_unchanged(argv: Any) -> None:
    line = _os_line(argv, 0, OS_SHOW_OUTPUT)
    assert line == (STYLE_TOOL, agent_app.tool_call_line(_call("c1", argv)) + "  exit 0, 4 lines")


def test_other_tools_and_invalid_arguments_are_unchanged() -> None:
    for call in (
        ToolCall(id="c1", name="load_skill", arguments={"name": "openstack-info"}),
        ToolCall(id="c1", name="ostack", arguments={"argv": "os server show s1"}),
    ):
        v = ChatView()
        v.begin_turn("q")
        v.on_event(call)
        v.on_event(ToolOutput("c1", 0, OS_SHOW_OUTPUT))
        v.end_turn(_result())
        assert v.render()[1] == (STYLE_TOOL, agent_app.tool_call_line(call) + "  exit 0, 4 lines")


@pytest.mark.parametrize(
    "command",
    [
        "ostack os server show s1 | grep status",
        "ostack os server show s1; echo status: X",
        "ostack os server list",
        "ostack info server s1",
        "echo ostack os server show s1",
    ],
)
def test_claude_code_other_commands_are_unchanged(command: str) -> None:
    line = _claude_line(command, False, OS_SHOW_OUTPUT)
    assert line == (STYLE_TOOL, "> " + command + "  exit ok, 4 lines")


@pytest.mark.parametrize("code", [1, 2])
def test_failed_or_refused_os_show_has_no_status(code: int) -> None:
    (_, text) = _os_line(["os", "server", "show", "s1"], code, OS_SHOW_OUTPUT)
    assert text == f"> ostack os server show s1  exit {code}, 4 lines"
    (_, text) = _os_line(["os", "server", "show", "s1"], code, tools.GUARD_REFUSED + "\nstatus: X")
    assert "  X  " not in text


def test_claude_code_error_has_no_status() -> None:
    line = _claude_line("ostack os server show s1", True, OS_SHOW_OUTPUT)
    assert line == (STYLE_TOOL_FAILED, "> ostack os server show s1  exit error, 4 lines")


def test_status_holding_a_secret_is_never_shown() -> None:
    assert len(FAKE_KEY) <= 32
    output = f"status: {FAKE_KEY}\n"
    assert view.os_show_status("ostack os server show s1", output, SECRETS) is None
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(_call("c1", ["os", "server", "show", "s1"]))
    v.on_event(ToolOutput("c1", 0, output))
    v.end_turn(_result())
    v.toggle_tool(0)
    _assert_clean(v)
    assert _texts(v)[1] == "> ostack os server show s1  exit 0, 1 lines"


def test_status_secret_scrubbed_even_without_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    # Defense in depth: the whole line is scrubbed again after the status is added.
    monkeypatch.setattr(view, "os_show_status", lambda rest, output, secrets=(): FAKE_KEY)
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(_call("c1", ["os", "server", "show", "s1"]))
    v.on_event(ToolOutput("c1", 0, "x\n"))
    v.end_turn(_result())
    _assert_clean(v)


def test_long_os_show_header_is_cut_first() -> None:
    clock = FakeClock()
    long_name = "n" * (agent_app.MAX_LINE_CHARS * 2)
    (style, text) = _os_line(["os", "server", "show", long_name], 0, OS_SHOW_OUTPUT, clock)
    assert style == STYLE_TOOL
    assert len(text) == agent_app.MAX_LINE_CHARS
    assert text.endswith("n  ACTIVE  0.8s  exit 0, 4 lines")
    assert text.startswith("> ostack os server show n")


def test_os_show_body_and_toggle_unchanged() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    v.on_event(_call("c1", ["os", "server", "show", "s1"]))
    v.on_event(ToolOutput("c1", 0, OS_SHOW_OUTPUT))
    v.end_turn(_result())
    collapsed = _texts(v)
    assert v.toggle_last_tool() is True
    assert _texts(v) == collapsed + OS_SHOW_OUTPUT.rstrip("\n").split("\n")
    assert v.toggle_last_tool() is False
    assert _texts(v) == collapsed


# --------------------------------------------------------------------------
# turn_stats (status bar statistics of the last turn)
# --------------------------------------------------------------------------


class _IntWithText(int):
    def __str__(self) -> str:
        return "password=hunter2"

    __repr__ = __str__


class _NotUsage:
    input_tokens = 5
    output_tokens = 6


def test_turn_stats_full() -> None:
    stats = view.turn_stats(12.34, Usage(input_tokens=1234, output_tokens=567))
    assert stats == "last: 12.3s | tokens: 1234 in / 567 out"


@pytest.mark.parametrize(
    "seconds, expected",
    [
        (0, "last: 0.0s"),
        (0.8, "last: 0.8s"),
        (59.99, "last: 59.9s"),
        (60, "last: 1m00s"),
        (125.7, "last: 2m05s"),
        (3723, "last: 1h02m03s"),
    ],
)
def test_turn_stats_duration_uses_format_duration(seconds: Any, expected: str) -> None:
    assert view.turn_stats(seconds, Usage()) == expected
    assert expected == f"last: {view.format_duration(seconds)}"


@pytest.mark.parametrize(
    "usage, expected",
    [
        (Usage(1, 0), "tokens: 1 in / 0 out"),
        (Usage(0, 2), "tokens: 0 in / 2 out"),
        (Usage(_IntWithText(3), 4), "tokens: 3 in / 4 out"),
    ],
)
def test_turn_stats_tokens_only(usage: Usage, expected: str) -> None:
    assert view.turn_stats(None, usage) == expected


@pytest.mark.parametrize(
    "seconds",
    [None, -0.1, float("nan"), float("inf"), float("-inf"), "12", True, False, [1], 10**400],
)
def test_turn_stats_invalid_duration_is_left_out(seconds: Any) -> None:
    assert view.turn_stats(seconds, Usage(1, 2)) == "tokens: 1 in / 2 out"
    assert view.turn_stats(seconds, Usage()) is None


@pytest.mark.parametrize(
    "usage",
    [
        None,
        Usage(),
        Usage(0, 0),
        _NotUsage(),
        (1, 2),
        {"input_tokens": 1, "output_tokens": 2},
        Usage(-1, 2),
        Usage(1, -2),
        Usage(True, 2),
        Usage(1, False),
        Usage(1.5, 2),  # type: ignore[arg-type]
        Usage("1", 2),  # type: ignore[arg-type]
        Usage(None, 2),  # type: ignore[arg-type]
    ],
)
def test_turn_stats_invalid_or_empty_usage_is_left_out(usage: Any) -> None:
    assert view.turn_stats(1.0, usage) == "last: 1.0s"
    assert view.turn_stats(None, usage) is None


def test_turn_stats_huge_counts_never_raise_and_are_capped() -> None:
    # Beyond the int -> str digit limit of newer Pythons: no exception.
    huge = view.turn_stats(None, Usage(10**5000, 1))
    assert huge is None or len(huge) <= agent_app.MAX_LINE_CHARS
    stats = view.turn_stats(1.0, Usage(10**150, 10**150))
    assert stats is not None and len(stats) <= agent_app.MAX_LINE_CHARS
    assert stats.startswith("last: 1.0s | tokens: 1")


@pytest.mark.parametrize(
    "seconds, usage",
    [
        (1.0, Usage(1, 2)),
        (None, Usage(10**30, 10**30)),
        (99999999.0, Usage(5, 0)),
        (float("nan"), _NotUsage()),
    ],
)
def test_turn_stats_is_one_ascii_line(seconds: Any, usage: Any) -> None:
    stats = view.turn_stats(seconds, usage)
    if stats is not None:
        assert stats.isascii() and stats.isprintable()
        assert "\n" not in stats and len(stats) <= agent_app.MAX_LINE_CHARS
        assert re.fullmatch(r"[a-z0-9:. |/hms]+", stats), stats


def test_last_turn_is_frozen() -> None:
    last = view.LastTurn(seconds=1.0, usage=Usage(1, 2))
    with pytest.raises(FrozenInstanceError):
        last.seconds = 2.0  # type: ignore[misc]
