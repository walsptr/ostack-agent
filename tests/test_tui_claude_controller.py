"""Tests for the UI-less claude-code chat controller ``ostack_agent.tui.claude_controller``.

A fake session replays the scrubbed stream-json fixtures of
``tests/fixtures/claude_code`` through the real parser: no process, no
network, no terminal. Every key, URL, password and path below is a fake
value. Every test leaves no turn thread.
"""

import ast
import os
import re
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional, Sequence, Tuple

import pytest

from ostack_agent import agent_app
from ostack_agent.agent.provider import ProviderError, TextDelta, Usage
from ostack_agent.config import AgentConfig, Config
from ostack_agent.providers.claude_code import (
    STREAM_ENDED_EARLY,
    ClaudeStreamState,
    ResultInfo,
    SessionInfo,
    ToolResultView,
    ToolUseView,
)
from ostack_agent.tui import app as app_mod
from ostack_agent.tui import claude_controller as cc_mod
from ostack_agent.tui import controller as controller_mod
from ostack_agent.tui.claude_controller import (
    BUSY_NOTE,
    RESULT_BUSY,
    RESULT_EXIT,
    RESULT_HANDLED,
    RESULT_IGNORED,
    RESULT_STARTED,
    THREAD_NAME,
    TURN_FAILED,
    TURN_NOT_STARTED,
    ClaudeChatController,
)
from ostack_agent.tui.controller import COPY_HELP, QUESTION_REFUSED
from ostack_agent.tui.view import (
    STYLE_ANSWER,
    STYLE_NOTE,
    STYLE_TOOL,
    STYLE_TOOL_BODY,
    STYLE_TOOL_FAILED,
    STYLE_USER,
    TURN_CANCELLED,
    LastTurn,
)
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
MODULE = PKG / "tui" / "claude_controller.py"
FIXTURES = ROOT / "tests" / "fixtures" / "claude_code"

WAIT = 5.0
NOW = datetime(2026, 12, 2, 1, 2, 3, tzinfo=timezone.utc)
DEPLOY_ROOT = "/srv/fake-deploy/ostack-agent"
HOME = "/home/fake-operator"
ALIASES = agent_app.path_aliases(DEPLOY_ROOT, HOME)
FAKE_KEY = "sk-cc-FAKEKEY-0123456789abcdef"  # noqa: S105  # fake
FAKE_URL = "https://llm.example.invalid/v1"
SECRETS = (FAKE_KEY, FAKE_URL)
LEAKS = (FAKE_KEY, "FAKEKEY", FAKE_URL, "llm.example.invalid", "hunter2", DEPLOY_ROOT, HOME)
SESSION_ID = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"
FIXTURE_SESSION_IDS = (
    SESSION_ID,
    "9f8e7d6c-5b4a-4392-8170-fedcba987654",
    "5a6b7c8d-9e0f-4a1b-8c2d-3e4f5a6b7c8d",
    "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d",
)


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    for thread in threading.enumerate():
        if thread.name == THREAD_NAME:
            thread.join(WAIT)
    alive = [t for t in threading.enumerate() if t.name == THREAD_NAME and t.is_alive()]
    assert alive == []


# --------------------------------------------------------------------------
# fakes
# --------------------------------------------------------------------------


class Stream:
    """Iterator of scripted items; callables run (not yielded), exceptions raise."""

    def __init__(self, items: Sequence[Any]) -> None:
        self.items = list(items)
        self.pos = 0
        self.closed = 0
        self.yielded: List[Any] = []

    def __iter__(self) -> "Stream":
        return self

    def __next__(self) -> Any:
        while self.pos < len(self.items):
            item = self.items[self.pos]
            self.pos += 1
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                item()
                continue
            self.yielded.append(item)
            return item
        raise StopIteration

    def close(self) -> None:
        self.closed += 1


class FakeSession:
    """Duck-typed session: ``turn(question, *, cancel)`` and ``reset()``."""

    def __init__(self, *scripts: Any) -> None:
        self.scripts = list(scripts)
        self.calls: List[Tuple[str, Any]] = []
        self.streams: List[Stream] = []
        self.resets = 0

    def turn(self, question: str, *, cancel: Optional[threading.Event] = None) -> Stream:
        self.calls.append((question, cancel))
        script = self.scripts.pop(0)
        if isinstance(script, BaseException):
            raise script
        stream = Stream(script)
        self.streams.append(stream)
        return stream

    def reset(self) -> None:
        self.resets += 1


def _items(name: str, **subst: str) -> List[Any]:
    """The parser items of one fixture (a parser error ends the list)."""
    text = (FIXTURES / name).read_text(encoding="utf-8")
    text = text.replace("@DEPLOY_ROOT@", DEPLOY_ROOT).replace("@HOME@", HOME)
    for old, new in subst.items():
        text = text.replace(old, new)
    state = ClaudeStreamState()
    items: List[Any] = []
    try:
        for line in text.encode("utf-8").splitlines(keepends=True):
            items.extend(state.feed(line))
        items.extend(state.finish())
    except ProviderError as exc:
        items.append(exc)
    return items


def _make(
    session: Any, *, secrets: Sequence[str] = (), aliases: Any = ALIASES, **kw: Any
) -> ClaudeChatController:
    agent_cfg = AgentConfig(provider="claude-code", model="configured-model")
    cfg = Config(platform="rhosp", agent=agent_cfg)
    kw.setdefault("now", lambda: NOW)
    return ClaudeChatController(session, cfg, agent_cfg, secrets, aliases, **kw)


def _texts(c: ClaudeChatController) -> List[str]:
    return [text for _, text in c.lines()]


def _styled(c: ClaudeChatController, style: str) -> List[str]:
    return [text for s, text in c.lines() if s == style]


def _ask(c: ClaudeChatController, text: str) -> None:
    assert c.submit(text) == RESULT_STARTED
    assert c.wait(WAIT)
    assert not c.busy


def _line_based(items: Sequence[Any], question: str) -> Tuple[List[str], List[str], List[Any]]:
    """stdout, stderr and export messages of the line-based chat for ``items``."""
    out: List[str] = []
    err: List[str] = []
    console = agent_app.Console(out.append, err.append, ())
    renderer = agent_app._ClaudeRenderer(console, ALIASES)
    messages = agent_app._claude_chat_turn(FakeSession(list(items)), renderer, question)
    return out, err, messages


def _assert_clean(lines: Sequence[str]) -> None:
    for text in lines:
        for leak in LEAKS:
            assert leak not in text, (leak, text)
        assert not re.search(r"[\x00-\x1f\x7f-\x9f]", text), repr(text)


def _until(predicate: Callable[[], bool], timeout: float = WAIT) -> bool:
    done = threading.Event()
    for _ in range(int(timeout / 0.01)):
        if predicate():
            return True
        done.wait(0.01)
    return predicate()


# --------------------------------------------------------------------------
# 1. construction and isolation
# --------------------------------------------------------------------------


_FORBIDDEN = ("prompt_toolkit", "subprocess", "socket", "claude_runner")


def test_module_imports_no_runner_process_network_or_ui() -> None:
    names = _imported_modules(MODULE)
    assert names
    for name in names:
        parts = name.split(".")
        for word in _FORBIDDEN:
            assert word not in parts, name
        assert parts[0] not in ("os", "pty", "http", "urllib", "ssl", "shutil"), name
    text = MODULE.read_text(encoding="utf-8")
    for word in _FORBIDDEN:
        assert word not in text, word
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert called not in ("open", "exec", "eval", "system", "Popen", "run"), called


def test_only_agent_app_imports_the_runner() -> None:
    importers = []
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        if any("claude_runner" in name.split(".") for name in _imported_modules(path)):
            importers.append(rel)
    assert importers == ["agent_app.py"]


def test_constants_shared_with_chat_controller() -> None:
    assert THREAD_NAME == "ostack-agent-claude-turn"
    assert THREAD_NAME != controller_mod.THREAD_NAME
    for name in ("RESULT_IGNORED", "RESULT_EXIT", "RESULT_STARTED", "RESULT_HANDLED"):
        assert getattr(cc_mod, name) == getattr(controller_mod, name)
    assert cc_mod.RESULT_BUSY == controller_mod.RESULT_BUSY
    assert cc_mod.TURN_FAILED == controller_mod.TURN_FAILED
    assert TURN_NOT_STARTED == agent_app.TURN_NOT_STARTED


def test_interface_matches_chat_controller() -> None:
    for name in (
        "submit",
        "cancel",
        "wait",
        "lines",
        "toggle_last_tool",
        "set_on_change",
        "busy",
    ):
        assert hasattr(ClaudeChatController, name), name


@pytest.mark.parametrize("session", [object(), None, "x"])
def test_session_must_be_duck_typed(session: Any) -> None:
    with pytest.raises(TypeError):
        _make(session)


def test_bad_arguments_refused() -> None:
    with pytest.raises(TypeError):
        _make(FakeSession(), on_change=3)
    with pytest.raises(TypeError):
        _make(FakeSession(), secrets="key")
    with pytest.raises(TypeError):
        _make(FakeSession(), aliases=(("/a",),))
    c = _make(FakeSession())
    with pytest.raises(TypeError):
        c.set_on_change(5)


# --------------------------------------------------------------------------
# 2. tui.app key actions with this controller
# --------------------------------------------------------------------------


def _blocking(gate: threading.Event, started: threading.Event) -> List[Any]:
    def block() -> None:
        started.set()
        gate.wait(WAIT)

    return [SessionInfo(SESSION_ID, "m"), TextDelta("first\n"), block, TextDelta("late")]


def test_app_actions_work_with_claude_controller() -> None:
    gate, started = threading.Event(), threading.Event()
    session = FakeSession(_items("session_basic.jsonl"), _blocking(gate, started))
    c = _make(session)
    assert app_mod.enter_action(c, "q1") == app_mod.Action(clear_input=True)
    assert c.wait(WAIT)
    assert app_mod.toggle_action(c) == app_mod.Action()
    assert STYLE_TOOL_BODY in [s for s, _ in c.lines()]
    assert app_mod.interrupt_action(c) == app_mod.Action(exit_code=app_mod.EXIT_INTERRUPTED)
    confirm = app_mod.ExitConfirm()
    assert app_mod.eof_action(c, "text", confirm) is None
    app_mod.enter_action(c, "q2")
    assert started.wait(WAIT)
    assert app_mod.interrupt_action(c) == app_mod.Action()
    gate.set()
    assert c.wait(WAIT)
    assert app_mod.eof_action(c, "", confirm) == app_mod.Action()
    assert _texts(c)[-1] == app_mod.EXIT_CONFIRM_NOTE
    action = app_mod.eof_action(c, "", confirm)
    assert action == app_mod.Action(exit_code=app_mod.EXIT_OK)
    assert app_mod.escape_action(c) == app_mod.Action()
    assert app_mod.enter_action(c, "/exit") == app_mod.Action(
        exit_code=app_mod.EXIT_OK, clear_input=True
    )


def test_set_on_change_and_errors_swallowed() -> None:
    calls: List[int] = []
    c = _make(FakeSession(_items("session_basic.jsonl")))
    c.set_on_change(lambda: calls.append(1))
    c.submit("/help")
    assert calls
    c.set_on_change(lambda: 1 / 0)
    _ask(c, "q")
    assert _styled(c, STYLE_ANSWER) == [
        "Checking the server status.",
        "",
        "The server is in ERROR after a failed connection.",
    ]
    c.set_on_change(None)
    c.submit("/help")


# --------------------------------------------------------------------------
# 3. input rules
# --------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["", "   ", "\t"])
def test_blank_is_ignored(text: str) -> None:
    session = FakeSession()
    c = _make(session)
    assert c.submit(text) == RESULT_IGNORED
    assert c.lines() == [] and session.calls == []


@pytest.mark.parametrize("text", ["/exit", "/quit", "  /quit  "])
def test_exit_idle(text: str) -> None:
    c = _make(FakeSession())
    assert c.submit(text) == RESULT_EXIT
    assert c.lines() == []


def test_exit_cancels_active_turn() -> None:
    gate, started = threading.Event(), threading.Event()
    session = FakeSession(_blocking(gate, started))
    c = _make(session)
    c.submit("q")
    assert started.wait(WAIT)
    assert c.submit("/exit") == RESULT_EXIT
    question, cancel = session.calls[0]
    assert cancel.is_set()
    gate.set()
    assert c.wait(WAIT)


def test_help_lines() -> None:
    c = _make(FakeSession())
    assert c.submit("/help") == RESULT_HANDLED
    # One note per help line, through display_line (as the openai-compat TUI).
    help_lines = agent_app.CLAUDE_CHAT_HELP + (COPY_HELP,)
    expected = [agent_app.display_line(line) for line in help_lines]
    assert _styled(c, STYLE_NOTE) == expected == _texts(c)


@pytest.mark.parametrize("text", ["/model", "  /model  ", "/model opus", "/model sk-not-echoed"])
def test_model_static_before_first_turn_no_turn(text: str) -> None:
    session = FakeSession()
    c = _make(session)
    assert c.submit(text) == RESULT_HANDLED
    # The lines of the line-based claude-code chat before any turn.
    assert _texts(c) == ["model: -", agent_app.CLAUDE_MODEL_FIXED]
    assert _texts(c)[1] == (
        "ostack-agent: the model is chosen by the Claude CLI and cannot be changed here"
    )
    assert "not-echoed" not in " ".join(_texts(c)) and "opus" not in " ".join(_texts(c))
    assert not c.busy
    assert session.calls == [] and session.resets == 0


def test_model_static_after_turn_shows_init_model() -> None:
    session = FakeSession(_items("session_basic.jsonl"), _items("session_basic.jsonl"))
    c = _make(session)
    _ask(c, "q1")
    before = len(c.lines())
    assert c.submit("/model") == RESULT_HANDLED
    assert c.submit("/model other-model") == RESULT_HANDLED
    shown = ["model: claude-model-fixture", agent_app.CLAUDE_MODEL_FIXED]
    assert _texts(c)[before:] == shown + shown
    assert "other-model" not in " ".join(_texts(c))
    # No turn for /model; the next question is the second turn.
    assert len(session.calls) == 1 and session.resets == 0
    _ask(c, "q2")
    assert len(session.calls) == 2


def test_model_static_redacts_init_model() -> None:
    session = FakeSession([SessionInfo(SESSION_ID, f"model {FAKE_KEY}\x1b[31m")])
    c = _make(session, secrets=(FAKE_KEY,))
    _ask(c, "q")
    assert c.submit("/model") == RESULT_HANDLED
    shown = _texts(c)[-2:]
    assert shown[1] == agent_app.CLAUDE_MODEL_FIXED
    assert shown[0].startswith("model: model ")
    assert FAKE_KEY not in shown[0] and "\x1b" not in shown[0]


@pytest.mark.parametrize("text", ["/HELP", "/exit now", "/MODEL", "/export\tx"])
def test_unknown_command(text: str) -> None:
    session = FakeSession()
    c = _make(session)
    assert c.submit(text) == RESULT_HANDLED
    assert _texts(c) == [agent_app.UNKNOWN_COMMAND]
    assert session.calls == []


def test_clear_resets_session_view_and_history(tmp_path: Path) -> None:
    session = FakeSession(_items("session_basic.jsonl"))
    c = _make(session)
    _ask(c, "q")
    assert c.submit("/clear") == RESULT_HANDLED
    assert session.resets == 1
    assert _texts(c) == [agent_app.CONVERSATION_CLEARED]
    c.submit(f"/export {tmp_path / 'x.md'}")
    assert _texts(c)[-1] == agent_app.NOTHING_TO_EXPORT
    assert not (tmp_path / "x.md").exists()


def test_clear_while_busy_is_refused() -> None:
    gate, started = threading.Event(), threading.Event()
    session = FakeSession(_blocking(gate, started))
    c = _make(session)
    c.submit("q")
    assert started.wait(WAIT)
    assert c.submit("/clear") == RESULT_BUSY
    assert session.resets == 0
    assert _texts(c)[-1] == BUSY_NOTE == "ostack-agent: a turn is already active"
    gate.set()
    assert c.wait(WAIT)
    assert _texts(c)[0] == "q"


def test_clear_when_session_refuses_reset() -> None:
    class Refusing(FakeSession):
        def reset(self) -> None:
            raise RuntimeError("claude-code: a turn is already running")

    c = _make(Refusing())
    assert c.submit("/clear") == RESULT_BUSY
    assert _texts(c) == [BUSY_NOTE]


def test_question_while_busy_does_not_start_second_turn() -> None:
    gate, started = threading.Event(), threading.Event()
    session = FakeSession(_blocking(gate, started), _items("session_basic.jsonl"))
    c = _make(session)
    c.submit("q1")
    assert started.wait(WAIT)
    assert c.busy
    assert c.submit("q2") == RESULT_BUSY
    assert len(session.calls) == 1
    gate.set()
    assert c.wait(WAIT)
    assert BUSY_NOTE in _texts(c)


@pytest.mark.parametrize("question", ["x" * 9000, "bad \ud800 password=hunter2", " \t "])
def test_refused_question_is_never_echoed(question: str) -> None:
    from ostack_agent import cli

    problem = cli.question_problem(question)
    assert problem is not None
    session = FakeSession()
    c = _make(session)
    assert c.submit(question) == (RESULT_IGNORED if not question.strip() else RESULT_HANDLED)
    if not question.strip():
        return
    assert _texts(c) == [QUESTION_REFUSED.format(problem=problem)]
    assert session.calls == []
    _assert_clean(_texts(c))


# --------------------------------------------------------------------------
# 4. turn thread, cancel event, closing
# --------------------------------------------------------------------------


def test_turn_thread_name_and_fresh_cancel_event() -> None:
    seen: List[Tuple[str, bool]] = []

    def record() -> None:
        thread = threading.current_thread()
        seen.append((thread.name, thread.daemon))

    session = FakeSession([record, *_items("session_basic.jsonl")], [record])
    c = _make(session)
    _ask(c, "q1")
    _ask(c, "q2")
    assert seen == [(THREAD_NAME, True)] * 2
    (q1, e1), (q2, e2) = session.calls
    assert (q1, q2) == ("q1", "q2")
    assert isinstance(e1, threading.Event) and isinstance(e2, threading.Event)
    assert e1 is not e2 and not e1.is_set()


def test_iterator_closed_after_normal_turn() -> None:
    session = FakeSession(_items("session_basic.jsonl"))
    c = _make(session)
    _ask(c, "q")
    assert session.streams[0].closed == 1


def test_iterator_closed_on_unexpected_exception() -> None:
    session = FakeSession([TextDelta("partial\n"), KeyError("secret password=hunter2")])
    c = _make(session)
    _ask(c, "q")
    assert session.streams[0].closed == 1
    assert _texts(c)[-1] == TURN_FAILED.format(name="KeyError")
    _assert_clean(_texts(c))


def test_iterator_closed_on_provider_error() -> None:
    session = FakeSession([TextDelta("x"), ProviderError("claude-code: timed out")])
    c = _make(session)
    _ask(c, "q")
    assert session.streams[0].closed == 1


def test_iterator_closed_on_cancel_and_turn_not_recorded(tmp_path: Path) -> None:
    gate, started = threading.Event(), threading.Event()
    session = FakeSession(_blocking(gate, started))
    c = _make(session)
    c.submit("q")
    assert started.wait(WAIT)
    assert c.cancel() is True
    gate.set()
    assert c.wait(WAIT)
    stream = session.streams[0]
    assert stream.closed == 1
    # The cancel is seen before the next item is shown: "late" never is.
    assert "late" not in " ".join(_texts(c))
    assert _texts(c)[-1] == TURN_CANCELLED
    assert not any("claude-code: cancelled" in t for t in _texts(c))
    assert agent_app.CLAUDE_CANCELLED == "claude-code: cancelled"
    c.submit(f"/export {tmp_path / 'x.md'}")
    assert _texts(c)[-1] == agent_app.NOTHING_TO_EXPORT
    assert c.cancel() is False


def test_cancel_reported_by_provider_error() -> None:
    session_ref: List[FakeSession] = []

    def cancel_now() -> None:
        session_ref[0].calls[0][1].set()

    session = FakeSession([cancel_now, ProviderError(agent_app.CLAUDE_CANCELLED)])
    session_ref.append(session)
    c = _make(session)
    _ask(c, "q")
    assert _texts(c) == ["q", TURN_CANCELLED]
    assert session.streams[0].closed == 1


def test_iteration_stops_at_error_result() -> None:
    after = TextDelta("never shown")
    items = [*_items("session_error.jsonl"), after]
    session = FakeSession(items)
    c = _make(session)
    _ask(c, "q")
    stream = session.streams[0]
    assert after not in stream.yielded
    assert isinstance(stream.yielded[-1], ResultInfo) and stream.yielded[-1].is_error
    assert stream.closed == 1
    assert "never shown" not in " ".join(_texts(c))


def test_thread_start_failure_closes_turn(monkeypatch) -> None:
    class NoThread(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    session = FakeSession(_items("session_basic.jsonl"))
    c = _make(session)
    monkeypatch.setattr(cc_mod.threading, "Thread", NoThread)
    assert c.submit("q") == RESULT_HANDLED
    monkeypatch.undo()
    assert not c.busy
    assert _texts(c) == ["q", TURN_NOT_STARTED.format(name="RuntimeError")]
    assert session.calls == []


# --------------------------------------------------------------------------
# 5. display: identical to the line-based chat
# --------------------------------------------------------------------------


def _stop_lines(err: Sequence[str]) -> List[str]:
    return [line for line in err if line.startswith("ostack-agent: turn stopped")]


@pytest.mark.parametrize(
    "items",
    [
        _items("session_basic.jsonl"),
        _items("session_error.jsonl"),
        _items("session_escape.jsonl"),
        _items("session_paths.jsonl"),
        # timeout, generic error, stream ended early (parser), no result at all
        [*_items("session_basic.jsonl")[:-2], ProviderError("claude-code: timed out")],
        [*_items("session_basic.jsonl")[:-2], ProviderError("claude-code: invalid output")],
        [*_items("session_basic.jsonl")[:-2], ProviderError(STREAM_ENDED_EARLY)],
        _items("session_basic.jsonl")[:-2],
        # several texts in one segment and across a tool
        [
            TextDelta("one"),
            TextDelta("two\n\nthree"),
            ToolUseView("t1", "Bash", "ostack detect"),
            ToolResultView("t1", False, "rhosp"),
            TextDelta("four"),
            ResultInfo(False, "success", 2),
        ],
        [TextDelta("\n\n  \n"), ResultInfo(False, "success", 1)],
    ],
)
def test_display_matches_line_based_chat(items: List[Any]) -> None:
    out, err, messages = _line_based(items, "question?")
    # A fixed clock: every finished tool block shows the duration 0.0s.
    c = _make(FakeSession(items), clock=lambda: 5.0)
    _ask(c, "question?")
    lines = c.lines()
    assert lines[0] == (STYLE_USER, "question?")
    expected_answer = out[0].split("\n") if out else []
    assert _styled(c, STYLE_ANSWER) == expected_answer
    # One compact line per tool block: the stderr header, duration and status.
    headers = [line for line in err if line.startswith("> ")]
    statuses = [line.strip() for line in err if line.startswith("  exit ")]
    compact = [h + "  0.0s  " + st for h, st in zip(headers, statuses)]
    compact += headers[len(statuses) :]  # still running when the turn ended
    tools = [t for s, t in lines if s in (STYLE_TOOL, STYLE_TOOL_FAILED)]
    assert tools == compact
    failed = [h + "  0.0s  " + st for h, st in zip(headers, statuses) if "exit error" in st]
    assert _styled(c, STYLE_TOOL_FAILED) == failed
    assert [t for s, t in lines if s == STYLE_NOTE] == _stop_lines(err)
    # Only user, tools, answer and the stop line: no header, no session id.
    shown_err = [line for line in err if not line.startswith(("provider: ", "  exit "))]
    assert len(lines) == 1 + len(shown_err) + len(expected_answer)
    text = " ".join(t for _, t in lines)
    assert "claude-model-fixture" not in text
    for session_id in FIXTURE_SESSION_IDS:
        assert session_id not in text
    # Answer after the tool blocks of the turn.
    styles = [s for s, _ in lines]
    if expected_answer and STYLE_TOOL in styles:
        last_tool = max(i for i, s in enumerate(styles) if s in (STYLE_TOOL, STYLE_TOOL_FAILED))
        assert styles.index(STYLE_ANSWER) > last_tool


def test_tool_blocks_body_and_aliases() -> None:
    c = _make(FakeSession(_items("session_paths.jsonl")))
    _ask(c, "q")
    tools = _styled(c, STYLE_TOOL)
    assert tools[0].startswith('> Read {"file_path":"./.claude/skills/openstack-rca/SKILL.md"}  ')
    assert tools[1].startswith('> Glob {"path":"~/notes","pattern":"*.md"}  ')
    assert c.toggle_last_tool() is True  # last block (empty output): no body
    assert _styled(c, STYLE_TOOL_BODY) == []
    c2 = _make(FakeSession(_items("session_paths.jsonl")))
    _ask(c2, "q")
    with c2._lock:
        c2._view.toggle_tool(1)
    assert _styled(c2, STYLE_TOOL_BODY) == ["~/notes/a.md"]


def test_session_info_model_kept_never_shown() -> None:
    session = FakeSession(
        _items("session_basic.jsonl"),
        _items("session_basic.jsonl", **{"claude-model-fixture": "second-model"}),
    )
    c = _make(session)
    assert c.model is None
    _ask(c, "q1")
    assert c.model == "claude-model-fixture"
    _ask(c, "q2")
    assert c.model == "claude-model-fixture"
    text = " ".join(_texts(c))
    assert "model" not in text and SESSION_ID not in text


def test_usage_and_result_show_nothing() -> None:
    c = _make(FakeSession([Usage(1, 2), ResultInfo(False, "success", 1), Usage(3, 4)]))
    _ask(c, "q")
    assert _texts(c) == ["q"]


def test_text_delta_that_is_not_text_is_ignored() -> None:
    c = _make(FakeSession([TextDelta(5), TextDelta("ok"), ResultInfo(False, "success", 1)]))
    _ask(c, "q")
    assert _texts(c) == ["q", "ok"]


# --------------------------------------------------------------------------
# 6. export history
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["session_basic.jsonl", "session_error.jsonl", "session_paths.jsonl"]
)
def test_history_matches_line_based_chat(name: str) -> None:
    items = _items(name)
    _out, _err, messages = _line_based(items, f"why {DEPLOY_ROOT}/x?")
    c = _make(FakeSession(items))
    _ask(c, f"why {DEPLOY_ROOT}/x?")
    assert c._history.messages() == messages
    assert messages[0].content == "why ./x?"


def test_export_file_matches_line_based_export(tmp_path: Path) -> None:
    items = _items("session_paths.jsonl")
    _out, _err, messages = _line_based(items, "q")
    notes: List[str] = []
    console = agent_app.Console(notes.append, notes.append, ())
    agent_cfg = AgentConfig(provider="claude-code", model="configured-model")
    exporter = agent_app.Exporter(
        console,
        Config(platform="rhosp", agent=agent_cfg),
        agent_cfg,
        lambda: NOW,
        provider="claude-code",
    )
    exporter.model = "claude-model-fixture"
    history = agent_app.ShownHistory()
    history.add(messages)
    exporter.export(history.messages(), str(tmp_path / "line.md"), omitted=history.omitted)

    c = _make(FakeSession(items))
    _ask(c, "q")
    assert c.submit(f"/export {tmp_path / 'tui.md'}") == RESULT_HANDLED
    assert _texts(c)[-1] == agent_app.EXPORTED.format(count=len(messages))
    tui = (tmp_path / "tui.md").read_text(encoding="utf-8")
    assert tui == (tmp_path / "line.md").read_text(encoding="utf-8")
    assert "provider: claude-code" in tui or "claude-code" in tui
    assert "claude-model-fixture" in tui
    assert stat.S_IMODE(os.stat(tmp_path / "tui.md").st_mode) == 0o600
    assert str(tmp_path) not in " ".join(_texts(c))


def test_export_model_empty_before_any_session_info(tmp_path: Path) -> None:
    c = _make(FakeSession([TextDelta("hi"), ResultInfo(False, "success", 1)]))
    _ask(c, "q")
    c.submit(f"/export {tmp_path / 'x.md'}")
    doc = (tmp_path / "x.md").read_text(encoding="utf-8")
    assert "configured-model" not in doc


def test_export_omitted_counts_dropped_turns(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(agent_app, "MAX_CHAT_MESSAGES", 4)
    scripts = [[TextDelta("a"), ResultInfo(False, "success", 1)] for _ in range(3)]
    c = _make(FakeSession(*scripts))
    for n in range(3):
        _ask(c, f"q{n}")
    assert c._history.omitted == 2
    c.submit(f"/export {tmp_path / 'x.md'}")
    doc = (tmp_path / "x.md").read_text(encoding="utf-8")
    assert "2 earlier messages omitted" in doc


@pytest.mark.parametrize("exc", [ValueError, RuntimeError])
def test_turn_not_started_is_not_recorded(exc: type, tmp_path: Path) -> None:
    session = FakeSession(exc("claude-code: invalid question password=hunter2"))
    c = _make(session)
    _ask(c, "q")
    assert _texts(c) == ["q", TURN_NOT_STARTED.format(name=exc.__name__)]
    c.submit(f"/export {tmp_path / 'x.md'}")
    assert _texts(c)[-1] == agent_app.NOTHING_TO_EXPORT
    assert not c.busy


@pytest.mark.parametrize("exc", [TypeError, KeyError, OSError])
def test_other_start_exception_is_turn_failed(exc: type) -> None:
    c = _make(FakeSession(exc("boom password=hunter2")))
    _ask(c, "q")
    assert _texts(c) == ["q", TURN_FAILED.format(name=exc.__name__)]
    assert not c.busy


def test_turn_failed_mid_stream_is_not_recorded(tmp_path: Path) -> None:
    c = _make(FakeSession([TextDelta("x\n"), ValueError("bad"), TextDelta("y")]))
    _ask(c, "q")
    assert _texts(c)[-1] == TURN_FAILED.format(name="ValueError")
    c.submit(f"/export {tmp_path / 'x.md'}")
    assert _texts(c)[-1] == agent_app.NOTHING_TO_EXPORT


def test_stopped_turn_is_recorded_with_note() -> None:
    c = _make(FakeSession(_items("session_error.jsonl")))
    _ask(c, "q")
    assert c._history.messages()[-1].content == "turn stopped (error)"


# --------------------------------------------------------------------------
# 7. security and wait()
# --------------------------------------------------------------------------


def _hostile_items(snapshot: Optional[Callable[[], None]] = None) -> List[Any]:
    return [
        SessionInfo(SESSION_ID, f"model {FAKE_KEY}"),
        TextDelta(
            f"answer password=hunter2 key {FAKE_KEY}\nsee {DEPLOY_ROOT}/runtime/a.md and"
            f" {HOME}/notes\n\x1b]0;title\x07\x1b[31mred\x1b[0m\n"
        ),
        *([snapshot] if snapshot is not None else []),
        ToolUseView("t1", "Bash", f"ostack logs nova-api password=hunter2 {FAKE_URL}"),
        ToolUseView("t2", "Read", f'{{"file_path": "{DEPLOY_ROOT}/x \x1b[2J {FAKE_KEY}"}}'),
        ToolResultView(
            "t1", False, f"line password=hunter2\n\x1b]8;;{FAKE_URL}\x1b\\x\n{FAKE_KEY}"
        ),
        ToolResultView("t2", True, f"{DEPLOY_ROOT}/x\npassword: hunter2\n{FAKE_URL}"),
        TextDelta(f"more {FAKE_URL} done"),
        ResultInfo(False, "success", 2),
    ]


def test_secrets_never_shown_nor_exported(tmp_path: Path) -> None:
    live: List[List[Tuple[str, str]]] = []
    holder: List[ClaudeChatController] = []
    c = _make(FakeSession(_hostile_items(lambda: live.append(holder[0].lines()))), secrets=SECRETS)
    holder.append(c)
    _ask(c, f"check {DEPLOY_ROOT}/a")
    # While streaming: the released answer lines are aliased and redacted.
    assert len(live) == 1
    streamed = [t for s, t in live[0] if s == STYLE_ANSWER]
    assert streamed[1] == "see ./runtime/a.md and ~/notes"
    _assert_clean([t for s, t in live[0] if s != STYLE_USER])
    # After the end: the final answer block is aliased too.
    assert "see ./runtime/a.md and ~/notes" in _styled(c, STYLE_ANSWER)
    with c._lock:
        for index in range(c._view.tool_count):
            c._view.toggle_tool(index)
    lines = c.lines()
    assert any(s == STYLE_TOOL_BODY for s, _ in lines)
    # The question line is the user's own text (not aliased, like the line chat).
    _assert_clean([t for s, t in lines if s != STYLE_USER])
    for _, text in lines:
        assert FAKE_KEY not in text and "hunter2" not in text and FAKE_URL not in text
    assert c.model is not None and FAKE_KEY not in c.model
    c.submit(f"/export {tmp_path / 'x.md'}")
    doc = (tmp_path / "x.md").read_text(encoding="utf-8")
    for leak in LEAKS:
        assert leak not in doc, leak
    assert "\x1b" not in doc and "\x07" not in doc
    _assert_clean(_texts(c)[1:])


def test_wait_includes_final_on_change() -> None:
    reached, entered, release = threading.Event(), threading.Event(), threading.Event()

    def on_change() -> None:
        if threading.current_thread().name == THREAD_NAME and reached.is_set():
            entered.set()
            release.wait(WAIT)

    c = _make(FakeSession([TextDelta("x"), reached.set]), on_change=on_change)
    c.submit("q")
    assert entered.wait(WAIT)
    assert _until(lambda: not c.busy)
    assert c.wait(0.05) is False
    release.set()
    assert c.wait(WAIT) is True
    assert c.wait(0) is True


def test_only_tui_run_builds_the_claude_controller() -> None:
    # 4c-2b-2: the full-screen chat is started by tui/run.py only.
    text = (PKG / "agent_cli.py").read_text(encoding="utf-8")
    assert "claude_controller" not in text
    assert "ClaudeChatController" in (PKG / "tui" / "run.py").read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# last_turn (status bar statistics)
# --------------------------------------------------------------------------


class SeqClock:
    """Monotonic fake: gives ``values`` in turn, then repeats the last one."""

    def __init__(self, *values: Any) -> None:
        self.values = list(values)

    def __call__(self) -> Any:
        value = self.values.pop(0) if len(self.values) > 1 else self.values[0]
        if isinstance(value, BaseException):
            raise value
        return value


DONE_ITEMS = [TextDelta("answer"), Usage(100, 20), Usage(3, 4), ResultInfo(False, "success", 1)]


def test_last_turn_none_before_any_turn() -> None:
    assert _make(FakeSession()).last_turn is None


def test_last_turn_after_finished_turn_uses_claude_turn_usage() -> None:
    c = _make(FakeSession(DONE_ITEMS), clock=SeqClock(5.0, 17.25))
    _ask(c, "q")
    assert c.last_turn == LastTurn(seconds=12.25, usage=Usage(103, 24))


def test_last_turn_after_error_result_is_recorded() -> None:
    items = [Usage(7, 8), ResultInfo(True, "error_during_execution", 1)]
    c = _make(FakeSession(items), clock=SeqClock(1.0, 3.0))
    _ask(c, "q")
    assert c.last_turn == LastTurn(seconds=2.0, usage=Usage(7, 8))


def test_last_turn_without_usage_has_zero_usage() -> None:
    c = _make(FakeSession([TextDelta("a"), ResultInfo(False, "success", 1)]), clock=SeqClock(1.0))
    _ask(c, "q")
    assert c.last_turn == LastTurn(seconds=0.0, usage=Usage())


def test_last_turn_unchanged_by_cancelled_failed_or_refused_turns() -> None:
    session_ref: List[FakeSession] = []

    def cancel_now() -> None:
        session_ref[0].calls[-1][1].set()

    session = FakeSession(
        DONE_ITEMS,
        [Usage(50, 50), cancel_now, ProviderError(agent_app.CLAUDE_CANCELLED)],
        [Usage(60, 60), RuntimeError("boom")],
        ValueError("not started"),
        RuntimeError("not started"),
    )
    session_ref.append(session)
    c = _make(session, clock=SeqClock(0.0, 4.0, 90.0))
    _ask(c, "q1")
    expected = LastTurn(seconds=4.0, usage=Usage(103, 24))
    assert c.last_turn == expected
    for question in ("q2", "q3", "q4", "q5"):
        _ask(c, question)
        assert c.last_turn == expected
    assert _texts(c).count(TURN_CANCELLED) == 1
    # Refused before it starts.
    assert c.submit("x" * 100_000) == RESULT_HANDLED
    assert c.last_turn == expected


@pytest.mark.parametrize(
    "clock",
    [
        SeqClock(10.0, 5.0),
        SeqClock(10.0, RuntimeError("clock")),
        SeqClock(RuntimeError("clock"), 5.0),
        SeqClock(10.0, float("inf")),
        SeqClock(1.0, None),
    ],
)
def test_last_turn_bad_clock_gives_no_duration(clock: Any) -> None:
    c = _make(FakeSession(DONE_ITEMS), clock=clock)
    _ask(c, "q")
    assert c.last_turn == LastTurn(seconds=None, usage=Usage(103, 24))


def test_clear_resets_last_turn() -> None:
    c = _make(FakeSession(DONE_ITEMS), clock=SeqClock(1.0, 2.0))
    _ask(c, "q")
    assert c.last_turn is not None
    assert c.submit("/clear") == RESULT_HANDLED
    assert c.last_turn is None


def test_failed_reset_keeps_last_turn() -> None:
    class StuckSession(FakeSession):
        def reset(self) -> None:
            raise RuntimeError("busy")

    c = _make(StuckSession(DONE_ITEMS), clock=SeqClock(1.0, 2.0))
    _ask(c, "q")
    before = c.last_turn
    assert c.submit("/clear") == RESULT_BUSY
    assert c.last_turn == before


def test_last_turn_reads_under_the_lock() -> None:
    c = _make(FakeSession())
    held, done = threading.Event(), threading.Event()

    def holder() -> None:
        with c._lock:
            held.set()
            done.wait(WAIT)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(WAIT)
    got: List[Any] = []
    reader = threading.Thread(target=lambda: got.append(c.last_turn))
    reader.start()
    reader.join(0.2)
    assert reader.is_alive() and got == []
    done.set()
    reader.join(WAIT)
    t.join(WAIT)
    assert got == [None]


def test_status_bar_after_claude_turn() -> None:
    c = _make(FakeSession(DONE_ITEMS), clock=SeqClock(1.0, 13.3))
    _ask(c, "q")
    assert app_mod.status_bar_text(c, "base") == "base  |  last: 12.3s | tokens: 103 in / 24 out"
