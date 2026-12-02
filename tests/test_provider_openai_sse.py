"""Tests for ``openai-compat`` SSE streaming and the total request deadline.

No network: every request goes to a fake HTTP server bound to 127.0.0.1 on
an ephemeral port. Keys and secrets below are fake values.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Iterator, List, Optional, Union

import pytest

from ostack_agent.agent.loop import run_turn
from ostack_agent.agent.provider import (
    Message,
    ProviderError,
    TextDelta,
    ToolCall,
    Usage,
    ostack_tool_spec,
)
from ostack_agent.agent.tools import ToolResult
from ostack_agent.providers import openai_compat
from ostack_agent.providers.openai_compat import (
    MAX_ARGUMENTS_CHARS,
    MAX_RESPONSE_BYTES,
    MAX_SSE_LINE_BYTES,
    OpenAICompatProvider,
    build_request_body,
)
from tests.test_provider_openai_compat import FakeServer, Reply

FAKE_KEY = "sk-test-UNIQUE-5e8d2a4c9b1f"  # noqa: S105  # fake, must never leak
FAKE_SECRET = "hunter2"  # noqa: S105  # fake, appears only in server bodies
HELLO = [Message(role="user", content="hello")]
SSE = "text/event-stream"

Part = Union[bytes, threading.Event]
PING_FOREVER = object()


# --------------------------------------------------------------------------
# fake streaming server
# --------------------------------------------------------------------------


class StreamReply:
    """Body parts written one by one; an ``Event`` part pauses until set."""

    def __init__(
        self,
        parts: Any,
        status: int = 200,
        content_type: Optional[str] = SSE,
        drip: float = 0.0,
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.parts = parts
        self.status = status
        self.content_type = content_type
        self.drip = drip
        self.headers = headers or {}


class StreamServer:
    def __init__(self) -> None:
        self.replies: List[StreamReply] = []
        self.requests: List[Dict[str, Any]] = []
        self.sent = 0
        self.closed = threading.Event()
        self.finished = threading.Event()
        self.stop = threading.Event()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _write(self, data: bytes, drip: float) -> None:
                if not drip:
                    self.wfile.write(data)
                    server.sent += len(data)
                    return
                for index in range(len(data)):
                    self.wfile.write(data[index : index + 1])
                    server.sent += 1
                    time.sleep(drip)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                server.requests.append(
                    {
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw) if raw else None,
                    }
                )
                reply = server.replies.pop(0) if server.replies else StreamReply([], status=500)
                self.send_response(reply.status)
                if reply.content_type is not None:
                    self.send_header("Content-Type", reply.content_type)
                for key, value in reply.headers.items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    if reply.parts is PING_FOREVER:
                        self._write(b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n', 0)
                        deadline = time.monotonic() + 10
                        while time.monotonic() < deadline and not server.stop.is_set():
                            self._write(b": ping\n", 0)
                            time.sleep(0.02)
                    else:
                        for part in reply.parts:
                            if isinstance(part, threading.Event):
                                part.wait(5)
                            else:
                                self._write(part, reply.drip)
                except (BrokenPipeError, ConnectionResetError):
                    server.closed.set()
                server.finished.set()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server() -> Iterator[StreamServer]:
    srv = StreamServer()
    yield srv
    srv.close()


@pytest.fixture
def json_server() -> Iterator[FakeServer]:
    srv = FakeServer()
    yield srv
    srv.close()


@pytest.fixture
def other_server() -> Iterator[FakeServer]:
    srv = FakeServer()
    yield srv
    srv.close()


@pytest.fixture(autouse=True)
def _no_proxy_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


def _data(chunk: Any) -> bytes:
    raw = chunk if isinstance(chunk, bytes) else json.dumps(chunk).encode("utf-8")
    return b"data: " + raw + b"\n\n"


DONE = b"data: [DONE]\n\n"


def _text(text: str) -> Dict[str, Any]:
    return {"id": "x", "choices": [{"index": 0, "delta": {"content": text}}]}


def _call(index: Any, call_id: Any = None, name: Any = None, args: Any = None) -> Dict[str, Any]:
    raw: Dict[str, Any] = {"index": index}
    if call_id is not None:
        raw["id"] = call_id
    function: Dict[str, Any] = {}
    if name is not None:
        function["name"] = name
    if args is not None:
        function["arguments"] = args
    if function:
        raw["function"] = function
    return {"choices": [{"index": 0, "delta": {"tool_calls": [raw]}}]}


def _usage(prompt: Any, completion: Any) -> Dict[str, Any]:
    return {"choices": [], "usage": {"prompt_tokens": prompt, "completion_tokens": completion}}


def _sse(*chunks: Any, done: bool = True) -> StreamReply:
    parts = [_data(chunk) for chunk in chunks]
    if done:
        parts.append(DONE)
    return StreamReply(parts)


def _provider(base: str, **kw: Any) -> OpenAICompatProvider:
    kw.setdefault("api_key", FAKE_KEY)
    return OpenAICompatProvider(base_url=base + "/v1", model="example-model", **kw)


def _stream(server: StreamServer, **kw: Any) -> List[Any]:
    return list(_provider(server.base, **kw).stream(HELLO, ()))


def _error(server: StreamServer, **kw: Any) -> ProviderError:
    with pytest.raises(ProviderError) as info:
        _stream(server, **kw)
    return info.value


def _assert_clean(exc: BaseException, base: str) -> None:
    for text in (str(exc), repr(exc)):
        assert FAKE_KEY not in text
        assert FAKE_SECRET not in text
        assert base not in text and "127.0.0.1" not in text
    assert exc.__cause__ is None and exc.__context__ is None


def _ticking_clock(step: float) -> Callable[[], float]:
    state = {"now": 0.0}

    def clock() -> float:
        state["now"] += step
        return state["now"]

    return clock


# --------------------------------------------------------------------------
# 1. request body and headers
# --------------------------------------------------------------------------


def test_build_request_body_stream_exact() -> None:
    spec = ostack_tool_spec()
    body = build_request_body("m", HELLO, (spec,), stream=True)
    assert body == {
        "model": "m",
        "messages": [{"role": "user", "content": "hello"}],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ostack",
                    "description": spec.description,
                    "parameters": dict(spec.parameters),
                },
            }
        ],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    plain = build_request_body("m", HELLO, (spec,))
    assert plain["stream"] is False and "stream_options" not in plain
    assert build_request_body("m", HELLO, (spec,), stream=False) == plain


def test_stream_sends_stream_body_and_accept(server: StreamServer) -> None:
    server.replies.append(_sse(_text("hi")))
    _stream(server)
    request = server.requests[0]
    assert request["body"] == build_request_body("example-model", HELLO, (), stream=True)
    assert request["headers"]["accept"] == "text/event-stream"
    assert request["headers"]["content-type"] == "application/json"
    assert request["headers"]["authorization"] == "Bearer " + FAKE_KEY


def test_complete_is_still_non_streaming(json_server: FakeServer) -> None:
    body = {"choices": [{"message": {"content": "hi"}}], "usage": {"prompt_tokens": 1}}
    json_server.replies.append(Reply(200, body, headers={"Content-Type": "application/json"}))
    events = _provider(json_server.base).complete(HELLO, ())
    assert events == [TextDelta("hi"), Usage(1, 0)]
    request = json_server.requests[0]
    assert request["body"] == build_request_body("example-model", HELLO, ())
    assert request["headers"]["accept"] == "application/json"


# --------------------------------------------------------------------------
# 2. lazy generator, text yielded as it arrives
# --------------------------------------------------------------------------


def test_stream_is_lazy(server: StreamServer) -> None:
    server.replies.append(_sse(_text("hi")))
    events = _provider(server.base).stream(HELLO, ())
    time.sleep(0.1)
    assert server.requests == []
    assert list(events) == [TextDelta("hi")]
    assert len(server.requests) == 1


def test_text_yielded_before_next_chunk(server: StreamServer) -> None:
    gate = threading.Event()
    server.replies.append(
        StreamReply([_data(_text("Hel")), gate, _data(_text("lo")), _data(_text("")), DONE])
    )
    events = _provider(server.base).stream(HELLO, ())
    try:
        assert next(events) == TextDelta("Hel")
        assert not gate.is_set()
    finally:
        gate.set()
    assert list(events) == [TextDelta("lo")]


def test_role_only_and_empty_deltas_yield_nothing(server: StreamServer) -> None:
    server.replies.append(
        _sse(
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": None}}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [{"index": 0}]},
            _text("ok"),
        )
    )
    assert _stream(server) == [TextDelta("ok")]


# --------------------------------------------------------------------------
# 3. tool call deltas
# --------------------------------------------------------------------------


def test_tool_calls_merged_and_ordered(server: StreamServer) -> None:
    server.replies.append(
        _sse(
            _text("Checking."),
            _call(1, "call_b", "load_skill", ""),
            _call(0, "call_a", "ostack", '{"argv": '),
            _call(1, None, None, '{"name": "openstack-rca"}'),
            _call(0, "call_a", "ostack", '["detect"]}'),
        )
    )
    assert _stream(server) == [
        TextDelta("Checking."),
        ToolCall(id="call_a", name="ostack", arguments={"argv": ["detect"]}),
        ToolCall(id="call_b", name="load_skill", arguments={"name": "openstack-rca"}),
    ]


def test_tool_calls_only_after_done(server: StreamServer) -> None:
    gate = threading.Event()
    server.replies.append(
        StreamReply(
            [
                _data(_text("a")),
                _data(_call(0, "c", "ostack", "{}")),
                _data(_text("b")),
                gate,
                DONE,
            ]
        )
    )
    events = _provider(server.base).stream(HELLO, ())
    try:
        assert next(events) == TextDelta("a")
        assert next(events) == TextDelta("b")
        assert not gate.is_set()
    finally:
        gate.set()
    assert list(events) == [ToolCall(id="c", name="ostack", arguments={})]


@pytest.mark.parametrize("index", [-1, 16, 100, "0", 0.0, True, None])
def test_tool_call_index_out_of_range(server: StreamServer, index: Any) -> None:
    server.replies.append(_sse(_call(index, "c", "ostack", "{}")))
    assert str(_error(server)) == "openai-compat: invalid response"


def test_tool_call_index_15_allowed(server: StreamServer) -> None:
    server.replies.append(_sse(_call(15, "c", "ostack", "{}")))
    assert _stream(server) == [ToolCall(id="c", name="ostack", arguments={})]


@pytest.mark.parametrize(
    "second",
    [
        _call(0, "other_id", None, "{}"),
        _call(0, None, "load_skill", "{}"),
        _call(0, 5, None, None),
        _call(0, None, ["x"], None),
        _call(0, None, None, 5),
    ],
)
def test_tool_call_conflicting_delta(server: StreamServer, second: Any) -> None:
    server.replies.append(_sse(_call(0, "c", "ostack", ""), second))
    assert str(_error(server)) == "openai-compat: invalid response"


def test_tool_call_same_id_and_name_repeated_ok(server: StreamServer) -> None:
    server.replies.append(_sse(_call(0, "c", "ostack", "{"), _call(0, "c", "ostack", "}")))
    assert _stream(server) == [ToolCall(id="c", name="ostack", arguments={})]


@pytest.mark.parametrize(
    "chunks",
    [
        [_call(0, None, "ostack", "{}")],
        [_call(0, "c", None, "{}")],
        [_call(0)],
    ],
)
def test_tool_call_without_id_or_name(server: StreamServer, chunks: List[Any]) -> None:
    server.replies.append(_sse(*chunks))
    assert str(_error(server)) == "openai-compat: invalid response"


@pytest.mark.parametrize(
    "delta",
    [
        {"tool_calls": {}},
        {"tool_calls": ["x"]},
        {"tool_calls": [{"index": 0, "function": "x"}]},
        {"content": 5},
        {"content": ["a"]},
    ],
)
def test_bad_delta_shapes(server: StreamServer, delta: Any) -> None:
    server.replies.append(_sse({"choices": [{"index": 0, "delta": delta}]}))
    assert str(_error(server)) == "openai-compat: invalid response"


def test_arguments_over_limit_become_empty(server: StreamServer) -> None:
    half = MAX_ARGUMENTS_CHARS // 2
    piece = '{"argv": ["' + "x" * half
    server.replies.append(
        _sse(_call(0, "c", "ostack", piece), _call(0, None, None, "y" * half + '"]}'))
    )
    assert _stream(server) == [ToolCall(id="c", name="ostack", arguments={})]


def test_arguments_at_limit_decoded(server: StreamServer) -> None:
    head, tail = '{"argv": ["', '"]}'
    pad = MAX_ARGUMENTS_CHARS - len(head) - len(tail)
    first, second = head + "x" * (pad // 2), "x" * (pad - pad // 2) + tail
    server.replies.append(_sse(_call(0, "c", "ostack", first), _call(0, None, None, second)))
    events = _stream(server)
    assert events == [ToolCall(id="c", name="ostack", arguments={"argv": ["x" * pad]})]


@pytest.mark.parametrize("args", ["not json", "[1]", '"x"', "{"])
def test_bad_arguments_become_empty(server: StreamServer, args: str) -> None:
    server.replies.append(_sse(_call(0, "c", "ostack", args)))
    assert _stream(server) == [ToolCall(id="c", name="ostack", arguments={})]


# --------------------------------------------------------------------------
# 4. usage
# --------------------------------------------------------------------------


def test_usage_after_tool_calls(server: StreamServer) -> None:
    server.replies.append(_sse(_text("t"), _call(0, "c", "ostack", "{}"), _usage(12, 3)))
    assert _stream(server) == [
        TextDelta("t"),
        ToolCall(id="c", name="ostack", arguments={}),
        Usage(12, 3),
    ]


def test_no_usage_chunk_no_usage_event(server: StreamServer) -> None:
    server.replies.append(_sse(_text("t")))
    assert _stream(server) == [TextDelta("t")]


@pytest.mark.parametrize(
    "prompt, completion, expected",
    [
        (2**31 - 1, 2**40, Usage(2**31 - 1, 2**31 - 1)),
        (10**30, -5, Usage(2**31 - 1, 0)),
        (True, "7", Usage(0, 0)),
    ],
)
def test_usage_counts_capped(
    server: StreamServer, prompt: Any, completion: Any, expected: Usage
) -> None:
    server.replies.append(_sse(_usage(prompt, completion)))
    assert _stream(server) == [expected]


def test_parse_response_usage_capped() -> None:
    data = {"choices": [{"message": {}}], "usage": {"prompt_tokens": 2**63}}
    assert openai_compat.parse_response(data) == [Usage(2**31 - 1, 0)]


# --------------------------------------------------------------------------
# 5. stream ended early
# --------------------------------------------------------------------------


def test_stream_ended_early_after_text(server: StreamServer) -> None:
    server.replies.append(_sse(_text("par"), _call(0, "c", "ostack", "{}"), done=False))
    events = _provider(server.base).stream(HELLO, ())
    assert next(events) == TextDelta("par")
    with pytest.raises(ProviderError) as info:
        next(events)
    assert str(info.value) == "openai-compat: stream ended early"
    _assert_clean(info.value, server.base)


def test_unterminated_done_line_is_ended_early(server: StreamServer) -> None:
    server.replies.append(StreamReply([_data(_text("a")), b"data: [DONE]"]))
    assert str(_error(server)) == "openai-compat: stream ended early"


def test_run_turn_stream_ended_early(server: StreamServer) -> None:
    server.replies.append(
        _sse(
            _text("Looking"),
            _text(" at it"),
            _call(0, "call_1", "ostack", '{"argv": ["detect"]}'),
            done=False,
        )
    )
    ran: List[Any] = []

    def runner(argv: Any) -> ToolResult:
        ran.append(argv)
        return ToolResult(exit_code=0, output="x")

    result = run_turn(_provider(server.base), HELLO, max_steps=3, timeout_s=60, tool_runner=runner)
    assert result.stop_reason == "error"
    assert result.error == "provider error (ProviderError)"
    assert ran == []
    assert result.text == "Looking at it"
    assert result.messages[-1] == Message(role="assistant", content="Looking at it")
    assert len(server.requests) == 1


def test_run_turn_streamed_tool_call_end_to_end(server: StreamServer) -> None:
    server.replies.append(_sse(_call(0, "call_1", "ostack", '{"argv": ["detect"]}'), _usage(5, 1)))
    server.replies.append(_sse(_text("RHOSP "), _text("17.1"), _usage(7, 2)))
    ran: List[Any] = []

    def runner(argv: Any) -> ToolResult:
        ran.append(argv)
        return ToolResult(exit_code=0, output="platform: rhosp")

    result = run_turn(_provider(server.base), HELLO, max_steps=3, timeout_s=60, tool_runner=runner)
    assert result.stop_reason == "done", result.error
    assert result.text == "RHOSP 17.1"
    assert ran == [["detect"]]
    assert result.usage == Usage(12, 3)
    second = server.requests[1]["body"]["messages"]
    assert second[-1] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "exit_code: 0\nplatform: rhosp",
    }


# --------------------------------------------------------------------------
# 6. SSE parser
# --------------------------------------------------------------------------


def test_only_data_lines_used(server: StreamServer) -> None:
    body = (
        b": keep-alive comment\n"
        b"event: message\n"
        b"id: 7\n"
        b"retry: 1000\n"
        b'data: {"choices":[{"delta":{"content":"a"}}]}\r\n'
        b"\r\n"
        b'data:{"choices":[{"delta":{"content":"b"}}]}\n'
        b"\n"
        b"data: [DONE]\r\n"
    )
    server.replies.append(StreamReply([body]))
    assert _stream(server) == [TextDelta("a"), TextDelta("b")]


def test_lines_split_across_reads(server: StreamServer) -> None:
    body = _data(_text("héllo")) + _data(_call(0, "c", "ostack", "{}")) + DONE
    server.replies.append(StreamReply([body], drip=0.0005))
    assert _stream(server) == [TextDelta("héllo"), ToolCall(id="c", name="ostack", arguments={})]


def test_data_after_done_ignored(server: StreamServer) -> None:
    server.replies.append(StreamReply([_data(_text("a")), DONE, b"data: not json\n\n"]))
    assert _stream(server) == [TextDelta("a")]


def test_line_too_long(server: StreamServer) -> None:
    server.replies.append(StreamReply([b": " + b"x" * MAX_SSE_LINE_BYTES + b"\n", DONE]))
    assert str(_error(server)) == "openai-compat: response too large"


def test_unterminated_line_too_long(server: StreamServer) -> None:
    server.replies.append(StreamReply([b"data: " + b"x" * (MAX_SSE_LINE_BYTES + 10)]))
    assert str(_error(server)) == "openai-compat: response too large"


def test_line_at_limit_ok(server: StreamServer) -> None:
    line = b":" + b"x" * (MAX_SSE_LINE_BYTES - 1) + b"\n"
    server.replies.append(StreamReply([line, _data(_text("a")), DONE]))
    assert _stream(server) == [TextDelta("a")]


def test_total_too_large(server: StreamServer) -> None:
    comment = b": " + b"x" * 1000 + b"\n"
    count = MAX_RESPONSE_BYTES // len(comment) + 2
    server.replies.append(StreamReply([comment * count, DONE]))
    assert str(_error(server)) == "openai-compat: response too large"


@pytest.mark.parametrize(
    "line",
    [
        b"data: not json\n",
        b"data: [1, 2]\n",
        b'data: "text"\n',
        b"data: null\n",
        b"data: \xff\xfe\n",
        b"data: " + b"[" * 100000 + b"\n",
        b'data: {"choices": {}}\n',
        b'data: {"choices": ["x"]}\n',
        b'data: {"choices": [{"delta": "x"}]}\n',
        b"data: <html>" + FAKE_SECRET.encode() + b"</html>\n",
    ],
)
def test_invalid_data(server: StreamServer, line: bytes) -> None:
    server.replies.append(StreamReply([line, DONE]))
    error = _error(server)
    assert str(error) == "openai-compat: invalid response"
    _assert_clean(error, server.base)


@pytest.mark.parametrize(
    "error",
    [
        {"message": f"bad key {FAKE_KEY} {FAKE_SECRET}", "type": "server_error"},
        {"code": 500},
    ],
)
def test_error_chunk(server: StreamServer, error: Any) -> None:
    server.replies.append(_sse(_text("a"), {"error": error}))
    exc = _error(server)
    assert str(exc) == "openai-compat: provider reported an error"
    _assert_clean(exc, server.base)


# --------------------------------------------------------------------------
# 7. total deadline
# --------------------------------------------------------------------------


def test_deadline_with_slow_drip(server: StreamServer) -> None:
    # One byte per write: every socket read succeeds well inside the socket
    # timeout, but the injected clock passes the total deadline.
    body = b"".join(_data(_text("x")) for _ in range(20)) + DONE
    server.replies.append(StreamReply([body], drip=0.002))
    provider = _provider(server.base, timeout_s=10, clock=_ticking_clock(1.0))
    seen: List[Any] = []
    with pytest.raises(ProviderError) as info:
        for event in provider.stream(HELLO, ()):
            seen.append(event)
    assert str(info.value) == "openai-compat: timed out"
    _assert_clean(info.value, server.base)
    assert server.sent < len(body)


def test_deadline_complete_too(server: StreamServer) -> None:
    body = json.dumps({"choices": [{"message": {"content": "x" * 200}}]}).encode()
    server.replies.append(StreamReply([body], content_type="application/json", drip=0.002))
    provider = _provider(server.base, timeout_s=10, clock=_ticking_clock(1.0))
    with pytest.raises(ProviderError) as info:
        provider.complete(HELLO, ())
    assert str(info.value) == "openai-compat: timed out"
    _assert_clean(info.value, server.base)
    assert server.sent < len(body)


def test_deadline_checked_after_connect(server: StreamServer) -> None:
    server.replies.append(_sse(_text("hi")))
    values = iter([0.0, 1000.0])
    provider = _provider(server.base, timeout_s=10, clock=lambda: next(values))
    assert str(pytest.raises(ProviderError, _stream_list, provider).value) == (
        "openai-compat: timed out"
    )


def _stream_list(provider: OpenAICompatProvider) -> List[Any]:
    return list(provider.stream(HELLO, ()))


def test_deadline_not_hit_with_steady_clock(server: StreamServer) -> None:
    server.replies.append(_sse(_text("a"), _text("b")))
    assert _stream(server, timeout_s=10, clock=lambda: 5.0) == [TextDelta("a"), TextDelta("b")]


def test_default_clock_is_monotonic() -> None:
    provider = OpenAICompatProvider(base_url="https://llm.example.com/v1", model="m")
    assert provider._clock is time.monotonic


def test_clock_must_be_callable() -> None:
    with pytest.raises(ValueError):
        OpenAICompatProvider(base_url="https://llm.example.com/v1", model="m", clock=5)


# --------------------------------------------------------------------------
# 8. server ignores "stream": JSON fallback
# --------------------------------------------------------------------------


def test_json_reply_to_stream_request(json_server: FakeServer) -> None:
    body = {
        "choices": [
            {
                "message": {
                    "content": "hi",
                    "tool_calls": [
                        {"id": "c", "function": {"name": "ostack", "arguments": '{"argv":[]}'}}
                    ],
                }
            }
        ],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }
    headers = {"Content-Type": "application/json; charset=utf-8"}
    json_server.replies.append(Reply(200, body, headers=headers))
    json_server.replies.append(Reply(200, body, headers=headers))
    provider = _provider(json_server.base)
    streamed = list(provider.stream(HELLO, ()))
    assert streamed == provider.complete(HELLO, ())
    assert streamed == [
        TextDelta("hi"),
        ToolCall(id="c", name="ostack", arguments={"argv": []}),
        Usage(3, 2),
    ]
    assert json_server.requests[0]["body"]["stream"] is True


def test_sse_content_type_with_params(server: StreamServer) -> None:
    reply = _sse(_text("a"))
    reply.content_type = "Text/Event-Stream; charset=utf-8"
    server.replies.append(reply)
    assert _stream(server) == [TextDelta("a")]


# --------------------------------------------------------------------------
# 9. transport limits still apply to streaming
# --------------------------------------------------------------------------


def test_stream_redirect_not_followed(json_server: FakeServer, other_server: FakeServer) -> None:
    target = other_server.base + "/v1/chat/completions"
    json_server.replies.append(Reply(302, b"", headers={"Location": target}))
    other_server.replies.append(Reply(200, {"choices": [{"message": {"content": "x"}}]}))
    with pytest.raises(ProviderError) as info:
        list(_provider(json_server.base).stream(HELLO, ()))
    assert str(info.value) == "openai-compat: redirect not followed (HTTP 302)"
    assert other_server.requests == []
    _assert_clean(info.value, json_server.base)


@pytest.mark.parametrize("status", [400, 401, 500])
def test_stream_http_error_static(server: StreamServer, status: int) -> None:
    body = json.dumps({"error": {"message": f"key {FAKE_KEY} {FAKE_SECRET}"}}).encode()
    server.replies.append(StreamReply([body], status=status, content_type="application/json"))
    base = server.base + "/" + FAKE_SECRET
    provider = OpenAICompatProvider(base_url=base, model="m", api_key=FAKE_KEY)
    with pytest.raises(ProviderError) as info:
        list(provider.stream(HELLO, ()))
    assert str(info.value) == f"openai-compat: HTTP {status}"
    _assert_clean(info.value, base)


def test_read_error_type_name_only(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeResponse:
        headers = {"Content-Type": SSE}
        closed = False

        def read1(self, size: int) -> bytes:
            raise ConnectionResetError(FAKE_SECRET)

        def close(self) -> None:
            FakeResponse.closed = True

    class FakeOpener:
        def open(self, request: Any, timeout: Any = None) -> Any:
            return FakeResponse()

    base = f"https://llm.example.com/{FAKE_SECRET}/v1"
    provider = OpenAICompatProvider(base_url=base, model="m", api_key=FAKE_KEY)
    monkeypatch.setattr(provider, "_opener", lambda: FakeOpener())
    with pytest.raises(ProviderError) as info:
        list(provider.stream(HELLO, ()))
    assert str(info.value) == "openai-compat: request failed (ConnectionResetError)"
    _assert_clean(info.value, base)
    assert FakeResponse.closed


def test_close_mid_stream_closes_connection(server: StreamServer) -> None:
    server.replies.append(StreamReply(PING_FOREVER))
    events = _provider(server.base).stream(HELLO, ())
    assert next(events) == TextDelta("a")
    before = threading.active_count()
    events.close()
    assert server.closed.wait(5)
    assert server.finished.wait(5)
    assert threading.active_count() <= before


def test_run_turn_closes_stream_on_callback_error(server: StreamServer) -> None:
    server.replies.append(StreamReply(PING_FOREVER))

    def on_event(event: Any) -> None:
        raise RuntimeError("stop")

    result = run_turn(
        _provider(server.base),
        HELLO,
        max_steps=1,
        timeout_s=60,
        tool_runner=lambda a: None,
        on_event=on_event,
    )
    assert result.stop_reason == "error"
    assert server.closed.wait(5)
