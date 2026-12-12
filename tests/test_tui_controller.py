"""Tests for the UI-less chat controller ``ostack_agent.tui.controller``.

Fake providers and tool runners only: no network, no process, no terminal.
Every key, URL and password below is a fake value that must never appear in
a rendered line nor in an exported file. Every test leaves no turn thread.
"""

import dataclasses
import functools
import os
import re
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, List, Optional, Sequence, Tuple

import pytest

from ostack_agent import agent_app, cli
from ostack_agent.agent import loop
from ostack_agent.agent.loop import (
    STOP_CANCELLED,
    STOP_DONE,
    STOP_ERROR,
    STOP_MAX_STEPS,
    STOP_TIMEOUT,
    TurnResult,
)
from ostack_agent.agent.prompt import SYSTEM_PROMPT
from ostack_agent.agent.provider import (
    ROLE_ASSISTANT,
    ROLE_SYSTEM,
    ROLE_USER,
    Message,
    Provider,
    ProviderError,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.agent.tools import ToolResult
from ostack_agent.config import AgentConfig, Config, ConfigError
from ostack_agent.tui import controller as controller_mod
from ostack_agent.tui.controller import (
    BUSY_NOTE,
    COPY_HELP,
    QUESTION_REFUSED,
    RESULT_BUSY,
    RESULT_EXIT,
    RESULT_HANDLED,
    RESULT_IGNORED,
    RESULT_STARTED,
    THREAD_NAME,
    TURN_FAILED,
    ChatController,
)
from ostack_agent.tui.view import TURN_CANCELLED, LastTurn
from tests.test_agent_app import Scripted
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
SKILLS_DIR = ROOT / ".claude" / "skills"

ENV_NAME = "OSTACK_TEST_TUI_KEY"
FAKE_KEY = "sk-ctrl-FAKEKEY-0123456789abcdef"  # noqa: S105  # fake
FAKE_URL = "https://llm.example.invalid/v1"
LEAKS = (FAKE_KEY, "FAKEKEY", FAKE_URL, "llm.example.invalid", "hunter2")
WAIT = 5.0
NOW = datetime(2026, 12, 2, 1, 2, 3, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    for thread in threading.enumerate():
        if thread.name == THREAD_NAME:
            thread.join(WAIT)
    alive = [t for t in threading.enumerate() if t.name == THREAD_NAME and t.is_alive()]
    assert alive == []


def _agent_cfg(**kw: Any) -> AgentConfig:
    kw.setdefault("provider", "openai-compat")
    kw.setdefault("model", "fake-model")
    kw.setdefault("base_url", FAKE_URL)
    kw.setdefault("api_key_env", ENV_NAME)
    return AgentConfig(**kw)


def _secrets(agent_cfg: AgentConfig) -> List[str]:
    return agent_app.agent_secrets(agent_cfg, {ENV_NAME: FAKE_KEY})


def _make(
    provider: Optional[Provider] = None,
    *,
    agent_cfg: Optional[AgentConfig] = None,
    skills: Optional[SkillLibrary] = None,
    **kw: Any,
) -> ChatController:
    agent_cfg = agent_cfg if agent_cfg is not None else _agent_cfg()
    cfg = Config(platform="rhosp", agent=agent_cfg)
    kw.setdefault("now", lambda: NOW)
    return ChatController(
        provider if provider is not None else Scripted([]),
        skills,
        agent_cfg,
        cfg,
        _secrets(agent_cfg),
        **kw,
    )


def _texts(c: ChatController) -> List[str]:
    return [text for _, text in c.lines()]


def _ask(c: ChatController, text: str) -> None:
    assert c.submit(text) == RESULT_STARTED
    assert c.wait(WAIT)
    assert not c.busy


def _assert_clean(c: ChatController) -> None:
    for style, text in c.lines():
        assert isinstance(style, str) and isinstance(text, str)
        for leak in LEAKS:
            assert leak not in text, (leak, text)
        assert not re.search(r"[\x00-\x1f\x7f-\x9f]", text), repr(text)


class Blocking(Provider):
    """First step: one delta, then block until ``release``; then more deltas."""

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls: List[Tuple[Message, ...]] = []

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        self.calls.append(tuple(messages))
        yield TextDelta("partial line\n")
        self.started.set()
        self.release.wait(WAIT)
        yield TextDelta("after release\n")


def _blocked(c: ChatController, provider: Blocking, question: str = "q1") -> None:
    assert c.submit(question) == RESULT_STARTED
    assert provider.started.wait(WAIT)
    assert c.busy


# --------------------------------------------------------------------------
# construction and plain input
# --------------------------------------------------------------------------


def test_idle_state() -> None:
    c = _make()
    assert not c.busy
    assert c.lines() == []
    assert c.cancel() is False
    assert c.wait(0) is True
    assert c.toggle_last_tool() is None


@pytest.mark.parametrize("bad", ["one-secret", [1], 5])
def test_secrets_must_be_strings(bad: Any) -> None:
    cfg = _agent_cfg()
    with pytest.raises(TypeError):
        ChatController(Scripted([]), None, cfg, Config(agent=cfg), bad)


def test_on_change_must_be_callable() -> None:
    with pytest.raises(TypeError):
        _make(on_change="no")


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_input_ignored(blank: str) -> None:
    provider = Scripted([])
    c = _make(provider)
    assert c.submit(blank) == RESULT_IGNORED
    assert c.lines() == []
    assert provider.calls == []


@pytest.mark.parametrize("line", ["/exit", "/quit", "  /exit  "])
def test_exit_commands(line: str) -> None:
    c = _make()
    assert c.submit(line) == RESULT_EXIT
    assert c.lines() == []


def test_help_lines_as_notes() -> None:
    c = _make()
    assert c.submit("/help") == RESULT_HANDLED
    # One note per help line, each through display_line (spaces collapsed).
    # The shared CHAT_HELP (unchanged), then the one /copy line of the TUI.
    help_lines = agent_app.CHAT_HELP + (COPY_HELP,)
    expected = [("class:note", agent_app.display_line(line)) for line in help_lines]
    assert c.lines() == expected


# /model: see the "/model" section below.


@pytest.mark.parametrize("line", ["/HELP", "/exit now", "/modelx", "/", "//", "/export\tx"])
def test_unknown_command_not_echoed(line: str) -> None:
    c = _make()
    assert c.submit(line) == RESULT_HANDLED
    assert _texts(c) == [agent_app.UNKNOWN_COMMAND]


@pytest.mark.parametrize(
    "question", ["x" * (cli.MAX_QUESTION_LEN + 1), "bad \udcff surrogate hunter2"]
)
def test_invalid_question_static_note(question: str) -> None:
    provider = Scripted([])
    c = _make(provider)
    assert c.submit(question) == RESULT_HANDLED
    problem = cli.question_problem(question.strip())
    assert problem is not None
    assert _texts(c) == [QUESTION_REFUSED.format(problem=problem)]
    assert provider.calls == []
    assert not c.busy


def test_conversation_too_long_without_provider_call(monkeypatch) -> None:
    provider = Scripted([[TextDelta("one")]])
    c = _make(provider)
    _ask(c, "first")
    monkeypatch.setattr(agent_app, "MAX_CHAT_MESSAGES", 3)
    assert c.submit("second") == RESULT_HANDLED
    assert _texts(c)[-1] == agent_app.CONVERSATION_TOO_LONG
    assert len(provider.calls) == 1
    assert not c.busy


# --------------------------------------------------------------------------
# turns and history
# --------------------------------------------------------------------------


def test_turn_runs_in_named_daemon_thread() -> None:
    seen: List[threading.Thread] = []

    def fake_run_turn(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        seen.append(threading.current_thread())
        assert isinstance(kw["cancel"], threading.Event)
        return TurnResult(
            messages=tuple(messages), text="", stop_reason=STOP_DONE, steps=1, usage=Usage()
        )

    c = _make(run_turn=fake_run_turn)
    _ask(c, "q")
    assert [t.name for t in seen] == [THREAD_NAME]
    assert seen[0].daemon
    assert seen[0] is not threading.current_thread()


def test_run_turn_arguments() -> None:
    calls: List[Tuple[Any, Any, dict]] = []
    skills = SkillLibrary(SKILLS_DIR)

    def fake_run_turn(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        calls.append((provider, messages, kw))
        return TurnResult(
            messages=tuple(messages), text="", stop_reason=STOP_DONE, steps=1, usage=Usage()
        )

    provider = Scripted([])

    def clock() -> float:
        return 1.0

    agent_cfg = _agent_cfg(max_steps=7, timeout_s=42.0)
    c = _make(provider, agent_cfg=agent_cfg, skills=skills, clock=clock, run_turn=fake_run_turn)
    _ask(c, "  what is up?  ")
    (got_provider, messages, kw) = calls[0]
    assert got_provider is provider
    assert [(m.role, m.content) for m in messages] == [
        (ROLE_SYSTEM, SYSTEM_PROMPT),
        (ROLE_USER, "what is up?"),
    ]
    assert set(kw) == {"max_steps", "timeout_s", "clock", "cancel", "on_event", "skills"}
    assert kw["max_steps"] == 7 and kw["timeout_s"] == 42.0
    assert kw["clock"] is clock and kw["skills"] is skills
    assert callable(kw["on_event"])


def test_default_run_turn_resolved_at_call_time(monkeypatch) -> None:
    used: List[str] = []
    real = loop.run_turn

    def spy(*args: Any, **kw: Any) -> TurnResult:
        used.append("spy")
        return real(*args, **kw)

    c = _make(Scripted([[TextDelta("hello")]]))
    monkeypatch.setattr(loop, "run_turn", spy)
    _ask(c, "q")
    assert used == ["spy"]
    assert _texts(c) == ["q", "hello"]


def test_live_lines_then_final_answer() -> None:
    provider = Blocking()
    c = _make(provider)
    _blocked(c, provider)
    assert _texts(c) == ["q1", "partial line"]
    provider.release.set()
    assert c.wait(WAIT)
    assert _texts(c) == ["q1", "partial line", "after release"]


def test_second_turn_carries_history() -> None:
    provider = Scripted([[TextDelta("first answer")], [TextDelta("second answer")]])
    c = _make(provider)
    _ask(c, "first")
    _ask(c, "second")
    roles = [(m.role, m.content) for m in provider.calls[1]]
    assert roles == [
        (ROLE_SYSTEM, SYSTEM_PROMPT),
        (ROLE_USER, "first"),
        (ROLE_ASSISTANT, "first answer"),
        (ROLE_USER, "second"),
    ]
    assert _texts(c) == ["first", "first answer", "second", "second answer"]


@pytest.mark.parametrize("reason", [STOP_MAX_STEPS, STOP_TIMEOUT, STOP_ERROR])
def test_stopped_turn_keeps_its_messages(reason: str) -> None:
    kept = (Message(role=ROLE_USER, content="kept"),)

    def fake_run_turn(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        if len(messages) > 2:
            return TurnResult(
                messages=tuple(messages), text="", stop_reason=STOP_DONE, steps=1, usage=Usage()
            )
        return TurnResult(messages=kept, text="", stop_reason=reason, steps=1, usage=Usage())

    seen: List[Any] = []

    def spy(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        seen.append(list(messages))
        return fake_run_turn(provider, messages, **kw)

    c = _make(run_turn=spy)
    _ask(c, "q1")
    assert _texts(c)[-1] == agent_app.TURN_STOPPED.format(reason=reason)
    _ask(c, "q2")
    assert [(m.role, m.content) for m in seen[1]] == [(ROLE_USER, "kept"), (ROLE_USER, "q2")]


def test_provider_error_shows_type_only_and_keeps_history() -> None:
    provider = Scripted([RuntimeError(f"boom {FAKE_KEY} password=hunter2"), [TextDelta("ok")]])
    c = _make(provider)
    _ask(c, "q1")
    assert _texts(c)[-1].startswith(agent_app.TURN_STOPPED.format(reason=STOP_ERROR))
    assert "RuntimeError" in _texts(c)[-1]
    _assert_clean(c)
    _ask(c, "q2")
    assert len(provider.calls[1]) == 3  # system, q1, q2 (no assistant text)


# --------------------------------------------------------------------------
# busy, cancel, exit
# --------------------------------------------------------------------------


def test_question_while_busy_is_refused() -> None:
    provider = Blocking()
    c = _make(provider)
    _blocked(c, provider)
    before = [t for t in threading.enumerate() if t.name == THREAD_NAME]
    assert c.submit("another question") == RESULT_BUSY
    after = [t for t in threading.enumerate() if t.name == THREAD_NAME]
    assert before == after and len(after) == 1
    assert BUSY_NOTE in _texts(c)
    assert "another question" not in _texts(c)
    provider.release.set()
    assert c.wait(WAIT)
    assert len(provider.calls) == 1


def test_cancel_stops_turn_and_keeps_history() -> None:
    provider = Blocking()
    c = _make(provider)
    _blocked(c, provider)
    assert c.cancel() is True
    provider.release.set()
    assert c.wait(WAIT)
    assert not c.busy
    texts = _texts(c)
    assert texts[-1] == TURN_CANCELLED
    assert agent_app.TURN_STOPPED.format(reason=STOP_CANCELLED) not in texts
    assert "after release" not in texts
    assert c.cancel() is False
    # The cancelled turn left no history: the next turn starts fresh.
    provider2 = Scripted([[TextDelta("fresh")]])
    c._provider = provider2  # noqa: SLF001 - swap the fake for the next turn
    _ask(c, "q2")
    assert [(m.role, m.content) for m in provider2.calls[0]] == [
        (ROLE_SYSTEM, SYSTEM_PROMPT),
        (ROLE_USER, "q2"),
    ]


def test_exit_while_busy_cancels_first() -> None:
    provider = Blocking()
    c = _make(provider)
    _blocked(c, provider)
    assert c.submit("/exit") == RESULT_EXIT
    provider.release.set()
    assert c.wait(WAIT)
    assert _texts(c)[-1] == TURN_CANCELLED


def test_clear_while_busy_does_not_clear() -> None:
    provider = Blocking()
    c = _make(provider)
    _blocked(c, provider)
    assert c.submit("/clear") == RESULT_BUSY
    assert _texts(c)[:2] == ["q1", "partial line"]
    assert BUSY_NOTE in _texts(c)
    provider.release.set()
    assert c.wait(WAIT)


def test_help_and_export_allowed_while_busy(tmp_path: Path) -> None:
    provider = Blocking()
    c = _make(provider)
    _blocked(c, provider)
    assert c.submit("/help") == RESULT_HANDLED
    assert c.submit(f"/export {tmp_path}/x.md") == RESULT_HANDLED
    assert agent_app.NOTHING_TO_EXPORT in _texts(c)
    assert not (tmp_path / "x.md").exists()
    provider.release.set()
    assert c.wait(WAIT)


def test_clear_drops_history_and_view() -> None:
    provider = Scripted([[TextDelta("a1")], [TextDelta("a2")]])
    c = _make(provider)
    _ask(c, "q1")
    assert c.submit("/clear") == RESULT_HANDLED
    assert _texts(c) == [agent_app.CONVERSATION_CLEARED]
    _ask(c, "q2")
    assert [(m.role, m.content) for m in provider.calls[1]] == [
        (ROLE_SYSTEM, SYSTEM_PROMPT),
        (ROLE_USER, "q2"),
    ]


# --------------------------------------------------------------------------
# failures inside the thread
# --------------------------------------------------------------------------


@pytest.mark.parametrize("exc", [TypeError, ValueError])
def test_turn_not_started_static_note(exc: type) -> None:
    def fake_run_turn(*args: Any, **kw: Any) -> TurnResult:
        raise exc(f"bad {FAKE_KEY} password=hunter2")

    c = _make(run_turn=fake_run_turn)
    _ask(c, "q")
    assert _texts(c) == ["q", agent_app.TURN_NOT_STARTED.format(name=exc.__name__)]
    _assert_clean(c)


def test_unexpected_exception_static_note_and_history_unchanged() -> None:
    seen: List[int] = []

    def fake_run_turn(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        seen.append(len(messages))
        kw["on_event"](TextDelta("some text\n"))
        raise RuntimeError(f"Traceback {FAKE_URL} password=hunter2")

    c = _make(run_turn=fake_run_turn)
    _ask(c, "q1")
    assert _texts(c) == ["q1", "some text", TURN_FAILED.format(name="RuntimeError")]
    _assert_clean(c)
    assert "Traceback" not in " ".join(_texts(c))
    _ask(c, "q2")
    assert seen == [2, 2]


def test_non_result_from_run_turn_closes_turn() -> None:
    c = _make(run_turn=lambda *a, **kw: "not a result")
    _ask(c, "q")
    assert _texts(c) == ["q", TURN_FAILED.format(name="str")]


def test_wrong_provider_type_ends_turn_cleanly() -> None:
    c = _make(provider=object())  # type: ignore[arg-type]
    _ask(c, "q")
    assert _texts(c) == ["q", agent_app.TURN_NOT_STARTED.format(name="TypeError")]


# --------------------------------------------------------------------------
# on_change and tool toggling
# --------------------------------------------------------------------------


def test_on_change_called_and_errors_swallowed() -> None:
    calls: List[str] = []

    def on_change() -> None:
        calls.append(threading.current_thread().name)
        raise RuntimeError("redraw broke")

    c = _make(Scripted([[TextDelta("line one\n"), TextDelta("line two")]]), on_change=on_change)
    _ask(c, "q")
    assert _texts(c) == ["q", "line one", "line two"]
    assert THREAD_NAME in calls
    count = len(calls)
    c.submit("/help")
    assert len(calls) == count + 1


def test_on_change_not_called_under_lock() -> None:
    c: Optional[ChatController] = None
    snapshots: List[int] = []

    def on_change() -> None:
        assert c is not None
        snapshots.append(len(c.lines()))  # would deadlock if the lock were held

    c = _make(Scripted([[TextDelta("x")]]), on_change=on_change)
    _ask(c, "q")
    c.submit("/help")
    assert snapshots


def test_toggle_last_tool() -> None:
    call = ToolCall(id="t1", name="ostack", arguments={"argv": ["detect"]})
    provider = Scripted([[call], [TextDelta("done")]])

    def runner(argv: Any) -> ToolResult:
        return ToolResult(0, "platform: rhosp\n")

    c = _make(provider, run_turn=functools.partial(loop.run_turn, tool_runner=runner))
    _ask(c, "q")
    assert "platform: rhosp" not in _texts(c)
    assert c.toggle_last_tool() is True
    assert "platform: rhosp" in _texts(c)
    assert c.toggle_last_tool() is False


def test_tool_duration_uses_the_controller_clock() -> None:
    call = ToolCall(id="t1", name="ostack", arguments={"argv": ["detect"]})
    provider = Scripted([[call], [TextDelta("done")]])
    now = [10.0]

    def clock() -> float:
        return now[0]

    def runner(argv: Any) -> ToolResult:
        now[0] += 2.15
        return ToolResult(0, "platform: rhosp\n")

    c = _make(provider, clock=clock, run_turn=functools.partial(loop.run_turn, tool_runner=runner))
    _ask(c, "q")
    assert "> ostack detect  2.1s  exit 0, 1 lines" in _texts(c)


# --------------------------------------------------------------------------
# redaction (screen and export)
# --------------------------------------------------------------------------


def _leaky_controller() -> ChatController:
    call = ToolCall(
        id="t1",
        name="ostack",
        arguments={"argv": ["info", "server", FAKE_KEY, "password=hunter2"]},
    )
    provider = Scripted(
        [
            [TextDelta(f"checking {FAKE_URL} now\n"), call],
            [TextDelta(f"key {FAKE_KEY}\npassword=hunter2\nurl {FAKE_URL}/chat\n")],
            RuntimeError(f"fail {FAKE_KEY} password=hunter2"),
        ]
    )

    def runner(argv: Any) -> ToolResult:
        return ToolResult(1, f"out {FAKE_KEY}\npassword=hunter2\n{FAKE_URL}\n")

    return _make(provider, run_turn=functools.partial(loop.run_turn, tool_runner=runner))


def test_no_secret_on_screen() -> None:
    c = _leaky_controller()
    _ask(c, "q1")
    _ask(c, "q2")
    c.toggle_last_tool()
    texts = _texts(c)
    assert texts[1] == "checking *** now"
    assert texts[2].startswith("> ostack info server ")
    assert "***" in texts[2]
    assert any("RuntimeError" in t for t in texts)
    _assert_clean(c)


def test_export_redacted_mode_0600_path_not_echoed(tmp_path: Path) -> None:
    c = _leaky_controller()
    _ask(c, "q1")
    _ask(c, "q2")
    target = tmp_path / "secret-name-out.md"
    assert c.submit(f"/export {target}") == RESULT_HANDLED
    text = target.read_text(encoding="utf-8")
    for leak in LEAKS:
        assert leak not in text, leak
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    notes = _texts(c)
    assert notes[-1].startswith("ostack-agent: transcript exported (")
    assert all("secret-name-out" not in line for line in notes)
    _assert_clean(c)


def test_export_refuses_existing_file(tmp_path: Path) -> None:
    c = _make(Scripted([[TextDelta("a")]]))
    _ask(c, "q")
    target = tmp_path / "exists.md"
    target.write_text("old", encoding="utf-8")
    assert c.submit(f"/export {target}") == RESULT_HANDLED
    assert target.read_text(encoding="utf-8") == "old"
    assert _texts(c)[-1].startswith("ostack-agent: export: ")
    assert "exists.md" not in _texts(c)[-1]


def test_export_default_name_in_cwd(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    c = _make(Scripted([[TextDelta("a")]]))
    _ask(c, "q")
    assert c.submit("/export") == RESULT_HANDLED
    assert (tmp_path / "ostack-agent-20261202T010203Z.md").is_file()
    assert _texts(c)[-1] == agent_app.EXPORTED.format(count=2)


def test_export_bad_path_and_nothing_to_export(tmp_path: Path) -> None:
    c = _make(Scripted([[TextDelta("a")]]))
    c.submit("/export")
    assert _texts(c) == [agent_app.NOTHING_TO_EXPORT]
    _ask(c, "q")
    c.submit("/export bad\x07name.md")
    assert _texts(c)[-1] == agent_app.EXPORT_BAD_PATH


# --------------------------------------------------------------------------
# /model
# --------------------------------------------------------------------------

MODELS = ("big", "small-model")


class ModelProviders:
    """``model_provider``: records the names, returns a new provider each time."""

    def __init__(self, raises: Optional[BaseException] = None) -> None:
        self.raises = raises
        self.names: List[str] = []
        self.made: List[Provider] = []

    def __call__(self, name: str) -> Provider:
        self.names.append(name)
        if self.raises is not None:
            raise self.raises
        provider = Scripted([[TextDelta(f"from {name}")] for _ in range(4)])
        self.made.append(provider)
        return provider


class RecordingRunTurn:
    """Fake ``run_turn``: records the provider and messages of every turn."""

    def __init__(self, gate: Optional[threading.Event] = None) -> None:
        self.gate = gate
        self.started = threading.Event()
        self.providers: List[Any] = []
        self.messages: List[Tuple[Message, ...]] = []

    def __call__(self, provider: Any, messages: Any, **kw: Any) -> TurnResult:
        self.providers.append(provider)
        self.messages.append(tuple(messages))
        self.started.set()
        if self.gate is not None:
            self.gate.wait(WAIT)
        answer = Message(role=ROLE_ASSISTANT, content=f"answer {len(self.providers)}")
        return TurnResult(
            messages=tuple(messages) + (answer,),
            text=answer.content,
            stop_reason=STOP_DONE,
            steps=1,
            usage=Usage(),
        )


def _model_cfg(**kw: Any) -> AgentConfig:
    kw.setdefault("models", MODELS)
    return _agent_cfg(**kw)


def _line_chat_lines(
    agent_cfg: AgentConfig, name: str, model_provider: Any, allowed: Any = None
) -> List[str]:
    """The stderr lines of the line-based chat for ``/model [name]``."""
    lines: List[str] = []
    console = agent_app.Console(lines.append, lines.append, _secrets(agent_cfg))
    agent_app.model_command(console, agent_cfg, name, model_provider, allowed)
    return lines


@pytest.mark.parametrize("line", ["/model", "  /model   "])
def test_model_lists_like_line_chat(line: str) -> None:
    agent_cfg = _model_cfg()
    factory = ModelProviders()
    c = _make(agent_cfg=agent_cfg, model_provider=factory)
    assert c.submit(line) == RESULT_HANDLED
    expected = _line_chat_lines(agent_cfg, "", None)
    assert expected == ["model: fake-model", "available: fake-model, big, small-model"]
    assert c.lines() == [("class:note", text) for text in expected]
    assert factory.names == [] and not c.busy and c.model == "fake-model"


def test_model_list_is_cleaned_and_redacted() -> None:
    agent_cfg = _model_cfg(model=f"m-{FAKE_KEY}\x1b[31m", models=("x\ny", "password=hunter2"))
    c = _make(agent_cfg=agent_cfg)
    assert c.submit("/model") == RESULT_HANDLED
    assert len(c.lines()) == 2
    _assert_clean(c)
    assert _texts(c) == _line_chat_lines(agent_cfg, "", None)


def test_model_list_allowed_while_busy() -> None:
    provider = Blocking()
    factory = ModelProviders()
    c = _make(provider, agent_cfg=_model_cfg(), model_provider=factory)
    _blocked(c, provider)
    assert c.submit("/model") == RESULT_HANDLED
    assert _texts(c)[-2:] == ["model: fake-model", "available: fake-model, big, small-model"]
    provider.release.set()
    assert c.wait(WAIT)
    assert factory.names == []


def test_model_switch_uses_new_provider_and_keeps_history(tmp_path: Path) -> None:
    first = Scripted([])
    factory = ModelProviders()
    run_turn = RecordingRunTurn()
    c = _make(first, agent_cfg=_model_cfg(), model_provider=factory, run_turn=run_turn)
    _ask(c, "q1")
    assert c.submit("/model big") == RESULT_HANDLED
    assert factory.names == ["big"]
    assert _texts(c)[-1] == agent_app.MODEL_SET.format(model="big")
    assert _texts(c)[-1] == "ostack-agent: model set to big"
    assert c.model == "big"
    _ask(c, "q2")
    assert run_turn.providers == [first, factory.made[0]]
    # The history is kept: the second turn continues the first one.
    contents = [(m.role, m.content) for m in run_turn.messages[1]]
    assert contents[1:] == [(ROLE_USER, "q1"), (ROLE_ASSISTANT, "answer 1"), (ROLE_USER, "q2")]
    target = tmp_path / "out.md"
    assert c.submit(f"/export {target}") == RESULT_HANDLED
    text = target.read_text(encoding="utf-8")
    assert "- model: big" in text and "fake-model" not in text


def test_model_switch_then_list_shows_new_model() -> None:
    agent_cfg = _model_cfg()
    c = _make(agent_cfg=agent_cfg, model_provider=ModelProviders())
    assert c.submit("/model small-model") == RESULT_HANDLED
    assert c.submit("/model") == RESULT_HANDLED
    # Same lines as the line-based chat after the same switch: the active
    # model changes, the allowlist stays the one of the start.
    switched = dataclasses.replace(agent_cfg, model="small-model")
    expected = _line_chat_lines(switched, "", None, agent_cfg.available_models())
    assert _texts(c)[-2:] == expected
    assert expected == ["model: small-model", "available: fake-model, big, small-model"]


@pytest.mark.parametrize("name", ["BIG", "Big", "bi g", "big x", "nope", "fake", "big;rm"])
def test_unknown_model_static_never_echoed(name: str) -> None:
    factory = ModelProviders()
    run_turn = RecordingRunTurn()
    first = Scripted([])
    c = _make(first, agent_cfg=_model_cfg(), model_provider=factory, run_turn=run_turn)
    assert c.submit(f"/model {name}") == RESULT_HANDLED
    assert _texts(c) == [agent_app.UNKNOWN_MODEL]
    assert agent_app.UNKNOWN_MODEL == "ostack-agent: unknown model (type /model to list)"
    assert all(name not in text for text in _texts(c))
    assert factory.names == [] and c.model == "fake-model"
    _ask(c, "q")
    assert run_turn.providers == [first]


def test_model_without_model_provider_is_unknown() -> None:
    c = _make(agent_cfg=_model_cfg())
    assert c.submit("/model big") == RESULT_HANDLED
    assert _texts(c) == [agent_app.UNKNOWN_MODEL]
    assert c.model == "fake-model"


@pytest.mark.parametrize(
    "exc",
    [
        ProviderError(f"openai-compat: environment variable {ENV_NAME} is not set"),
        ConfigError("agent.model must be a string"),
        ValueError("bad value"),
        TypeError("bad type"),
    ],
)
def test_model_factory_failure_static_note_model_kept(exc: BaseException) -> None:
    agent_cfg = _model_cfg()
    factory = ModelProviders(raises=exc)
    first = Scripted([])
    run_turn = RecordingRunTurn()
    c = _make(first, agent_cfg=agent_cfg, model_provider=factory, run_turn=run_turn)
    assert c.submit("/model big") == RESULT_HANDLED
    expected = _line_chat_lines(agent_cfg, "big", ModelProviders(raises=exc))
    assert len(expected) == 1 and _texts(c) == expected
    assert _texts(c)[0].startswith("ostack-agent: ")
    assert agent_app.MODEL_SET.format(model="big") not in _texts(c)
    assert factory.names == ["big"] and c.model == "fake-model"
    _ask(c, "q")
    assert run_turn.providers == [first]


def test_model_factory_failure_shows_no_secret() -> None:
    agent_cfg = _model_cfg()
    factory = ModelProviders(raises=ProviderError(f"failed {FAKE_KEY} at {FAKE_URL}"))
    c = _make(agent_cfg=agent_cfg, model_provider=factory)
    assert c.submit("/model big") == RESULT_HANDLED
    assert len(c.lines()) == 1
    _assert_clean(c)


def test_model_switch_while_busy_refused() -> None:
    gate = threading.Event()
    run_turn = RecordingRunTurn(gate)
    factory = ModelProviders()
    first = Scripted([])
    c = _make(first, agent_cfg=_model_cfg(), model_provider=factory, run_turn=run_turn)
    assert c.submit("q1") == RESULT_STARTED
    assert run_turn.started.wait(WAIT)
    assert c.submit("/model big") == RESULT_BUSY
    assert _texts(c)[-1] == BUSY_NOTE
    assert factory.names == [] and c.model == "fake-model"
    gate.set()
    assert c.wait(WAIT)
    _ask(c, "q2")
    assert run_turn.providers == [first, first]


def test_switch_does_not_change_the_running_turn() -> None:
    """A switch right after a turn ends never reaches a turn already started."""
    gate = threading.Event()
    run_turn = RecordingRunTurn(gate)
    factory = ModelProviders()
    first = Scripted([])
    c = _make(first, agent_cfg=_model_cfg(max_steps=3), model_provider=factory, run_turn=run_turn)
    assert c.submit("q1") == RESULT_STARTED
    assert run_turn.started.wait(WAIT)
    gate.set()
    assert c.wait(WAIT)
    assert c.submit("/model big") == RESULT_HANDLED
    _ask(c, "q2")
    assert run_turn.providers == [first, factory.made[0]]


# /model: the allowlist is fixed for the session (4d-3)

ABC = dict(model="A", models=("B", "C"))


def test_model_allowlist_kept_across_switches(tmp_path: Path) -> None:
    factory = ModelProviders()
    run_turn = RecordingRunTurn()
    first = Scripted([])
    c = _make(first, agent_cfg=_model_cfg(**ABC), model_provider=factory, run_turn=run_turn)
    _ask(c, "q1")
    assert c.submit("/model B") == RESULT_HANDLED
    assert c.model == "B"
    assert c.submit("/model") == RESULT_HANDLED
    assert _texts(c)[-2:] == ["model: B", "available: A, B, C"]
    _ask(c, "q2")
    count = len(run_turn.messages[-1])
    # Back to the first model: a new provider from the same factory.
    assert c.submit("/model A") == RESULT_HANDLED
    assert _texts(c)[-1] == agent_app.MODEL_SET.format(model="A")
    assert c.model == "A"
    assert c.submit("/model C") == RESULT_HANDLED
    assert c.model == "C"
    assert c.submit("/model A") == RESULT_HANDLED
    assert factory.names == ["B", "A", "C", "A"]
    assert c.submit("/model") == RESULT_HANDLED
    assert _texts(c)[-2:] == ["model: A", "available: A, B, C"]
    for name in ("D", "a", "A B", "fake-model"):
        assert c.submit(f"/model {name}") == RESULT_HANDLED
        assert _texts(c)[-1] == agent_app.UNKNOWN_MODEL
        assert c.model == "A"
    assert factory.names == ["B", "A", "C", "A"]
    _ask(c, "q3")
    # The history is kept across every switch; the last provider is used.
    assert run_turn.providers == [first, factory.made[0], factory.made[3]]
    assert len(run_turn.messages[-1]) == count + 2
    target = tmp_path / "out.md"
    assert c.submit(f"/export {target}") == RESULT_HANDLED
    text = target.read_text(encoding="utf-8")
    assert "- model: A" in text and "- model: B" not in text


def test_model_allowlist_kept_after_factory_failure() -> None:
    class FailOnce(ModelProviders):
        def __call__(self, name: str) -> Provider:
            if name == "C":
                self.names.append(name)
                raise ProviderError("openai-compat: environment variable X is not set")
            return super().__call__(name)

    factory = FailOnce()
    c = _make(agent_cfg=_model_cfg(**ABC), model_provider=factory)
    assert c.submit("/model B") == RESULT_HANDLED
    assert c.submit("/model C") == RESULT_HANDLED
    assert _texts(c)[-1].startswith("ostack-agent: ")
    assert c.model == "B"
    assert c.submit("/model") == RESULT_HANDLED
    assert _texts(c)[-2:] == ["model: B", "available: A, B, C"]
    assert c.submit("/model A") == RESULT_HANDLED
    assert c.model == "A"


def test_model_factory_runs_outside_the_lock() -> None:
    seen: List[bool] = []
    holder: List[ChatController] = []

    def factory(name: str) -> Provider:
        lock = holder[0]._lock
        free = lock.acquire(blocking=False)
        if free:
            lock.release()
        seen.append(free)
        return Scripted([])

    c = _make(agent_cfg=_model_cfg(**ABC), model_provider=factory)
    holder.append(c)
    assert c.submit("/model B") == RESULT_HANDLED
    assert seen == [True]
    assert c.model == "B"


def test_model_switch_dropped_when_turn_started_during_factory() -> None:
    gate = threading.Event()
    run_turn = RecordingRunTurn(gate)
    first = Scripted([])
    built: List[Provider] = []
    holder: List[ChatController] = []
    results: List[str] = []

    def factory(name: str) -> Provider:
        # A question arrives while the provider is built.
        results.append(holder[0].submit("q1"))
        provider = Scripted([])
        built.append(provider)
        return provider

    c = _make(first, agent_cfg=_model_cfg(**ABC), model_provider=factory, run_turn=run_turn)
    holder.append(c)
    assert c.submit("/model B") == RESULT_BUSY
    assert results == [RESULT_STARTED]
    assert _texts(c)[-1] == BUSY_NOTE
    assert agent_app.MODEL_SET.format(model="B") not in _texts(c)
    assert c.model == "A" and len(built) == 1
    gate.set()
    assert c.wait(WAIT)
    _ask(c, "q2")
    assert run_turn.providers == [first, first]


def test_model_switch_dropped_when_turn_started_and_ended_during_factory() -> None:
    run_turn = RecordingRunTurn()
    first = Scripted([])
    holder: List[ChatController] = []

    def factory(name: str) -> Provider:
        _ask(holder[0], "q1")  # a whole turn while the provider is built
        return Scripted([])

    c = _make(first, agent_cfg=_model_cfg(**ABC), model_provider=factory, run_turn=run_turn)
    holder.append(c)
    assert c.submit("/model B") == RESULT_BUSY
    assert _texts(c)[-1] == BUSY_NOTE
    assert c.model == "A"
    _ask(c, "q2")
    assert run_turn.providers == [first, first]


# --------------------------------------------------------------------------
# isolation
# --------------------------------------------------------------------------

_FORBIDDEN = ("prompt_toolkit", "subprocess", "socket", "claude_runner")


def test_controller_imports_no_ui_process_or_network_module() -> None:
    path = PKG / "tui" / "controller.py"
    names = _imported_modules(path)
    assert names, "no imports found"
    for name in names:
        for word in _FORBIDDEN:
            assert word not in name, name
    text = path.read_text(encoding="utf-8")
    for word in _FORBIDDEN:
        assert word not in text, word


def test_controller_module_constants() -> None:
    assert controller_mod.THREAD_NAME == "ostack-agent-turn"
    assert {
        RESULT_IGNORED,
        RESULT_EXIT,
        RESULT_STARTED,
        RESULT_HANDLED,
        RESULT_BUSY,
    } == {"ignored", "exit", "started", "handled", "busy"}


def test_thread_start_failure_closes_turn(monkeypatch) -> None:
    class NoThread(threading.Thread):
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    provider = Scripted([[TextDelta("never")]])
    c = _make(provider)
    monkeypatch.setattr(controller_mod.threading, "Thread", NoThread)
    assert c.submit("q") == RESULT_HANDLED
    monkeypatch.undo()
    assert not c.busy
    assert _texts(c) == ["q", agent_app.TURN_NOT_STARTED.format(name="RuntimeError")]
    assert provider.calls == []
    _ask(c, "q2")
    assert _texts(c)[-1] == "never"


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


def _turn_fake(
    stop: str = STOP_DONE, usage: Optional[Usage] = None, raises: Optional[BaseException] = None
) -> Any:
    def fake(provider: Any, messages: Any, **kw: Any) -> Any:
        kw["on_event"](TextDelta("hi\n"))
        if raises is not None:
            raise raises
        return TurnResult(
            messages=tuple(messages),
            text="hi",
            stop_reason=stop,
            steps=1,
            usage=usage if usage is not None else Usage(),
        )

    return fake


def test_last_turn_none_before_any_turn() -> None:
    assert _make().last_turn is None


@pytest.mark.parametrize("stop", [STOP_DONE, STOP_MAX_STEPS, STOP_TIMEOUT, STOP_ERROR])
def test_last_turn_after_finished_turn(stop: str) -> None:
    usage = Usage(input_tokens=1234, output_tokens=567)
    c = _make(clock=SeqClock(10.0, 22.5), run_turn=_turn_fake(stop, usage))
    _ask(c, "q")
    last = c.last_turn
    assert isinstance(last, LastTurn)
    assert last.seconds == pytest.approx(12.5)
    assert last.usage == usage


def test_last_turn_is_immutable() -> None:
    c = _make(clock=SeqClock(1.0, 2.0), run_turn=_turn_fake(usage=Usage(1, 2)))
    _ask(c, "q")
    last = c.last_turn
    with pytest.raises(dataclasses.FrozenInstanceError):
        last.seconds = 99.0  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        last.usage.input_tokens = 99  # type: ignore[misc]
    assert c.last_turn == last


def test_last_turn_usage_not_a_usage_is_normalized() -> None:
    def fake(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        return TurnResult(
            messages=tuple(messages), text="", stop_reason=STOP_DONE, steps=1, usage=[1, 2]
        )  # type: ignore[arg-type]

    c = _make(clock=SeqClock(1.0, 2.0), run_turn=fake)
    _ask(c, "q")
    assert c.last_turn == LastTurn(seconds=1.0, usage=Usage())


def _blocking_turn(started: threading.Event) -> Any:
    def fake(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        kw["on_event"](TextDelta("x\n"))
        started.set()
        kw["cancel"].wait(WAIT)
        return TurnResult(
            messages=tuple(messages),
            text="",
            stop_reason=STOP_CANCELLED,
            steps=1,
            usage=Usage(5, 5),
        )

    return fake


def test_last_turn_unchanged_by_cancelled_failed_or_refused_turns() -> None:
    first = _turn_fake(usage=Usage(3, 4))
    started = threading.Event()
    turns = [
        first,
        _blocking_turn(started),
        _turn_fake(raises=RuntimeError("boom")),
        _turn_fake(raises=ValueError("bad")),
        lambda provider, messages, **kw: "not a result",
    ]

    def run_turn(provider: Any, messages: Any, **kw: Any) -> Any:
        return turns.pop(0)(provider, messages, **kw)

    c = _make(clock=SeqClock(0.0, 2.0, 100.0, 500.0), run_turn=run_turn)
    _ask(c, "q1")
    expected = LastTurn(seconds=2.0, usage=Usage(3, 4))
    assert c.last_turn == expected
    # Cancelled.
    assert c.submit("q2") == RESULT_STARTED
    assert started.wait(WAIT)
    assert c.cancel()
    assert c.wait(WAIT)
    assert c.last_turn == expected
    # Failed: an exception after an event, a ValueError, a result that is not a TurnResult.
    for question in ("q3", "q4", "q5"):
        _ask(c, question)
        assert c.last_turn == expected
    # Refused before it starts: no turn thread at all.
    assert c.submit("x" * 100_000) == RESULT_HANDLED
    assert c.last_turn == expected


@pytest.mark.parametrize(
    "clock",
    [
        SeqClock(10.0, 5.0),  # went backwards
        SeqClock(10.0, RuntimeError("clock")),  # raises at the end
        SeqClock(RuntimeError("clock"), 5.0),  # raises at the start
        SeqClock(10.0, float("nan")),
        SeqClock(-1e308, 1e308),  # difference overflows to inf
        SeqClock(1.0, "late"),
        SeqClock(1.0, True),
    ],
)
def test_last_turn_bad_clock_gives_no_duration(clock: Any) -> None:
    c = _make(clock=clock, run_turn=_turn_fake(usage=Usage(1, 1)))
    _ask(c, "q")
    assert c.last_turn == LastTurn(seconds=None, usage=Usage(1, 1))


def test_turn_duration_helper() -> None:
    assert controller_mod.turn_duration(lambda: 5.0, 2.0) == 3.0
    assert controller_mod.turn_duration(lambda: 5.0, None) is None
    assert controller_mod.turn_duration(lambda: 1.0, 2.0) is None
    assert controller_mod.turn_duration(lambda: 1e308, -1e308) is None


def test_clear_resets_last_turn() -> None:
    c = _make(clock=SeqClock(1.0, 2.0), run_turn=_turn_fake(usage=Usage(1, 1)))
    _ask(c, "q")
    assert c.last_turn is not None
    assert c.submit("/clear") == RESULT_HANDLED
    assert c.last_turn is None


def test_clear_while_busy_keeps_last_turn() -> None:
    started = threading.Event()
    turns = [_turn_fake(usage=Usage(1, 1)), _blocking_turn(started)]

    def run_turn(provider: Any, messages: Any, **kw: Any) -> Any:
        return turns.pop(0)(provider, messages, **kw)

    c = _make(clock=SeqClock(1.0, 2.0), run_turn=run_turn)
    _ask(c, "q")
    before = c.last_turn
    assert c.submit("q2") == RESULT_STARTED
    assert started.wait(WAIT)
    assert c.submit("/clear") == RESULT_BUSY
    assert c.last_turn == before
    c.cancel()
    assert c.wait(WAIT)


def test_last_turn_reads_under_the_lock() -> None:
    c = _make()
    held = threading.Event()
    done = threading.Event()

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
