"""Tests for the ``claude-code`` stream-json parser and argv builder (part 3a)."""

import dataclasses
import json
import threading
import typing
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence

import pytest

from ostack_agent.agent import provider as provider_mod
from ostack_agent.agent.loop import STOP_ERROR, run_turn
from ostack_agent.agent.provider import (
    Message,
    Provider,
    ProviderError,
    TextDelta,
    ToolSpec,
    Usage,
)
from ostack_agent.agent.tools import MAX_OUTPUT_CHARS, TRUNCATED_MARKER, ToolResult
from ostack_agent.launcher import Preflight
from ostack_agent.persona import CLAUDE_CODE_PROMPT
from ostack_agent.providers.claude_code import (
    INVALID_OUTPUT,
    INVALID_RESUME,
    MAX_BLOCKS,
    MAX_LINE_BYTES,
    MAX_NOTICE_TEXT_CHARS,
    MAX_SUMMARY_CHARS,
    MAX_TOTAL_BYTES,
    NOTICE_ERROR_KINDS,
    NOTICE_KINDS,
    NOTICE_LOGIN,
    NOTICE_PROVIDER_ERROR,
    NOTICE_TEXT_MARKERS,
    NOTICE_USAGE_LIMIT,
    OUTPUT_TOO_LARGE,
    SESSION_CHANGED,
    STREAM_ENDED_EARLY,
    SYNTHETIC_MODEL,
    UNKNOWN_MODEL,
    ClaudeStreamState,
    ProviderNotice,
    ResultInfo,
    SessionInfo,
    ToolResultView,
    ToolUseView,
    notice_kind,
    stream_argv,
)
from tests.test_agent_cli import _imported_modules
from tests.test_scenario_no_valid_host import _assert_scrubbed

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "claude_code"
MODULE = ROOT / "src" / "ostack_agent" / "providers" / "claude_code.py"

SID = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"
OTHER_SID = "12345678-90ab-4cde-8f01-234567890abc"
FAKE_SECRET = "hunter2"  # noqa: S105 - fictional fixture value
SERVER_ID = "11111111-2222-4333-8444-555555555555"

VIEW_TYPES = (SessionInfo, ToolUseView, ToolResultView, ResultInfo)


def _line(obj: Any) -> bytes:
    return json.dumps(obj).encode("utf-8") + b"\n"


def _init(sid: str = SID, **extra: Any) -> bytes:
    data: Dict[str, Any] = {"type": "system", "subtype": "init", "session_id": sid}
    data.setdefault("model", "claude-model-fixture")
    data.update(extra)
    return _line(data)


def _assistant(content: Any, sid: str = SID) -> bytes:
    return _line(
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": content},
            "session_id": sid,
        }
    )


def _user(content: Any, sid: str = SID) -> bytes:
    return _line(
        {"type": "user", "message": {"role": "user", "content": content}, "session_id": sid}
    )


def _result(**extra: Any) -> bytes:
    data: Dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "num_turns": 2,
        "result": "final text",
        "session_id": SID,
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    data.update(extra)
    return _line(data)


def _started() -> ClaudeStreamState:
    state = ClaudeStreamState()
    state.feed(_init())
    return state


def _parse_file(name: str) -> List[Any]:
    state = ClaudeStreamState()
    items: List[Any] = []
    with (FIXTURES / name).open("rb") as handle:
        for line in handle:
            items.extend(state.feed(line))
    items.extend(state.finish())
    return items


def _expect_error(state: ClaudeStreamState, line: Any, message: str = INVALID_OUTPUT) -> None:
    with pytest.raises(ProviderError) as info:
        state.feed(line)
    assert str(info.value) == message
    assert info.value.__cause__ is None
    assert info.value.__context__ is None


# --------------------------------------------------------------------------
# 1. view types are not agent loop events
# --------------------------------------------------------------------------


def test_view_types_are_frozen_and_not_events() -> None:
    members = typing.get_args(provider_mod.Event)
    for view in VIEW_TYPES:
        assert view not in members
    info = SessionInfo(session_id=SID, model="m")
    with pytest.raises(dataclasses.FrozenInstanceError):
        info.model = "x"  # type: ignore[misc]


class _ReplayProvider(Provider):
    def __init__(self, items: Sequence[Any]) -> None:
        self.items = list(items)

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        return iter(self.items)


@pytest.mark.parametrize(
    "view",
    [
        SessionInfo(session_id=SID, model="m"),
        ToolUseView(id="toolu_1", name="ostack", summary="info server"),
        ToolResultView(tool_use_id="toolu_1", is_error=False, output="ok"),
        ResultInfo(is_error=False, subtype="success", num_turns=1),
    ],
)
def test_run_turn_refuses_view_types(view: Any) -> None:
    runs: List[Any] = []

    def runner(argv: Any) -> ToolResult:
        runs.append(argv)
        return ToolResult(exit_code=0, output="ok")

    result = run_turn(
        _ReplayProvider([TextDelta(text="hi"), view]),
        [Message(role="user", content="q")],
        max_steps=3,
        timeout_s=10.0,
        cancel=threading.Event(),
        tool_runner=runner,
    )
    assert result.stop_reason == STOP_ERROR
    assert runs == []


# --------------------------------------------------------------------------
# 2. line types
# --------------------------------------------------------------------------


def test_init_emits_session_and_model_only() -> None:
    state = ClaudeStreamState()
    items = state.feed(
        _init(
            cwd="/home/agent/secret-dir",
            tools=["Bash"],
            mcp_servers=[{"name": "mcp-x"}],
            apiKeySource="ANTHROPIC_API_KEY",
        )
    )
    assert items == [SessionInfo(session_id=SID, model="claude-model-fixture")]
    assert state.session_id == SID
    text = repr(items)
    for hidden in ("secret-dir", "mcp-x", "ANTHROPIC_API_KEY", "Bash"):
        assert hidden not in text


@pytest.mark.parametrize(
    "sid",
    [
        SID.upper(),
        SID[:-1],
        SID + "0",
        "{" + SID + "}",
        SID.replace("-", ""),
        "0b1c2d3e-4f50-4617-8899-aabbccddeefg",
        SID + "\n",
        None,
        123,
        "",
    ],
)
def test_init_requires_lowercase_uuid(sid: Any) -> None:
    data = {"type": "system", "subtype": "init", "session_id": sid, "model": "m"}
    _expect_error(ClaudeStreamState(), _line(data))


@pytest.mark.parametrize(
    "model", [None, 5, "", "x" * 129, "m\x1b[31m", "modèle", "m\n", ["m"], True]
)
def test_init_bad_model_becomes_dash(model: Any) -> None:
    data = {"type": "system", "subtype": "init", "session_id": SID, "model": model}
    assert ClaudeStreamState().feed(_line(data)) == [SessionInfo(SID, UNKNOWN_MODEL)]


def test_init_model_128_chars_kept() -> None:
    model = "m" * 128
    data = {"type": "system", "subtype": "init", "session_id": SID, "model": model}
    assert ClaudeStreamState().feed(_line(data)) == [SessionInfo(SID, model)]


def test_init_missing_model_becomes_dash() -> None:
    data = {"type": "system", "subtype": "init", "session_id": SID}
    assert ClaudeStreamState().feed(_line(data)) == [SessionInfo(SID, UNKNOWN_MODEL)]


def test_other_system_subtypes_ignored() -> None:
    state = _started()
    assert state.feed(_line({"type": "system", "subtype": "compact_boundary"})) == []
    assert state.feed(_line({"type": "system", "subtype": "hook_response"})) == []


def test_repeated_init_same_session_ignored() -> None:
    state = _started()
    assert state.feed(_init()) == []


def test_assistant_text_and_tool_use() -> None:
    state = _started()
    items = state.feed(
        _assistant(
            [
                {"type": "thinking", "thinking": "private thoughts"},
                {"type": "text", "text": "Looking."},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "Bash",
                    "input": {"command": "ostack cp-health", "description": "d"},
                },
                {"type": "redacted_thinking", "data": "x"},
                {"type": "future_block", "x": 1},
                {"type": "text", "text": ""},
            ]
        )
    )
    assert items == [
        TextDelta(text="Looking."),
        ToolUseView(id="toolu_1", name="Bash", summary="ostack cp-health"),
    ]
    assert "private thoughts" not in repr(items)


def test_assistant_usage_not_emitted() -> None:
    state = _started()
    line = _line(
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "text", "text": "a"}],
                "usage": {"input_tokens": 99, "output_tokens": 99},
            },
            "session_id": SID,
        }
    )
    items = state.feed(line)
    assert items == [TextDelta(text="a")]
    assert not any(isinstance(item, Usage) for item in items)


def test_tool_use_other_tool_canonical_json() -> None:
    state = _started()
    items = state.feed(
        _assistant([{"type": "tool_use", "id": "t1", "name": "Read", "input": {"b": 1, "a": "é"}}])
    )
    assert items == [ToolUseView(id="t1", name="Read", summary='{"a":"é","b":1}')]


def test_bash_without_string_command_uses_json() -> None:
    state = _started()
    items = state.feed(
        _assistant([{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": 5}}])
    )
    assert items[0].summary == '{"command":5}'


def test_tool_use_summary_cleaned_redacted_capped() -> None:
    state = _started()
    command = "ostack info server x \x1b[31mred\x1b[0m\x07 --os-password=" + FAKE_SECRET
    items = state.feed(
        _assistant(
            [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": command}}]
        )
    )
    summary = items[0].summary
    assert FAKE_SECRET not in summary
    assert "\x1b" not in summary and "\x07" not in summary
    assert "red" in summary
    long = state.feed(
        _assistant(
            [{"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "x" * 5000}}]
        )
    )
    assert len(long[0].summary) == MAX_SUMMARY_CHARS


def test_tool_use_secret_in_other_tool_input_redacted() -> None:
    state = _started()
    items = state.feed(
        _assistant(
            [{"type": "tool_use", "id": "t1", "name": "Write", "input": {"password": FAKE_SECRET}}]
        )
    )
    assert FAKE_SECRET not in items[0].summary


def test_tool_result_string_redacted_and_capped() -> None:
    state = _started()
    items = state.feed(
        _user(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": "ok\ntransport_url=rabbit://u:" + FAKE_SECRET + "@h:5672/\n",
                }
            ]
        )
    )
    assert len(items) == 1
    view = items[0]
    assert isinstance(view, ToolResultView)
    assert view.tool_use_id == "t1" and view.is_error is False
    assert FAKE_SECRET not in view.output and view.output.startswith("ok")
    big = state.feed(_user([{"type": "tool_result", "tool_use_id": "t2", "content": "y" * 50000}]))
    assert len(big[0].output) <= MAX_OUTPUT_CHARS
    assert big[0].output.endswith(TRUNCATED_MARKER)


def test_tool_result_list_content() -> None:
    state = _started()
    items = state.feed(
        _user(
            [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [
                        {"type": "text", "text": "line one"},
                        {"type": "image", "source": {"data": "AAAA"}},
                        {"type": "text", "text": "password: " + FAKE_SECRET},
                    ],
                    "is_error": True,
                }
            ]
        )
    )
    assert items[0].is_error is True
    assert items[0].output.startswith("line one\n")
    assert FAKE_SECRET not in items[0].output and "AAAA" not in items[0].output


@pytest.mark.parametrize("value", [False, None, 1, "true", "True", [True], {"x": True}])
def test_tool_result_is_error_only_exact_true(value: Any) -> None:
    state = _started()
    items = state.feed(
        _user([{"type": "tool_result", "tool_use_id": "t1", "content": "x", "is_error": value}])
    )
    assert items[0].is_error is False


def test_tool_result_missing_content_is_empty() -> None:
    state = _started()
    items = state.feed(_user([{"type": "tool_result", "tool_use_id": "t1"}]))
    assert items == [ToolResultView(tool_use_id="t1", is_error=False, output="")]


def test_tool_result_cleans_escapes() -> None:
    state = _started()
    items = state.feed(
        _user([{"type": "tool_result", "tool_use_id": "t1", "content": "a\x1b]0;title\x07b\x00c"}])
    )
    assert "\x1b" not in items[0].output and "\x00" not in items[0].output


def test_user_plain_text_ignored() -> None:
    state = _started()
    assert state.feed(_user("a question")) == []
    assert state.feed(_user([{"type": "text", "text": "a question"}])) == []


def test_result_usage_then_info_without_text() -> None:
    state = _started()
    items = state.feed(_result())
    assert items == [
        Usage(input_tokens=10, output_tokens=5),
        ResultInfo(is_error=False, subtype="success", num_turns=2),
    ]
    assert not any(isinstance(item, TextDelta) for item in items)
    assert state.finish() == []


@pytest.mark.parametrize(
    "value,expected",
    [(-1, 0), (True, 0), (1.5, 0), ("7", 0), (None, 0), (2**40, 2**31 - 1), (7, 7)],
)
def test_result_counts_bounded(value: Any, expected: int) -> None:
    state = _started()
    usage, info = state.feed(
        _result(usage={"input_tokens": value, "output_tokens": value}, num_turns=value)
    )
    assert usage == Usage(input_tokens=expected, output_tokens=expected)
    assert info.num_turns == expected


@pytest.mark.parametrize(
    "subtype,expected",
    [
        ("success", "success"),
        ("error_max_turns", "error_max_turns"),
        ("error_during_execution", "error_during_execution"),
        ("error_new_kind", "other"),
        (None, "other"),
        (5, "other"),
        ("x" * 5000, "other"),
    ],
)
def test_result_subtype_allowlist(subtype: Any, expected: str) -> None:
    state = _started()
    info = state.feed(_result(subtype=subtype))[1]
    assert info.subtype == expected


@pytest.mark.parametrize("value", [False, None, 1, "true"])
def test_result_is_error_only_exact_true(value: Any) -> None:
    state = _started()
    assert state.feed(_result(is_error=value))[1].is_error is False
    assert _started().feed(_result(is_error=True))[1].is_error is True


def test_result_without_usage_is_zero() -> None:
    state = _started()
    line = _line({"type": "result", "subtype": "success", "session_id": SID})
    assert state.feed(line)[0] == Usage()


@pytest.mark.parametrize(
    "kind", ["stream_event", "rate_limit_event", "some_future_type", "control_request"]
)
def test_unknown_types_ignored(kind: str) -> None:
    state = _started()
    assert state.feed(_line({"type": kind, "anything": [1, 2], "session_id": SID})) == []


def test_unknown_types_before_init_ignored() -> None:
    assert ClaudeStreamState().feed(_line({"type": "stream_event", "event": {}})) == []


def test_blank_lines_ignored() -> None:
    state = _started()
    assert state.feed(b"\n") == []
    assert state.feed(b"   \r\n") == []


@pytest.mark.parametrize(
    "line",
    [
        _assistant([{"type": "text", "text": "x"}], sid=OTHER_SID),
        _user([{"type": "tool_result", "tool_use_id": "t", "content": ""}], sid=OTHER_SID),
        _result(session_id=OTHER_SID),
        _line({"type": "stream_event", "session_id": OTHER_SID}),
        _init(sid=OTHER_SID),
        _line({"type": "stream_event", "session_id": None}),
        _line({"type": "stream_event", "session_id": SID.upper()}),
    ],
)
def test_session_change_is_error(line: bytes) -> None:
    state = _started()
    _expect_error(state, line, SESSION_CHANGED)
    assert OTHER_SID not in SESSION_CHANGED


def test_known_types_before_init_invalid() -> None:
    for line in (_assistant([]), _user([]), _result()):
        _expect_error(ClaudeStreamState(), line)


# --------------------------------------------------------------------------
# 3. fail-safe errors without echo
# --------------------------------------------------------------------------

SECRET_LINE = b'{"type":"assistant","password":"' + FAKE_SECRET.encode() + b'"'


@pytest.mark.parametrize(
    "line",
    [
        b"not json " + FAKE_SECRET.encode(),
        SECRET_LINE,
        b"[1, 2]",
        b'"string"',
        b"42",
        b"null",
        b'{"no_type": 1}',
        b'{"type": 5}',
        b'{"type": "assistant\xff"}',
        b"\xc3\x28",
        b'{"type":"x"}\xff',
        b"[" * 100000 + b"]" * 100000,
    ],
)
def test_bad_lines_invalid(line: bytes) -> None:
    state = _started()
    with pytest.raises(ProviderError) as info:
        state.feed(line)
    assert str(info.value) == INVALID_OUTPUT
    assert info.value.__cause__ is None and info.value.__context__ is None
    assert FAKE_SECRET not in str(info.value)


@pytest.mark.parametrize("line", ["text", None, bytearray(b"{}"), memoryview(b"{}"), 5])
def test_non_bytes_invalid(line: Any) -> None:
    _expect_error(_started(), line)


_TOOL_USE_OK = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "x"}}


@pytest.mark.parametrize(
    "message",
    [
        None,
        "text",
        [],
        {"content": "plain string"},
        {"content": None},
        {"content": {"type": "text"}},
        {"content": ["not a dict"]},
        {"content": [{"no_type": 1}]},
        {"content": [{"type": 1}]},
        {"content": [{"type": "text", "text": 5}]},
        {"content": [{"type": "text"}]},
        {"content": [dict(_TOOL_USE_OK, id=None)]},
        {"content": [dict(_TOOL_USE_OK, id="")]},
        {"content": [dict(_TOOL_USE_OK, id="x" * 257)]},
        {"content": [dict(_TOOL_USE_OK, id="t\n1")]},
        {"content": [dict(_TOOL_USE_OK, id="t\x1b1")]},
        {"content": [dict(_TOOL_USE_OK, id="tö")]},
        {"content": [dict(_TOOL_USE_OK, name=None)]},
        {"content": [dict(_TOOL_USE_OK, name="x" * 257)]},
        {"content": [dict(_TOOL_USE_OK, name="Ba\x00sh")]},
        {"content": [dict(_TOOL_USE_OK, input=None)]},
        {"content": [dict(_TOOL_USE_OK, input="ostack detect")]},
        {"content": [dict(_TOOL_USE_OK, input=["x"])]},
        {"content": [{"type": "text", "text": "x"}] * (MAX_BLOCKS + 1)},
    ],
)
def test_assistant_bad_shape_invalid(message: Any) -> None:
    line = _line({"type": "assistant", "message": message, "session_id": SID})
    _expect_error(_started(), line)


def test_ids_256_chars_accepted() -> None:
    state = _started()
    block = dict(_TOOL_USE_OK, id="i" * 256, name="n" * 256)
    assert state.feed(_assistant([block]))[0].id == "i" * 256
    blocks = [{"type": "text", "text": "x"}] * MAX_BLOCKS
    assert len(state.feed(_assistant(blocks))) == MAX_BLOCKS


_RESULT_OK = {"type": "tool_result", "tool_use_id": "t1", "content": "x"}


@pytest.mark.parametrize(
    "content",
    [
        None,
        {"content": "x"},
        ["not a dict"],
        [{"no_type": 1}],
        [dict(_RESULT_OK, tool_use_id=None)],
        [dict(_RESULT_OK, tool_use_id="")],
        [dict(_RESULT_OK, tool_use_id="x" * 257)],
        [dict(_RESULT_OK, tool_use_id="t\t1")],
        [dict(_RESULT_OK, content=5)],
        [dict(_RESULT_OK, content={"type": "text", "text": "x"})],
        [dict(_RESULT_OK, content=["text"])],
        [dict(_RESULT_OK, content=[{"type": "text", "text": 5}])],
        [dict(_RESULT_OK, content=[{"type": "text", "text": "x"}] * (MAX_BLOCKS + 1))],
        [_RESULT_OK] * (MAX_BLOCKS + 1),
    ],
)
def test_user_bad_shape_invalid(content: Any) -> None:
    _expect_error(_started(), _user(content))


def test_user_message_not_object_invalid() -> None:
    line = _line({"type": "user", "message": "x", "session_id": SID})
    _expect_error(_started(), line)


@pytest.mark.parametrize("usage", ["x", [1], 5, True])
def test_result_bad_usage_invalid(usage: Any) -> None:
    _expect_error(_started(), _result(usage=usage))


def test_line_too_large() -> None:
    state = _started()
    line = b'{"type":"stream_event","pad":"' + b"a" * MAX_LINE_BYTES + b'"}'
    _expect_error(state, line, OUTPUT_TOO_LARGE)


def test_line_at_limit_accepted() -> None:
    state = _started()
    head = b'{"type":"stream_event","pad":"'
    line = head + b"a" * (MAX_LINE_BYTES - len(head) - 2) + b'"}'
    assert len(line) == MAX_LINE_BYTES
    assert state.feed(line) == []


def test_total_too_large() -> None:
    state = _started()
    head = b'{"type":"stream_event","pad":"'
    line = head + b"a" * (MAX_LINE_BYTES - len(head) - 3) + b'"}\n'
    fed = len(_init())
    while fed + len(line) <= MAX_TOTAL_BYTES:
        assert state.feed(line) == []
        fed += len(line)
    _expect_error(state, line, OUTPUT_TOO_LARGE)


def test_blank_lines_count_towards_total() -> None:
    state = _started()
    blank = b" " * MAX_LINE_BYTES
    with pytest.raises(ProviderError) as info:
        for _ in range(MAX_TOTAL_BYTES // MAX_LINE_BYTES + 1):
            state.feed(blank)
    assert str(info.value) == OUTPUT_TOO_LARGE


def test_state_stays_failed() -> None:
    state = _started()
    _expect_error(state, b"garbage")
    _expect_error(state, _assistant([{"type": "text", "text": "x"}]))
    with pytest.raises(ProviderError) as info:
        state.finish()
    assert str(info.value) == INVALID_OUTPUT


# --------------------------------------------------------------------------
# 4. finish / after result
# --------------------------------------------------------------------------


def test_finish_without_result() -> None:
    for state in (ClaudeStreamState(), _started()):
        with pytest.raises(ProviderError) as info:
            state.finish()
        assert str(info.value) == STREAM_ENDED_EARLY
        assert info.value.__cause__ is None and info.value.__context__ is None


@pytest.mark.parametrize(
    "line",
    [_result(), _assistant([{"type": "text", "text": "x"}]), _line({"type": "stream_event"})],
)
def test_lines_after_result_invalid(line: bytes) -> None:
    state = _started()
    state.feed(_result())
    _expect_error(state, line)


# --------------------------------------------------------------------------
# 5. argv
# --------------------------------------------------------------------------

PRE = Preflight(
    claude="/opt/fixture/bin/claude",
    profile="/home/agent/ostack-agent/runtime/claude-settings.json",
    deploy_root="/home/agent/ostack-agent",
)
BASE_ARGV = [
    PRE.claude,
    "-p",
    "--settings",
    PRE.profile,
    "--output-format",
    "stream-json",
    "--verbose",
    "--append-system-prompt",
    CLAUDE_CODE_PROMPT,
]


def test_stream_argv_exact() -> None:
    assert stream_argv(PRE) == BASE_ARGV
    assert stream_argv(PRE, None) == BASE_ARGV
    assert stream_argv(PRE, resume=SID) == BASE_ARGV + ["--resume", SID]


def test_stream_argv_has_no_dangerous_options() -> None:
    for argv in (stream_argv(PRE), stream_argv(PRE, SID)):
        for option in (
            "--dangerously-skip-permissions",
            "--permission-mode",
            "--add-dir",
            "--allowedTools",
            "--allowed-tools",
            "--mcp-config",
        ):
            assert option not in argv
        assert argv.count("--settings") == 1
        assert all(isinstance(item, str) for item in argv)


@pytest.mark.parametrize(
    "resume",
    [
        "--dangerously-skip-permissions",
        "-x",
        "",
        SID.upper(),
        SID + " --add-dir /",
        SID + "\n",
        "../" + SID,
        5,
        b"x",
    ],
)
def test_stream_argv_bad_resume(resume: Any) -> None:
    with pytest.raises(ValueError) as info:
        stream_argv(PRE, resume)
    assert str(info.value) == INVALID_RESUME
    if isinstance(resume, str) and resume:
        assert resume not in str(info.value)


def test_stream_argv_requires_preflight() -> None:
    with pytest.raises(TypeError):
        stream_argv({"claude": "x", "profile": "y"})  # type: ignore[arg-type]


def test_question_never_in_argv() -> None:
    # stream_argv has no parameter for the question: it always goes on stdin.
    import inspect

    assert list(inspect.signature(stream_argv).parameters) == ["pre", "resume"]


# --------------------------------------------------------------------------
# 6. fixtures end-to-end
# --------------------------------------------------------------------------


def test_fixture_basic_end_to_end() -> None:
    items = _parse_file("session_basic.jsonl")
    assert [type(item) for item in items] == [
        SessionInfo,
        TextDelta,
        ToolUseView,
        ToolResultView,
        TextDelta,
        Usage,
        ResultInfo,
    ]
    assert items[0] == SessionInfo(session_id=SID, model="claude-model-fixture")
    assert items[1] == TextDelta(text="Checking the server status.")
    assert items[2] == ToolUseView(
        id="toolu_fixture_01", name="Bash", summary="ostack info server " + SERVER_ID
    )
    assert items[3].tool_use_id == "toolu_fixture_01" and items[3].is_error is False
    assert "status: ERROR" in items[3].output
    assert items[4] == TextDelta(text="The server is in ERROR after a failed connection.")
    assert items[5] == Usage(input_tokens=2100, output_tokens=65)
    assert items[6] == ResultInfo(is_error=False, subtype="success", num_turns=3)
    for item in items:
        assert FAKE_SECRET not in repr(item)
    text = repr(items)
    for hidden in ("/home/agent", "apiKeySource", "Check the server first"):
        assert hidden not in text


def test_fixture_error_end_to_end() -> None:
    items = _parse_file("session_error.jsonl")
    assert [type(item) for item in items] == [
        SessionInfo,
        ToolUseView,
        ToolResultView,
        Usage,
        ResultInfo,
    ]
    assert items[1].summary == "ostack logs nova-compute --since 1h"
    assert items[2].is_error is True
    assert items[2].output == "ostack: error: no nodes configured"
    assert items[3] == Usage(input_tokens=300, output_tokens=10)
    assert items[4] == ResultInfo(is_error=True, subtype="error_max_turns", num_turns=1)


def test_fixture_contains_the_fake_secret() -> None:
    # The fixture must really carry the secret, or the redaction check is void.
    assert ("password=" + FAKE_SECRET) in (FIXTURES / "session_basic.jsonl").read_text()


def test_fixture_truncated_ends_early() -> None:
    lines = (FIXTURES / "session_basic.jsonl").read_bytes().splitlines(keepends=True)
    state = ClaudeStreamState()
    for line in lines[:-1]:
        state.feed(line)
    with pytest.raises(ProviderError) as info:
        state.finish()
    assert str(info.value) == STREAM_ENDED_EARLY


def test_fixtures_are_scrubbed() -> None:
    files = sorted(FIXTURES.glob("*.jsonl"))
    # session_escape.jsonl: wiring part 3a; session_paths.jsonl: part 3b;
    # session_progress/no_final_text/no_tool/no_text.jsonl: M5.2 item 10 (R3-13);
    # session_cli_login/usage_limit/api_error.jsonl: M5.2 item 13e.
    assert len(files) == 11
    for path in files:
        text = path.read_text(encoding="utf-8")
        # The only secret-shaped value is the deliberate fake one.
        _assert_scrubbed(text.replace("password=" + FAKE_SECRET, "<fake>"), str(path))
        for line in text.splitlines():
            json.loads(line)


# --------------------------------------------------------------------------
# 7. isolation
# --------------------------------------------------------------------------


def test_module_imports() -> None:
    names = _imported_modules(MODULE)
    tops = {name.split(".")[0] for name in names}
    assert tops <= {"json", "dataclasses", "typing", "ostack_agent"}
    for name in names:
        assert "agent_cli" not in name and "export" not in name
    text = MODULE.read_text(encoding="utf-8")
    for word in ("subprocess", "Popen", "shell=", "os.environ", "open("):
        assert word not in text


# --------------------------------------------------------------------------
# 8. messages of the Claude CLI itself (M5.2 item 13e)
# --------------------------------------------------------------------------


def _synthetic(text: Any, error: Any = None, model: Any = SYNTHETIC_MODEL) -> bytes:
    message: Dict[str, Any] = {"role": "assistant", "content": [{"type": "text", "text": text}]}
    if model is not None:
        message["model"] = model
    data: Dict[str, Any] = {"type": "assistant", "message": message, "session_id": SID}
    if error is not None:
        data["error"] = error
    return _line(data)


RAW_CLI_TEXTS = (
    "Invalid API key",
    "Please run /login",
    "usage limit reached|1700000000",
    "1700000000",
    "API Error: 500",
    "Internal server error",
    "authentication_failed",
)


def test_notice_kinds_fixed() -> None:
    assert NOTICE_KINDS == {"login", "usage_limit", "provider_error"}
    assert set(NOTICE_ERROR_KINDS.values()) <= NOTICE_KINDS
    assert [kind for kind, _ in NOTICE_TEXT_MARKERS] == [NOTICE_LOGIN, NOTICE_USAGE_LIMIT]
    assert SYNTHETIC_MODEL == "<synthetic>"
    assert MAX_NOTICE_TEXT_CHARS == 2000
    assert dataclasses.fields(ProviderNotice)[0].name == "kind"
    assert len(dataclasses.fields(ProviderNotice)) == 1
    with pytest.raises(dataclasses.FrozenInstanceError):
        ProviderNotice("login").kind = "x"  # type: ignore[misc]
    # Not an agent loop event either.
    assert ProviderNotice not in typing.get_args(provider_mod.Event)


@pytest.mark.parametrize(
    "error, kind",
    [
        ("authentication_failed", NOTICE_LOGIN),
        ("rate_limit", NOTICE_USAGE_LIMIT),
        ("billing_error", NOTICE_USAGE_LIMIT),
        ("invalid_request", NOTICE_PROVIDER_ERROR),
        ("server_error", NOTICE_PROVIDER_ERROR),
        ("unknown", NOTICE_PROVIDER_ERROR),
        ("", NOTICE_PROVIDER_ERROR),
        ("AUTHENTICATION_FAILED", NOTICE_PROVIDER_ERROR),
    ],
)
def test_notice_kind_error_key_first(error: str, kind: str) -> None:
    # The error key decides even when the text says something else.
    assert notice_kind(error, "Claude AI usage limit reached|1700000000 /login") == kind


@pytest.mark.parametrize(
    "text, kind",
    [
        ("Invalid API key \u00b7 Please run /login", NOTICE_LOGIN),
        ("OAuth token has expired", NOTICE_LOGIN),
        ("Authentication failed", NOTICE_LOGIN),
        ("Claude AI usage limit reached|1700000000", NOTICE_USAGE_LIMIT),
        ("RATE LIMIT exceeded", NOTICE_USAGE_LIMIT),
        ("Credit balance is too low", NOTICE_USAGE_LIMIT),
        ("API Error: 500 Internal server error", NOTICE_PROVIDER_ERROR),
        ("", NOTICE_PROVIDER_ERROR),
    ],
)
def test_notice_kind_text_markers(text: str, kind: str) -> None:
    assert notice_kind(None, text) == kind


def test_notice_kind_bounded_and_non_text() -> None:
    late = "x" * MAX_NOTICE_TEXT_CHARS + " /login"
    assert notice_kind(None, late) == NOTICE_PROVIDER_ERROR
    assert notice_kind(None, "x" * (MAX_NOTICE_TEXT_CHARS - 6) + "/login") == NOTICE_LOGIN
    assert notice_kind(None, None) == NOTICE_PROVIDER_ERROR
    assert notice_kind(None, 5) == NOTICE_PROVIDER_ERROR
    assert notice_kind({"type": "x"}, "usage limit") == NOTICE_USAGE_LIMIT
    # Linear time on a large adversarial text (no regex, clipped first).
    assert notice_kind(None, "/logi" * 200000) == NOTICE_PROVIDER_ERROR


@pytest.mark.parametrize(
    "line, kind",
    [
        (_synthetic("Invalid API key \u00b7 Please run /login"), NOTICE_LOGIN),
        (_synthetic("Claude AI usage limit reached|1700000000"), NOTICE_USAGE_LIMIT),
        (_synthetic("API Error: 500 Internal server error"), NOTICE_PROVIDER_ERROR),
        (_synthetic("anything", error="authentication_failed", model="m"), NOTICE_LOGIN),
        (_synthetic("anything", error="rate_limit", model=None), NOTICE_USAGE_LIMIT),
        (_synthetic("Please run /login", error="server_error"), NOTICE_PROVIDER_ERROR),
    ],
)
def test_cli_message_is_one_notice_never_text(line: bytes, kind: str) -> None:
    items = _started().feed(line)
    assert items == [ProviderNotice(kind=kind)]
    assert not any(isinstance(item, TextDelta) for item in items)
    for raw in RAW_CLI_TEXTS:
        assert raw not in repr(items)


def test_cli_message_odd_shapes_still_one_notice() -> None:
    state = _started()
    for message in (None, "text", {"model": SYNTHETIC_MODEL, "content": "Please run /login"}):
        data = {"type": "assistant", "message": message, "session_id": SID, "error": "x"}
        assert state.feed(_line(data)) == [ProviderNotice(NOTICE_PROVIDER_ERROR)]
    data = {
        "type": "assistant",
        "message": {"model": SYNTHETIC_MODEL, "content": "Please run /login"},
        "session_id": SID,
    }
    assert state.feed(_line(data)) == [ProviderNotice(NOTICE_LOGIN)]
    blocks = [{"type": "tool_use"}, "junk", {"type": "text", "text": "credit balance low"}]
    data = {"type": "assistant", "message": {"model": SYNTHETIC_MODEL, "content": blocks}}
    assert state.feed(_line(data)) == [ProviderNotice(NOTICE_USAGE_LIMIT)]


@pytest.mark.parametrize(
    "text",
    [
        "Run /login is not something ostack-agent offers.",
        "The usage limit of the project quota is reached.",
        "Check the API key of the service user.",
    ],
)
def test_model_text_mentioning_login_stays_text(text: str) -> None:
    state = _started()
    assert state.feed(_synthetic(text, model="claude-model-fixture")) == [TextDelta(text)]
    assert state.feed(_assistant([{"type": "text", "text": text}])) == [TextDelta(text)]
    # A non-string error key does not make a model line a CLI message.
    line = _line(
        {
            "type": "assistant",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            "session_id": SID,
            "error": {"kind": "x"},
        }
    )
    assert state.feed(line) == [TextDelta(text)]


@pytest.mark.parametrize(
    "name, kind",
    [
        ("session_cli_login.jsonl", NOTICE_LOGIN),
        ("session_cli_usage_limit.jsonl", NOTICE_USAGE_LIMIT),
        ("session_cli_api_error.jsonl", NOTICE_PROVIDER_ERROR),
    ],
)
def test_cli_message_fixtures(name: str, kind: str) -> None:
    items = _parse_file(name)
    assert [type(item) for item in items] == [SessionInfo, ProviderNotice, Usage, ResultInfo]
    assert items[1] == ProviderNotice(kind)
    assert items[3].is_error is True
    for raw in RAW_CLI_TEXTS:
        assert raw not in repr(items)
