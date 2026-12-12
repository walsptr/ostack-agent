"""Tests of ``/copy`` in the full-screen chat (R4-c2).

The pure OSC 52 sequence (``ostack_agent.tui.clipboard``), the
``/copy [FILE.md]`` command of both controllers, the last answer text of
the view and the writer of ``tui/app.py`` with a fake output. No real
terminal, no process, no network. Every secret below is a fake value.
"""

import ast
import base64
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any, Callable, Iterator, List, Optional

import pytest

from ostack_agent import agent_app
from ostack_agent.agent.loop import STOP_CANCELLED, STOP_DONE, TurnResult
from ostack_agent.agent.provider import ROLE_ASSISTANT, Message, TextDelta, Usage
from ostack_agent.config import AgentConfig, Config
from ostack_agent.providers.claude_code import ResultInfo
from ostack_agent.tui import app as app_mod
from ostack_agent.tui import clipboard as clipboard_mod
from ostack_agent.tui.claude_controller import ClaudeChatController
from ostack_agent.tui.clipboard import MAX_COPY_BYTES, osc52_sequence
from ostack_agent.tui.controller import (
    COPIED_OSC52,
    COPY_HELP,
    COPY_NO_TERMINAL,
    COPY_TOO_LARGE,
    NOTHING_TO_COPY,
    RESULT_HANDLED,
    RESULT_STARTED,
    THREAD_NAME,
    ChatController,
    copy_answer,
)
from ostack_agent.tui.view import (
    CMD_COPY,
    CMD_UNKNOWN,
    ChatView,
    parse_command,
)
from tests.test_agent_app import Scripted
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
CLIPBOARD = ROOT / "src" / "ostack_agent" / "tui" / "clipboard.py"

FAKE_SECRET = "sk-copy-FAKEKEY-0123456789abcdef"  # noqa: S105  # fake
FAKE_URL = "https://llm.example.invalid/v1"
WAIT = 5.0
ANSWER = f"the answer\npassword=hunter2\nkey {FAKE_SECRET}\nnext line\n"
LEAKS = ("hunter2", FAKE_SECRET, "FAKEKEY")
BASE64_RE = re.compile(r"[A-Za-z0-9+/=]*")


@pytest.fixture(autouse=True)
def _no_turn_thread_left() -> Iterator[None]:
    yield
    for thread in threading.enumerate():
        if thread.name in (THREAD_NAME, "ostack-agent-claude-turn"):
            thread.join(WAIT)


def _payload(sequence: str) -> str:
    assert sequence.startswith("\x1b]52;c;") and sequence.endswith("\x07")
    return sequence[len("\x1b]52;c;") : -1]


def _decoded(sequence: str) -> str:
    return base64.b64decode(_payload(sequence), validate=True).decode("utf-8")


class Recorder:
    """A clipboard writer that records each sequence (or raises)."""

    def __init__(self, raises: Optional[BaseException] = None) -> None:
        self.raises = raises
        self.calls: List[str] = []

    def __call__(self, sequence: str) -> None:
        self.calls.append(sequence)
        if self.raises is not None:
            raise self.raises


# --------------------------------------------------------------------------
# 1. parse_command
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, argument",
    [
        ("/copy", ""),
        ("  /copy  ", ""),
        ("/copy out.md", "out.md"),
        ("/copy   out.md  ", "out.md"),
        ("/copy ~/a b.md", "~/a b.md"),
    ],
)
def test_parse_copy(text: str, argument: str) -> None:
    command = parse_command(text)
    assert command.kind == CMD_COPY
    assert command.argument == argument


@pytest.mark.parametrize("text", ["/COPY", "/copyx", "/copy\tx", "/Copy out.md", "/cop"])
def test_parse_copy_unknown(text: str) -> None:
    assert parse_command(text).kind == CMD_UNKNOWN


def test_line_chat_parser_unchanged() -> None:
    # The line-based chat has no /copy: agent_app keeps no such command.
    source = (ROOT / "src" / "ostack_agent" / "agent_app.py").read_text(encoding="utf-8")
    assert '"/copy"' not in source
    assert all("/copy" not in line for line in agent_app.CHAT_HELP)
    assert all("/copy" not in line for line in agent_app.CLAUDE_CHAT_HELP)


# --------------------------------------------------------------------------
# 2. ChatView.last_answer_text
# --------------------------------------------------------------------------


def _done() -> TurnResult:
    return TurnResult(messages=(), text="", stop_reason=STOP_DONE, steps=1, usage=Usage())


def test_last_answer_text_redacted_and_scrubbed() -> None:
    view = ChatView((FAKE_SECRET,))
    assert view.last_answer_text() is None
    view.begin_turn("q")
    view.on_event(TextDelta(ANSWER))
    # Active turn: a partial answer is never copied.
    assert view.last_answer_text() is None
    view.end_turn(_done())
    text = view.last_answer_text()
    assert text is not None
    for leak in LEAKS:
        assert leak not in text
    assert text.splitlines()[0] == "the answer"
    assert text.splitlines()[-1] == "next line"
    # The same redacted lines as the rendered answer.
    rendered = [t for _, t in view.render()][1:]
    assert text.split("\n") == rendered


def test_last_answer_text_is_the_last_answer_block() -> None:
    view = ChatView()
    for answer in ("first\n", "second\nline\n"):
        view.begin_turn("q")
        view.on_event(TextDelta(answer))
        view.end_turn(_done())
    view.add_note("a note")
    assert view.last_answer_text() == "second\nline"


def test_last_answer_text_none_after_clear_and_without_answer() -> None:
    view = ChatView()
    view.begin_turn("q")
    view.on_event(TextDelta("x\n"))
    view.end_turn(_done())
    view.clear()
    assert view.last_answer_text() is None
    view.begin_turn("q")
    view.end_turn(_done())
    assert view.last_answer_text() is None


def test_last_answer_text_claude_answer() -> None:
    view = ChatView((FAKE_SECRET,))
    view.begin_turn("q")
    view.end_turn(_done(), answer=ANSWER)
    text = view.last_answer_text()
    assert text is not None and text.startswith("the answer")
    for leak in LEAKS:
        assert leak not in text


# --------------------------------------------------------------------------
# 3. osc52_sequence
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["a", "hello world", "multi\nline\ttext", "\x1b]52;c;evil\x07\x9b\x00", "café ─"],
)
def test_osc52_sequence_exact(text: str) -> None:
    sequence = osc52_sequence(text)
    expected = "\x1b]52;c;" + base64.b64encode(text.encode("utf-8")).decode("ascii") + "\x07"
    assert sequence == expected
    assert BASE64_RE.fullmatch(_payload(sequence))
    # Only the fixed prefix and terminator hold control characters.
    assert sequence.count("\x1b") == 1 and sequence.count("\x07") == 1
    assert _decoded(sequence) == text


def test_osc52_sequence_empty_and_too_large() -> None:
    assert osc52_sequence("") is None
    assert osc52_sequence("x" * MAX_COPY_BYTES) is not None
    assert osc52_sequence("x" * (MAX_COPY_BYTES + 1)) is None
    # The limit is on UTF-8 bytes, not characters.
    assert osc52_sequence("é" * (MAX_COPY_BYTES // 2 + 1)) is None
    assert MAX_COPY_BYTES == 64 * 1024


@pytest.mark.parametrize("value", [None, b"x", 1, ["x"]])
def test_osc52_sequence_type_error(value: Any) -> None:
    with pytest.raises(TypeError):
        osc52_sequence(value)


def test_osc52_lone_surrogate_does_not_raise() -> None:
    sequence = osc52_sequence("a\ud800b")
    assert sequence is not None and _decoded(sequence) == "a?b"


def test_clipboard_module_is_pure() -> None:
    names = _imported_modules(CLIPBOARD)
    assert {n.split(".")[0] for n in names} <= {"base64", "typing"}
    tree = ast.parse(CLIPBOARD.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in ("open", "eval", "exec", "__import__", "print")
    assert clipboard_mod.__doc__


# --------------------------------------------------------------------------
# 4./5. copy_answer and both controllers
# --------------------------------------------------------------------------


def test_copy_answer_notes() -> None:
    writer = Recorder()
    assert copy_answer(None, "", writer) == NOTHING_TO_COPY
    assert copy_answer(None, "x.md", writer) == NOTHING_TO_COPY
    assert writer.calls == []
    assert copy_answer("x" * (MAX_COPY_BYTES + 1), "", writer) == COPY_TOO_LARGE
    assert writer.calls == []
    assert copy_answer("text", "", None) == COPY_NO_TERMINAL
    assert copy_answer("text", "", writer) == COPIED_OSC52
    assert writer.calls == [osc52_sequence("text")]


@pytest.mark.parametrize("exc", [OSError("broken pipe hunter2"), ValueError("closed hunter2")])
def test_copy_answer_writer_failure_never_raises(exc: BaseException) -> None:
    writer = Recorder(exc)
    assert copy_answer("text", "", writer) == COPY_NO_TERMINAL
    assert len(writer.calls) == 1


def _openai(answer: str = ANSWER, **kw: Any) -> ChatController:
    agent_cfg = AgentConfig(
        provider="openai-compat", model="fake-model", base_url=FAKE_URL, api_key_env="OSTACK_K"
    )
    cfg = Config(platform="rhosp", agent=agent_cfg)
    provider = Scripted([[TextDelta(answer)] for _ in range(3)])
    return ChatController(provider, None, agent_cfg, cfg, (FAKE_SECRET,), **kw)


class FakeStream:
    def __init__(self, items: List[Any]) -> None:
        self._items = iter(items)

    def __iter__(self) -> "FakeStream":
        return self

    def __next__(self) -> Any:
        return next(self._items)

    def close(self) -> None:
        pass


class FakeSession:
    def __init__(self, answer: str = ANSWER) -> None:
        self.answer = answer

    def turn(self, question: str, *, cancel: Any = None) -> FakeStream:
        return FakeStream([TextDelta(self.answer), ResultInfo(False, "success", 1)])

    def reset(self) -> None:
        pass


def _claude(answer: str = ANSWER, **kw: Any) -> ClaudeChatController:
    agent_cfg = AgentConfig(provider="claude-code", model="configured-model")
    cfg = Config(platform="rhosp", agent=agent_cfg)
    return ClaudeChatController(FakeSession(answer), cfg, agent_cfg, (FAKE_SECRET,), (), **kw)


MAKERS: List[Callable[..., Any]] = [_openai, _claude]


def _texts(c: Any) -> List[str]:
    return [text for _, text in c.lines()]


def _ask(c: Any) -> None:
    assert c.submit("why?") == RESULT_STARTED
    assert c.wait(WAIT)


@pytest.mark.parametrize("make", MAKERS)
def test_copy_osc52_writes_once(make: Callable[..., Any]) -> None:
    writer = Recorder()
    c = make(clipboard_writer=writer)
    _ask(c)
    before = _texts(c)
    history = list(c._history) if isinstance(c, ChatController) else c._history.messages()
    assert c.submit("/copy") == RESULT_HANDLED
    assert len(writer.calls) == 1
    copied = _decoded(writer.calls[0])
    for leak in LEAKS:
        assert leak not in copied
    assert copied.startswith("the answer") and "***" in copied
    assert _texts(c) == before + [COPIED_OSC52]
    after = list(c._history) if isinstance(c, ChatController) else c._history.messages()
    assert after == history


@pytest.mark.parametrize("make", MAKERS)
def test_copy_nothing_to_copy(make: Callable[..., Any], tmp_path: Path) -> None:
    writer = Recorder()
    c = make(clipboard_writer=writer)
    assert c.submit("/copy") == RESULT_HANDLED
    assert c.submit(f"/copy {tmp_path / 'x.md'}") == RESULT_HANDLED
    assert _texts(c) == [NOTHING_TO_COPY, NOTHING_TO_COPY]
    assert writer.calls == []
    assert list(tmp_path.iterdir()) == []
    _ask(c)
    assert c.submit("/clear") == RESULT_HANDLED
    assert c.submit("/copy") == RESULT_HANDLED
    assert _texts(c)[-1] == NOTHING_TO_COPY
    assert writer.calls == []


@pytest.mark.parametrize("make", MAKERS)
def test_copy_too_large(make: Callable[..., Any]) -> None:
    writer = Recorder()
    big = "\n".join("y" * 150 for _ in range(500)) + "\n"
    c = make(answer=big, clipboard_writer=writer)
    _ask(c)
    assert c.submit("/copy") == RESULT_HANDLED
    assert _texts(c)[-1] == COPY_TOO_LARGE
    assert "/copy FILE.md" in COPY_TOO_LARGE
    assert writer.calls == []


@pytest.mark.parametrize("make", MAKERS)
@pytest.mark.parametrize("writer", [None, Recorder(OSError("tty gone hunter2"))])
def test_copy_writer_missing_or_failing(make: Callable[..., Any], writer: Any) -> None:
    c = make(clipboard_writer=writer)
    _ask(c)
    assert c.submit("/copy") == RESULT_HANDLED
    assert _texts(c)[-1] == COPY_NO_TERMINAL
    assert all("hunter2" not in t and "tty gone" not in t for t in _texts(c))


@pytest.mark.parametrize("make", MAKERS)
def test_set_clipboard_writer(make: Callable[..., Any]) -> None:
    c = make()
    _ask(c)
    writer = Recorder()
    c.set_clipboard_writer(writer)
    c.submit("/copy")
    assert len(writer.calls) == 1
    c.set_clipboard_writer(None)
    c.submit("/copy")
    assert _texts(c)[-1] == COPY_NO_TERMINAL
    with pytest.raises(TypeError):
        c.set_clipboard_writer("not callable")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        make(clipboard_writer=1)


def test_copy_while_turn_runs_does_not_cancel() -> None:
    started = threading.Event()
    release = threading.Event()

    def run_turn(provider: Any, messages: Any, **kw: Any) -> TurnResult:
        kw["on_event"](TextDelta("partial\n"))
        started.set()
        release.wait(WAIT)
        cancelled = kw["cancel"].is_set()
        done = list(messages) + [Message(role=ROLE_ASSISTANT, content="partial")]
        stop = STOP_CANCELLED if cancelled else STOP_DONE
        return TurnResult(messages=tuple(done), text="", stop_reason=stop, steps=1, usage=Usage())

    writer = Recorder()
    c = _openai(run_turn=run_turn, clipboard_writer=writer)
    assert c.submit("q") == RESULT_STARTED
    assert started.wait(WAIT)
    assert c.submit("/copy") == RESULT_HANDLED
    assert c.busy
    assert writer.calls == []
    assert _texts(c)[-1] == NOTHING_TO_COPY
    release.set()
    assert c.wait(WAIT)
    assert c._history is not None and c._history[-1].content == "partial"
    assert c.submit("/copy") == RESULT_HANDLED
    assert _decoded(writer.calls[0]) == "partial"


@pytest.mark.parametrize("make", MAKERS)
def test_copy_to_file(make: Callable[..., Any], tmp_path: Path) -> None:
    writer = Recorder()
    c = make(clipboard_writer=writer)
    _ask(c)
    target = tmp_path / "secret-name-answer.md"
    assert c.submit(f"/copy {target}") == RESULT_HANDLED
    assert writer.calls == []
    text = target.read_text(encoding="utf-8")
    assert text.startswith("the answer\n") and text.endswith("next line\n")
    for leak in LEAKS:
        assert leak not in text
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    note = _texts(c)[-1]
    assert note == agent_app.COPIED_FILE.format(count=4)
    assert all("secret-name" not in t for t in _texts(c))


@pytest.mark.parametrize("make", MAKERS)
def test_copy_to_file_refusals(make: Callable[..., Any], tmp_path: Path) -> None:
    c = make()
    _ask(c)
    existing = tmp_path / "exists-name.md"
    existing.write_text("old", encoding="utf-8")
    link = tmp_path / "link-name.md"
    link.symlink_to(tmp_path / "dangling-target.md")
    c.submit(f"/copy {existing}")
    assert existing.read_text(encoding="utf-8") == "old"
    assert _texts(c)[-1] == "ostack-agent: copy: file exists, choose another name"
    c.submit(f"/copy {link}")
    assert not (tmp_path / "dangling-target.md").exists()
    assert _texts(c)[-1] == "ostack-agent: copy: file exists, choose another name"
    c.submit(f"/copy {tmp_path / 'not-md.txt'}")
    assert _texts(c)[-1] == "ostack-agent: copy: file name must end with .md"
    c.submit(f"/copy {tmp_path / 'missing-dir' / 'x.md'}")
    assert _texts(c)[-1].startswith("ostack-agent: copy: directory does not exist")
    c.submit("/copy bad\x07name.md")
    assert _texts(c)[-1] == agent_app.COPY_BAD_PATH
    c.submit("/copy " + "a" * (agent_app.MAX_EXPORT_PATH_CHARS + 1) + ".md")
    assert _texts(c)[-1] == agent_app.COPY_BAD_PATH
    shown = " ".join(_texts(c))
    for name in ("exists-name", "link-name", "not-md", "missing-dir", "dangling"):
        assert name not in shown
    assert sorted(p.name for p in tmp_path.iterdir()) == ["exists-name.md", "link-name.md"]


def test_copy_to_file_home_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    c = _openai()
    _ask(c)
    c.submit("/copy ~/answer.md")
    assert (tmp_path / "answer.md").is_file()


def test_copy_to_file_never_raises() -> None:
    assert agent_app.copy_to_file("x", "") == agent_app.COPY_BAD_PATH
    assert agent_app.copy_to_file(None, "x.md") == agent_app.COPY_BAD_PATH  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 6. /help
# --------------------------------------------------------------------------


@pytest.mark.parametrize("make, shared", [(_openai, "CHAT_HELP"), (_claude, "CLAUDE_CHAT_HELP")])
def test_help_has_one_copy_line(make: Callable[..., Any], shared: str) -> None:
    c = make()
    c.submit("/help")
    lines = _texts(c)
    help_lines = getattr(agent_app, shared)
    assert len(lines) == len(help_lines) + 1
    assert lines[-1] == agent_app.display_line(COPY_HELP)
    assert "/copy [FILE.md]" in COPY_HELP and "OSC 52" in COPY_HELP
    assert len(COPY_HELP) <= 80 and COPY_HELP.isascii()


# --------------------------------------------------------------------------
# 7. tui/app.py wiring
# --------------------------------------------------------------------------


class FakeOutput:
    """The two methods of a prompt_toolkit output used by the writer."""

    def __init__(self) -> None:
        self.events: List[Any] = []

    def write_raw(self, data: str) -> None:
        self.events.append(("write_raw", data))

    def flush(self) -> None:
        self.events.append(("flush",))


def test_clipboard_writer_writes_exact_sequence() -> None:
    output = FakeOutput()
    write = app_mod.clipboard_writer(output)
    sequence = osc52_sequence("hello")
    assert sequence is not None
    write(sequence)
    assert output.events == [("write_raw", sequence), ("flush",)]


@pytest.mark.parametrize("make", MAKERS)
def test_clipboard_writer_through_controller(make: Callable[..., Any], tmp_path: Path) -> None:
    output = FakeOutput()
    c = make(clipboard_writer=app_mod.clipboard_writer(output))
    c.submit("/copy")  # nothing to copy: nothing written
    assert output.events == []
    _ask(c)
    c.submit(f"/copy {tmp_path / 'x.txt'}")  # refused file: nothing written
    c.submit(f"/copy {tmp_path / 'x.md'}")  # file: nothing written to the terminal
    assert output.events == []
    c.submit("/copy")
    [(kind, data), flush] = output.events
    assert kind == "write_raw" and flush == ("flush",)
    assert data == osc52_sequence(c._view.last_answer_text())


def test_build_application_installs_writer_on_app_output() -> None:
    pytest.importorskip("prompt_toolkit")
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    class RecordingOutput(DummyOutput):  # type: ignore[misc]
        def __init__(self) -> None:
            super().__init__()
            self.raw: List[str] = []
            self.flushes = 0

        def write_raw(self, data: str) -> None:
            self.raw.append(data)

        def flush(self) -> None:
            self.flushes += 1

    output = RecordingOutput()
    c = _openai()
    _ask(c)
    with create_pipe_input() as inp:
        app_mod.build_application(c, "status", input=inp, output=output)
    c.submit("/copy")
    assert output.raw == [osc52_sequence(c._view.last_answer_text())]
    assert output.flushes >= 1
    # Removed by run_app on exit (here by hand, like run_app's finally).
    c.set_clipboard_writer(None)
    c.submit("/copy")
    assert len(output.raw) == 1


def test_app_module_writes_no_stdout_directly() -> None:
    path = ROOT / "src" / "ostack_agent" / "tui" / "app.py"
    text = path.read_text(encoding="utf-8")
    assert "sys" not in {name.split(".")[0] for name in _imported_modules(path)}
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Attribute):
            assert node.attr not in ("stdout", "__stdout__"), node.attr
    assert "set_clipboard_writer(clipboard_writer(app.output))" in text
    assert "set_clipboard_writer(None)" in text


# --------------------------------------------------------------------------
# 8. isolation
# --------------------------------------------------------------------------


def test_copy_modules_import_no_read_tool_process_or_network() -> None:
    for rel in ("tui/clipboard.py", "tui/controller.py", "tui/claude_controller.py", "tui/app.py"):
        for name in _imported_modules(ROOT / "src" / "ostack_agent" / rel):
            parts = name.split(".")
            assert not ({"subprocess", "socket", "api", "osc", "osc_inprocess"} & set(parts)), (
                rel,
                name,
            )
