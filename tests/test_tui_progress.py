"""Tests for the TUI progress indicator (M5.2 item 2).

The pure progress line ``ostack_agent.tui.progress``, ``ChatView.phase``,
``progress()`` of both chat controllers (fake clocks), the progress line of
the full-screen application, and negative tests proving that the
line-based chat, ``ask``, ``/export`` and the transcript never show a phase
or a spinner. Fake events, fake sessions and fake ``run_turn`` functions
only: no network, no process, no real terminal. Every secret is fake.
"""

import ast
import re
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List

import pytest

from ostack_agent import agent_app
from ostack_agent.agent.loop import STOP_CANCELLED, STOP_DONE, ToolOutput, TurnResult
from ostack_agent.agent.provider import ROLE_ASSISTANT, Message, TextDelta, ToolCall, Usage
from ostack_agent.agent_app import MAX_LINE_CHARS, ToolResultView, ToolUseView
from ostack_agent.tui import app as app_mod
from ostack_agent.tui import progress
from ostack_agent.tui.claude_controller import THREAD_NAME as CLAUDE_THREAD_NAME
from ostack_agent.tui.controller import THREAD_NAME, clock_value, turn_elapsed
from ostack_agent.tui.progress import (
    DEFAULT_COLUMNS,
    SPINNER_FRAMES,
    format_elapsed,
    progress_line,
    spinner_frame,
)
from ostack_agent.tui.view import (
    PHASE_THINKING,
    PHASE_WRITING,
    ChatView,
)
from tests import test_tui_app as tapp
from tests import test_tui_claude_controller as tcc
from tests.test_agent_app import Factory, Scripted, _config
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PROGRESS = ROOT / "src" / "ostack_agent" / "tui" / "progress.py"

WAIT = 5.0
FAKE_KEY = "sk-progress-FAKEKEY-0123456789abcdef"  # noqa: S105  # fake
FAKE_URL = "https://llm.example.invalid/v1"
SECRETS = (FAKE_KEY, FAKE_URL)
LEAKS = (FAKE_KEY, "FAKEKEY", FAKE_URL, "llm.example.invalid", "hunter2", "s3cr3tTok")
PHASE_WORDS = ("thinking...", "writing the answer...", "reading skill", "reading reference")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    names = (THREAD_NAME, CLAUDE_THREAD_NAME)
    for thread in threading.enumerate():
        if thread.name in names:
            thread.join(WAIT)
    assert [t for t in threading.enumerate() if t.name in names and t.is_alive()] == []


def _result(text: str = "", stop: str = STOP_DONE) -> TurnResult:
    return TurnResult(messages=(), text=text, stop_reason=stop, steps=1, usage=Usage())


def _assert_clean(text: str) -> None:
    for leak in LEAKS:
        assert leak not in text, (leak, text)
    assert not CONTROL.search(text), repr(text)


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


# --------------------------------------------------------------------------
# 1. pure progress module
# --------------------------------------------------------------------------


def test_progress_module_is_pure() -> None:
    assert {n.split(".")[0] for n in _imported_modules(PROGRESS)} <= {"math", "typing"}
    tree = ast.parse(PROGRESS.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("open", "print", "eval", "exec", "__import__")
    assert "\\x1b" not in PROGRESS.read_text(encoding="utf-8")


def test_spinner_frames_ascii() -> None:
    assert SPINNER_FRAMES == ("|", "/", "-", "\\")
    assert all(
        frame.isascii() and frame.isprintable() and len(frame) == 1 for frame in SPINNER_FRAMES
    )


def test_spinner_frame_deterministic_from_elapsed() -> None:
    step = progress.FRAME_SECONDS
    assert [spinner_frame(i * step) for i in range(6)] == ["|", "/", "-", "\\", "|", "/"]
    assert spinner_frame(1.3) == spinner_frame(1.3)
    for bad in (-1, float("nan"), float("inf"), None, "3", True, False, [1]):
        assert spinner_frame(bad) == SPINNER_FRAMES[0]


@pytest.mark.parametrize(
    "seconds, shown",
    [
        (0, "0s"),
        (0.9, "0s"),
        (12, "12s"),
        (12.99, "12s"),
        (59, "59s"),
        (60, "1m00s"),
        (65, "1m05s"),
        (3599, "59m59s"),
        (3600, "1h00m00s"),
        (3723, "1h02m03s"),
        (100 * 3600 + 1, "100h00m01s"),
        (-5, "0s"),
        (float("nan"), "0s"),
        (float("inf"), "0s"),
        (float("-inf"), "0s"),
        (None, "0s"),
        ("12", "0s"),
        (True, "0s"),
        (False, "0s"),
    ],
)
def test_format_elapsed(seconds: Any, shown: str) -> None:
    assert format_elapsed(seconds) == shown


def test_progress_line_format_and_width() -> None:
    assert progress_line("thinking...", 12.0, 80) == "| 12s  thinking..."
    assert progress_line("thinking...", 12.0, 6) == "| 12s "
    assert progress_line(None, 0, 80) == "| 0s"
    assert progress_line(123, 0, 80) == "| 0s"
    long = "x" * 500
    for bad in (0, -3, None, "80", True, 80.0):
        line = progress_line(long, 0, bad)
        assert len(line) == DEFAULT_COLUMNS
    assert len(progress_line(long, 0, 120)) == 120


def test_progress_line_never_holds_control_characters() -> None:
    nasty = "a\nb\rc\td\x1b[2Je\x9bf\x07g\x00h i"
    line = progress_line(nasty, 61, 200)
    assert line.startswith("| 1m01s  a b c d")
    assert not CONTROL.search(line)
    assert " " not in line
    assert "\n" not in line


# --------------------------------------------------------------------------
# 2. ChatView.phase
# --------------------------------------------------------------------------


def test_phase_sequence_openai_compat() -> None:
    v = ChatView(SECRETS)
    assert v.phase is None
    v.on_event(TextDelta("ignored outside a turn\n"))
    assert v.phase is None
    v.begin_turn("q")
    assert v.phase == PHASE_THINKING
    v.on_event(TextDelta(""))
    assert v.phase == PHASE_THINKING
    v.on_event(TextDelta("partial"))
    assert v.phase == PHASE_WRITING
    v.on_event(ToolCall(id="a", name="load_skill", arguments={"name": "check-control-plane"}))
    assert v.phase == "reading skill check-control-plane"
    v.on_event(ToolOutput(tool_call_id="a", exit_code=0, output="skill text"))
    assert v.phase == PHASE_THINKING
    v.on_event(
        ToolCall(
            id="b", name="read_reference", arguments={"path": "openstack-rca/references/rhosp.md"}
        )
    )
    assert v.phase == "reading reference openstack-rca/references/rhosp.md"
    v.on_event(ToolOutput(tool_call_id="b", exit_code=0, output="ref"))
    assert v.phase == PHASE_THINKING
    v.on_event(ToolCall(id="c", name="ostack", arguments={"argv": ["cp-health"]}))
    assert v.phase == "running: ostack cp-health"
    v.on_event(ToolOutput(tool_call_id="c", exit_code=1, output="x"))
    assert v.phase == PHASE_THINKING
    v.on_event(ToolCall(id="d", name="nope", arguments={}))
    assert v.phase == "running: (unknown tool)"
    v.on_event(ToolCall(id="e", name="load_skill", arguments={"name": 3}))
    assert v.phase == "reading skill (invalid arguments)"
    v.end_turn(_result())
    assert v.phase is None


def test_phase_sequence_claude_code() -> None:
    v = ChatView(SECRETS, agent_app.path_aliases("/srv/fake-deploy", "/home/fake-op"))
    v.begin_turn("q")
    v.on_event(ToolUseView("t1", "Bash", "ostack detect"))
    assert v.phase == "running: ostack detect"
    v.on_event(ToolResultView("t1", False, "rhosp"))
    assert v.phase == PHASE_THINKING
    v.on_event(ToolUseView("t2", "Read", '{"file_path": "/srv/fake-deploy/x.md"}'))
    assert v.phase == 'running: Read {"file_path": "./x.md"}'
    # A claude-code tool named like an openai-compat tool is still "running".
    v.on_event(ToolUseView("t3", "load_skill", "x"))
    assert v.phase == "running: load_skill x"
    v.on_event(TextDelta("answer"))
    assert v.phase == PHASE_WRITING
    v.end_turn(_result(), answer="answer")
    assert v.phase is None


def test_phase_unchanged_by_unknown_or_malformed_events() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(ToolCall(id="a", name="ostack", arguments={"argv": ["detect"]}))
    expected = "running: ostack detect"
    for event in (
        object(),
        None,
        Usage(1, 2),
        TextDelta(None),  # type: ignore[arg-type]
        ToolOutput(tool_call_id="unknown", exit_code=0, output="x"),
        ToolOutput(tool_call_id=None, exit_code=0, output="x"),  # type: ignore[arg-type]
        ToolOutput(tool_call_id="a", exit_code="0", output="x"),  # type: ignore[arg-type]
        ToolOutput(tool_call_id="a", exit_code=True, output="x"),
        ToolUseView("t", None, "x"),  # type: ignore[arg-type]
        ToolUseView("t", "Bash", None),  # type: ignore[arg-type]
        ToolResultView("unknown", False, "x"),
        ToolResultView("a", "no", "x"),  # type: ignore[arg-type]
    ):
        v.on_event(event)
        assert v.phase == expected
    # A tool output of an earlier turn's block does not change the phase.
    v.on_event(ToolOutput(tool_call_id="a", exit_code=0, output="x"))
    v.end_turn(_result())
    v.begin_turn("q2")
    v.on_event(TextDelta("x"))
    v.on_event(ToolOutput(tool_call_id="a", exit_code=0, output="x"))
    assert v.phase == PHASE_WRITING
    v.end_turn(_result())


def test_phase_none_after_clear_and_after_stopped_turn() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.end_turn(_result(stop=STOP_CANCELLED))
    assert v.phase is None
    v.clear()
    assert v.phase is None
    v.begin_turn("q2")
    assert v.phase == PHASE_THINKING


def test_phase_is_never_rendered() -> None:
    v = ChatView()
    v.begin_turn("q")
    v.on_event(ToolCall(id="a", name="load_skill", arguments={"name": "openstack-info"}))
    v.on_event(ToolOutput(tool_call_id="a", exit_code=0, output="x"))
    v.on_event(TextDelta("answer\n"))
    for _, text in v.render():
        for word in PHASE_WORDS:
            assert word not in text
    v.end_turn(_result())


# --------------------------------------------------------------------------
# 3. redaction
# --------------------------------------------------------------------------


def _leaky_events() -> List[Any]:
    return [
        ToolCall(
            id="a",
            name="ostack",
            arguments={
                "argv": ["logs", "nova-api", "password=hunter2", "token=s3cr3tTok", FAKE_KEY]
            },
        ),
        ToolCall(id="b", name="load_skill", arguments={"name": f"x {FAKE_URL} password=hunter2"}),
        ToolCall(id="c", name="read_reference", arguments={"path": f"a/{FAKE_KEY}\x1b[2J.md"}),
        ToolUseView("d", "Bash", f"ostack logs nova-api password=hunter2 {FAKE_URL}"),
        ToolUseView("e", "Read", f'{{"file_path": "/x \x1b[2J {FAKE_KEY} token=s3cr3tTok"}}'),
        ToolCall(id="f", name="ostack", arguments={"argv": ["info", "server", "y" * 1000]}),
    ]


def test_phase_and_progress_line_never_show_secrets() -> None:
    v = ChatView(SECRETS)
    v.begin_turn("q")
    seen = 0
    for event in _leaky_events():
        v.on_event(event)
        phase = v.phase
        assert isinstance(phase, str)
        assert phase.startswith(("running: ", "reading skill ", "reading reference "))
        assert len(phase) <= MAX_LINE_CHARS
        _assert_clean(phase)
        for columns in (20, 80, 400):
            _assert_clean(progress_line(phase, 3725.0, columns))
        seen += 1
    assert seen == len(_leaky_events())
    v.end_turn(_result())


def test_phase_takes_the_scrubbed_header_not_raw_arguments(monkeypatch) -> None:
    from ostack_agent.tui import view as view_mod

    monkeypatch.setattr(view_mod, "tool_call_line", lambda call, secrets=(): "> ostack shown-only")
    v = ChatView()
    v.begin_turn("q")
    v.on_event(ToolCall(id="a", name="ostack", arguments={"argv": ["raw-model-argument"]}))
    assert v.phase == "running: ostack shown-only"
    v.end_turn(_result())


# --------------------------------------------------------------------------
# 4. controllers: progress()
# --------------------------------------------------------------------------


def test_clock_helpers() -> None:
    assert clock_value(lambda: 3) == 3.0
    for bad in (lambda: None, lambda: "1", lambda: True, lambda: float("nan"), lambda: 1 / 0):
        assert clock_value(bad) is None
    assert turn_elapsed(lambda: 12.5, 0.0) == 12.5
    assert turn_elapsed(lambda: 1.0, 5.0) == 0.0
    assert turn_elapsed(lambda: 1.0, None) == 0.0
    assert turn_elapsed(lambda: 1 / 0, 0.0) == 0.0


class BlockingTurn:
    """``run_turn`` fake: one event, then waits for ``release`` (or cancel)."""

    def __init__(self, first: Any) -> None:
        self.first = first
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, provider: Any, messages: Any, **kw: Any) -> TurnResult:
        kw["on_event"](self.first)
        self.started.set()
        self.release.wait(WAIT)
        done = list(messages) + [Message(role=ROLE_ASSISTANT, content="a")]
        return TurnResult(
            messages=tuple(done), text="a", stop_reason=STOP_DONE, steps=1, usage=Usage()
        )


def test_chat_controller_progress_with_fake_clock() -> None:
    clock = FakeClock(0.0)
    turn = BlockingTurn(ToolCall(id="a", name="ostack", arguments={"argv": ["detect"]}))
    c = tapp._make(turn, clock=clock)
    assert c.progress() is None
    assert c.submit("q") == "started"
    assert turn.started.wait(WAIT)
    assert c.progress() == ("running: ostack detect", 0.0)
    clock.now = 12.5
    assert c.progress() == ("running: ostack detect", 12.5)
    turn.release.set()
    assert c.wait(WAIT)
    assert c.progress() is None


def test_chat_controller_progress_thinking_then_none_after_cancel() -> None:
    clock = FakeClock(50.0)
    turns = tapp.FakeTurns("block")
    c = tapp._make(turns, clock=clock)
    c.submit("q")
    assert turns.started.wait(WAIT)
    clock.now = 51.0
    assert c.progress() == (PHASE_WRITING, 1.0)
    assert c.cancel()
    assert c.wait(WAIT)
    assert c.progress() is None


def test_chat_controller_progress_survives_broken_clock() -> None:
    state = {"fail": False}

    def clock() -> float:
        if state["fail"]:
            raise OSError("clock gone")
        return 1.0

    turn = BlockingTurn(TextDelta("x"))
    c = tapp._make(turn, clock=clock)
    c.submit("q")
    assert turn.started.wait(WAIT)
    state["fail"] = True
    assert c.progress() == (PHASE_WRITING, 0.0)
    state["fail"] = False
    turn.release.set()
    assert c.wait(WAIT)


def test_claude_controller_progress_with_fake_clock() -> None:
    clock = FakeClock(0.0)
    gate = threading.Event()
    reached = threading.Event()

    def pause() -> None:
        reached.set()
        gate.wait(WAIT)

    session = tcc.FakeSession(
        [
            tcc.ToolUseView("t1", "Bash", f"ostack logs nova-api password=hunter2 {FAKE_URL}"),
            pause,
            tcc.ToolResultView("t1", False, "ok"),
            TextDelta("the answer"),
        ]
    )
    c = tcc._make(session, secrets=SECRETS, clock=clock)
    assert c.progress() is None
    assert c.submit("q") == "started"
    assert reached.wait(WAIT)
    phase, elapsed = c.progress()
    assert phase.startswith("running: ostack logs nova-api")
    _assert_clean(phase)
    assert elapsed == 0.0
    clock.now = 12.5
    assert c.progress() == (phase, 12.5)
    gate.set()
    assert c.wait(WAIT)
    assert c.progress() is None


def test_claude_controller_default_clock_is_monotonic() -> None:
    import inspect
    import time

    from ostack_agent.tui.claude_controller import ClaudeChatController

    default = inspect.signature(ClaudeChatController.__init__).parameters["clock"].default
    assert default is time.monotonic


def test_progress_uses_the_view_lock() -> None:
    # progress() must not run while another thread holds the controller lock.
    c = tapp._make(tapp.FakeTurns())
    got: List[Any] = []
    with c._lock:
        thread = threading.Thread(target=lambda: got.append(c.progress()))
        thread.start()
        thread.join(0.2)
        assert thread.is_alive()
    thread.join(WAIT)
    assert got == [None]


# --------------------------------------------------------------------------
# 5. full-screen application
# --------------------------------------------------------------------------


def test_chat_fragments_and_rows_with_progress() -> None:
    lines = [("class:user", "q")]
    assert app_mod.chat_fragments(lines, (), "| 1s  thinking...") == [
        (app_mod.STYLE_PROMPT, "> "),
        ("class:user", "q"),
        ("", "\n"),
        (app_mod.STYLE_PROGRESS, "| 1s  thinking..."),
    ]
    assert app_mod.chat_rows(lines, (), "| 1s") == 2
    assert app_mod.chat_rows(lines, ["b"], "| 1s") == 4
    assert app_mod.chat_rows(lines, ["b"], None) == 3
    assert app_mod.chat_fragments(lines) == [(app_mod.STYLE_PROMPT, "> "), ("class:user", "q")]
    assert app_mod.chat_fragments([], (), "p\nq") == [(app_mod.STYLE_PROGRESS, "p q")]


def test_progress_text_never_raises() -> None:
    class Busy:
        def progress(self) -> Any:
            return ("thinking...", 65.0)

    class Broken:
        def progress(self) -> Any:
            raise RuntimeError("x")

    class Odd:
        def __init__(self, value: Any) -> None:
            self.value = value

        def progress(self) -> Any:
            return self.value

    assert app_mod.progress_text(Busy(), 80) == "| 1m05s  thinking..."
    assert app_mod.progress_text(Busy(), 5) == "| 1m0"
    assert app_mod.progress_text(Broken(), 80) is None
    assert app_mod.progress_text(object(), 80) is None
    for value in (None, (), ("a",), (None, 1.0), ["thinking...", 1.0], "x"):
        assert app_mod.progress_text(Odd(value), 80) is None


def test_progress_style_rule_and_no_color() -> None:
    assert app_mod.STYLE_PROGRESS == "class:progress"
    assert "progress" in app_mod.STYLE_RULES
    assert any(w.startswith("ansi") for w in app_mod.STYLE_RULES["progress"].split())
    mono = app_mod.style_rules({"NO_COLOR": "1"})["progress"]
    assert not any(w.lower().startswith(("ansi", "fg:", "bg:", "#")) for w in mono.split())


def test_refresh_interval_bounded() -> None:
    assert 0 < app_mod.REFRESH_INTERVAL_S <= 0.5


def test_build_application_progress_line_while_busy() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.output import DummyOutput

    clock = FakeClock(0.0)
    turn = BlockingTurn(ToolCall(id="a", name="ostack", arguments={"argv": ["detect"]}))
    c = tapp._make(turn, clock=clock)
    with tapp._pipe_input() as inp:
        application = app_mod.build_application(c, tapp.STATUS, input=inp, output=DummyOutput())
    assert 0 < application.refresh_interval <= 0.5
    chat = list(application.layout.find_all_windows())[0].content

    def fragments() -> List[Any]:
        return [(s, t) for s, t, *_ in to_formatted_text(chat.text)]

    assert all(s != app_mod.STYLE_PROGRESS for s, _ in fragments())
    idle_rows = chat.get_cursor_position().y
    c.submit("q")
    assert turn.started.wait(WAIT)
    clock.now = 12.5
    shown = fragments()
    assert shown[-1] == (app_mod.STYLE_PROGRESS, "- 12s  running: ostack detect")
    # The cursor (scroll) stays on the progress line, the last one.
    rows = sum(1 for _, t in shown if t == "\n") + 1
    assert chat.get_cursor_position().y == rows - 1
    assert chat.get_cursor_position().y > idle_rows
    turn.release.set()
    assert c.wait(WAIT)
    assert all(s != app_mod.STYLE_PROGRESS for s, _ in fragments())


def test_e2e_progress_line_appears_while_busy_and_goes_away() -> None:
    pytest.importorskip("prompt_toolkit")
    import io

    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    screen = io.StringIO()
    output = Vt100_Output(screen, lambda: Size(rows=40, columns=100), enable_cpr=False)
    turn = BlockingTurn(ToolCall(id="a", name="ostack", arguments={"argv": ["cp-health"]}))
    c = tapp._make(turn)

    def script(send: Callable[[str], None]) -> None:
        send("q\r")
        assert turn.started.wait(WAIT)
        assert tapp._until(lambda: "running: ostack cp-health" in screen.getvalue())
        mark = len(screen.getvalue())
        turn.release.set()
        assert tapp._until(lambda: not c.busy)
        assert c.progress() is None
        # The screen is redrawn after the turn (the progress line is erased).
        assert tapp._until(lambda: len(screen.getvalue()) > mark)
        send("/exit\r")

    assert tapp._drive(c, script, output=output) == app_mod.EXIT_OK
    assert c.progress() is None


# --------------------------------------------------------------------------
# 6. line-based chat, ask, export and transcript unchanged
# --------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    from tests.test_agent_app import make_env

    return make_env(tmp_path, monkeypatch)


def _tool_then_answer() -> Scripted:
    return Scripted(
        [
            [ToolCall(id="c1", name="ostack", arguments={"argv": ["detect"]})],
            [TextDelta("The platform is rhosp.")],
        ]
    )


def _assert_no_progress(texts: List[str]) -> None:
    for text in texts:
        for word in PHASE_WORDS + ("running: ",):
            assert word not in text, (word, text)
        assert not re.match(r"^[|/\\-] \d+(h\d\dm\d\ds|m\d\ds|s)\b", text), text


def test_ask_shows_no_phase_or_spinner(env) -> None:
    from tests.test_agent_app import _run

    code, out, err = _run(_config(env), factory=Factory(_tool_then_answer()))
    assert code == 0, err
    assert out == ["The platform is rhosp."]
    _assert_no_progress(out + err)


def test_line_chat_shows_no_phase_or_spinner(env) -> None:
    from tests.test_agent_app_chat import _chat

    code, out, err, _ = _chat(_config(env), ["q"], Factory(_tool_then_answer()))
    assert code == 0, err
    _assert_no_progress(out + err)


def test_export_and_transcript_show_no_phase(tmp_path: Path) -> None:
    turns = tapp.FakeTurns("tool")
    c = tapp._make(turns)
    assert c.submit("q") == "started"
    assert c.wait(WAIT)
    target = tmp_path / "out.md"
    assert c.submit(f"/export {target}") == "handled"
    _assert_no_progress(target.read_text(encoding="utf-8").splitlines())
    _assert_no_progress([t for _, t in c.lines()])


def test_line_based_modules_do_not_import_progress() -> None:
    pkg = ROOT / "src" / "ostack_agent"
    for rel in ("agent_app.py", "agent_cli.py", "agent/transcript.py", "export.py"):
        names = _imported_modules(pkg / rel)
        assert not any(n.startswith("ostack_agent.tui.progress") for n in names), rel


def test_eval_shows_no_phase_or_spinner(env) -> None:
    from tests import test_agent_eval_cli as teval

    teval._config(env)
    code, out, err = teval._eval(provider=teval._provider())
    assert code == 0, err
    _assert_no_progress(out + err)


# --------------------------------------------------------------------------
# 7. overflow robustness of the redraw path (fix round 1)
# --------------------------------------------------------------------------

HUGE = (1e308, 10**400, -1e308, -(10**400), float("inf"), float("-inf"), float("nan"))


def test_huge_values_never_raise() -> None:
    for value in HUGE:
        assert spinner_frame(value) in SPINNER_FRAMES
        shown = format_elapsed(value)
        assert re.fullmatch(r"(\d+h\d\dm\d\ds|\d+m\d\ds|\d+s)", shown), shown
        line = progress_line("thinking...", value, 80)
        assert line.endswith("  thinking...") and len(line) <= 80


def test_huge_finite_values_clamp_to_max() -> None:
    clamped = format_elapsed(progress.MAX_SECONDS)
    assert format_elapsed(1e308) == clamped
    assert format_elapsed(10**400) == clamped
    assert format_elapsed(progress.MAX_SECONDS + 1) == clamped
    assert format_elapsed(-1e308) == "0s"
    assert format_elapsed(-(10**400)) == "0s"
    assert spinner_frame(10**400) == spinner_frame(progress.MAX_SECONDS)


def test_turn_elapsed_never_infinite() -> None:
    assert turn_elapsed(lambda: 1e308, -1e308) == 0.0
    assert turn_elapsed(lambda: -1e308, 1e308) == 0.0
    assert turn_elapsed(lambda: 10**400, 0.0) == 0.0  # float() overflow: no clock value
    assert turn_elapsed(lambda: 1e308, 0.0) == 1e308
    assert clock_value(lambda: 10**400) is None


def test_progress_text_with_huge_elapsed_never_raises() -> None:
    class Fixed:
        def __init__(self, elapsed: Any) -> None:
            self.elapsed = elapsed

        def progress(self) -> Any:
            return ("thinking...", self.elapsed)

    for value in HUGE:
        text = app_mod.progress_text(Fixed(value), 80)
        assert text is not None and text.endswith("  thinking...")

    class BadPhase(str):
        # progress_line iterates the phase: a failure there must be caught too.
        def __iter__(self) -> Any:
            raise RuntimeError("broken phase")

    class Exploding:
        def progress(self) -> Any:
            return (BadPhase("x"), 1.0)

    assert app_mod.progress_text(Exploding(), 80) is None
