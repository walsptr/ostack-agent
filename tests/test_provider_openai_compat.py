"""Tests for the ``openai-compat`` provider (non-streaming, stdlib HTTP).

No network: every request goes to a fake HTTP server bound to 127.0.0.1 on
an ephemeral port. Keys and secrets below are fake values.
"""

import ast
import json
import socket
import ssl
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from ostack_agent.agent.loop import run_turn
from ostack_agent.agent.provider import (
    Message,
    Provider,
    ProviderError,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
    ostack_tool_spec,
)
from ostack_agent.agent.tools import ToolResult
from ostack_agent.agent.transcript import render_markdown
from ostack_agent.config import AgentConfig
from ostack_agent.providers import openai_compat
from ostack_agent.providers.openai_compat import (
    MAX_ARGUMENTS_CHARS,
    MAX_RESPONSE_BYTES,
    OpenAICompatProvider,
    socket_timeout,
)
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
PROVIDERS_PKG = PKG / "providers"
FAKE_KEY = "sk-test-UNIQUE-7f3a9c1e5b2d"  # noqa: S105  # fake, must never leak
FAKE_SECRET = "hunter2"  # noqa: S105  # fake, appears only in error bodies
ENV_NAME = "OSTACK_TEST_LLM_KEY"


# --------------------------------------------------------------------------
# fake server
# --------------------------------------------------------------------------


class Reply:
    def __init__(
        self,
        status: int = 200,
        body: Any = b"",
        headers: Optional[Dict[str, str]] = None,
        delay: float = 0.0,
    ) -> None:
        if not isinstance(body, bytes):
            body = json.dumps(body).encode("utf-8")
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.delay = delay


class FakeServer:
    """Records every request and answers with the queued replies in order."""

    def __init__(self) -> None:
        self.replies: List[Reply] = []
        self.requests: List[Dict[str, Any]] = []
        self.release = threading.Event()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                server.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "raw": raw,
                        "body": json.loads(raw) if raw else None,
                    }
                )
                reply = server.replies.pop(0) if server.replies else Reply(500)
                if reply.delay:
                    server.release.wait(reply.delay)
                self.send_response(reply.status)
                for key, value in reply.headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(reply.body)))
                self.end_headers()
                self.wfile.write(reply.body)

            do_POST = _handle  # noqa: N815
            do_GET = _handle  # noqa: N815

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server() -> Iterator[FakeServer]:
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


def _ok(message: Dict[str, Any], usage: Any = None) -> Reply:
    body: Dict[str, Any] = {"id": "x", "choices": [{"index": 0, "message": message}]}
    if usage is not None:
        body["usage"] = usage
    return Reply(200, body)


def _provider(base: str, key: Optional[str] = FAKE_KEY, **kw: Any) -> OpenAICompatProvider:
    return OpenAICompatProvider(base_url=base + "/v1", model="example-model", api_key=key, **kw)


def _cfg(base: str, **kw: Any) -> AgentConfig:
    values: Dict[str, Any] = {
        "provider": "openai-compat",
        "base_url": base + "/v1",
        "model": "example-model",
        "api_key_env": ENV_NAME,
    }
    values.update(kw)
    return AgentConfig(**values)


HELLO = [Message(role="user", content="hello")]


# --------------------------------------------------------------------------
# 1. construction from config, key handling
# --------------------------------------------------------------------------


def test_is_a_provider(server: FakeServer) -> None:
    provider = OpenAICompatProvider.from_config(_cfg(server.base), {ENV_NAME: FAKE_KEY})
    assert isinstance(provider, Provider)


def test_module_does_not_import_os() -> None:
    names = _imported_modules(PROVIDERS_PKG / "openai_compat.py")
    assert not any(name.split(".")[0] == "os" for name in names)


@pytest.mark.parametrize("provider", ["claude-code", "other"])
def test_wrong_provider_value_error(provider: str) -> None:
    cfg = AgentConfig(provider=provider)
    with pytest.raises(ValueError):
        OpenAICompatProvider.from_config(cfg, {})


def test_from_config_type_checked() -> None:
    with pytest.raises(TypeError):
        OpenAICompatProvider.from_config({"provider": "openai-compat"}, {})  # type: ignore[arg-type]


@pytest.mark.parametrize("environ", [{}, {ENV_NAME: ""}, {"OTHER_NAME": FAKE_KEY}])
def test_missing_key_names_env_var_only(server: FakeServer, environ: Dict[str, str]) -> None:
    with pytest.raises(ProviderError) as info:
        OpenAICompatProvider.from_config(_cfg(server.base), environ)
    assert str(info.value) == f"openai-compat: environment variable {ENV_NAME} is not set or empty"
    assert FAKE_KEY not in str(info.value)
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_key_with_invalid_characters_not_echoed(server: FakeServer) -> None:
    bad = FAKE_KEY + "\r\nX-Evil: 1"
    with pytest.raises(ProviderError) as info:
        OpenAICompatProvider.from_config(_cfg(server.base), {ENV_NAME: bad})
    assert FAKE_KEY not in str(info.value)
    assert ENV_NAME in str(info.value)


def test_invalid_api_key_env_name_not_echoed(server: FakeServer) -> None:
    # A hand-built AgentConfig holding a pasted key instead of a NAME.
    cfg = _cfg(server.base, api_key_env=FAKE_KEY)
    with pytest.raises(ProviderError) as info:
        OpenAICompatProvider.from_config(cfg, {FAKE_KEY: "x"})
    assert str(info.value) == "openai-compat: invalid api_key_env"


def test_os_credentials_env_refused(server: FakeServer) -> None:
    cfg = _cfg(server.base, api_key_env="OS_PASSWORD")
    with pytest.raises(ProviderError):
        OpenAICompatProvider.from_config(cfg, {"OS_PASSWORD": FAKE_SECRET})


def test_key_sent_as_bearer(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "hi"}))
    provider = OpenAICompatProvider.from_config(_cfg(server.base), {ENV_NAME: FAKE_KEY})
    list(provider.stream(HELLO, ()))
    assert server.requests[0]["headers"]["authorization"] == "Bearer " + FAKE_KEY


def test_no_api_key_env_no_authorization_header(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "hi"}))
    cfg = _cfg(server.base, api_key_env=None)
    provider = OpenAICompatProvider.from_config(cfg, {ENV_NAME: FAKE_KEY})
    list(provider.stream(HELLO, ()))
    assert "authorization" not in server.requests[0]["headers"]


def test_timeout_from_config(server: FakeServer) -> None:
    provider = OpenAICompatProvider.from_config(
        _cfg(server.base, timeout_s=42), {ENV_NAME: FAKE_KEY}
    )
    assert provider._timeout == 42


# --------------------------------------------------------------------------
# 2. base_url re-validation and request URL
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://llm.example.com/v1",  # http only for loopback
        "ftp://127.0.0.1/v1",
        "file:///etc/passwd",
        "https://user:pw@llm.example.com/v1",
        "https://llm.example.com/v1?key=abc",
        "https://llm.example.com/v1#frag",
        "http://[::ffff:127.0.0.1]/v1",
        "",
        None,
        42,
    ],
)
def test_base_url_rechecked(url: Any) -> None:
    with pytest.raises(ValueError) as info:
        OpenAICompatProvider(base_url=url, model="m")
    assert str(info.value) == "openai-compat: invalid base_url"
    assert info.value.__cause__ is None and info.value.__context__ is None


def test_base_url_check_reuses_config_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[Any] = []

    def fake(value: Any) -> str:
        seen.append(value)
        return value

    monkeypatch.setattr(openai_compat, "check_agent_base_url", fake)
    OpenAICompatProvider(base_url="https://llm.example.com/v1", model="m")
    assert seen == ["https://llm.example.com/v1"]
    source = (PROVIDERS_PKG / "openai_compat.py").read_text(encoding="utf-8")
    assert "urlsplit(base_url).scheme" in source  # only the scheme is read here
    assert "is_loopback" not in source and "ipaddress" not in source


@pytest.mark.parametrize(
    "url",
    [
        "https://llm.example.com/v1",
        "https://llm.example.com:8443/openai/v1",
        "http://127.0.0.1:8000/v1",
        "http://localhost/v1",
        "http://[::1]:8080",
    ],
)
def test_valid_base_urls(url: str) -> None:
    OpenAICompatProvider(base_url=url, model="m")


@pytest.mark.parametrize("suffix", ["/v1", "/v1/", "/v1//"])
def test_request_url(server: FakeServer, suffix: str) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "hi"}))
    provider = OpenAICompatProvider(base_url=server.base + suffix, model="m")
    list(provider.stream(HELLO, ()))
    assert server.requests[0]["method"] == "POST"
    assert server.requests[0]["path"] == "/v1/chat/completions"


def test_request_url_without_path(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "hi"}))
    list(OpenAICompatProvider(base_url=server.base, model="m").stream(HELLO, ()))
    assert server.requests[0]["path"] == "/chat/completions"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"model": ""},
        {"model": None},
        {"api_key": ""},
        {"api_key": "has space"},
        {"api_key": "line\nbreak"},
        {"api_key": 5},
        {"timeout_s": 0},
        {"timeout_s": -1},
        {"timeout_s": float("nan")},
        {"timeout_s": float("inf")},
        {"timeout_s": True},
        {"timeout_s": "10"},
    ],
)
def test_constructor_rejects_bad_values(kwargs: Dict[str, Any]) -> None:
    values: Dict[str, Any] = {"base_url": "https://llm.example.com/v1", "model": "m"}
    values.update(kwargs)
    with pytest.raises(ValueError) as info:
        OpenAICompatProvider(**values)
    assert "has space" not in str(info.value) and "break" not in str(info.value)


# --------------------------------------------------------------------------
# 3. request body
# --------------------------------------------------------------------------


def test_request_body_exact(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "done"}))
    skill_spec = ToolSpec(
        name="load_skill",
        description="Load a skill.",
        parameters={"type": "object", "properties": {"name": {"enum": ("a", "b")}}},
    )
    messages = [
        Message(role="system", content="You are read-only."),
        Message(role="user", content="Is the cloud healthy?"),
        Message(
            role="assistant",
            content="",
            tool_calls=(
                ToolCall(id="call_1", name="ostack", arguments={"argv": ["detect"]}),
                ToolCall(id="call_2", name="load_skill", arguments={"name": "openstack-rca"}),
            ),
        ),
        Message(role="tool", content="exit_code: 0\nplatform: rhosp", tool_call_id="call_1"),
        Message(role="tool", content="exit_code: 0\n# skill", tool_call_id="call_2"),
        Message(
            role="assistant",
            content="Checking more.",
            tool_calls=(ToolCall(id="call_3", name="ostack", arguments={"argv": ["cp-health"]}),),
        ),
        Message(role="tool", content="exit_code: 0\nok", tool_call_id="call_3"),
        Message(role="assistant", content="All good."),
        Message(role="user", content="Thanks"),
    ]
    provider = _provider(server.base)
    provider.complete(messages, (ostack_tool_spec(), skill_spec))
    expected = {
        "model": "example-model",
        "messages": [
            {"role": "system", "content": "You are read-only."},
            {"role": "user", "content": "Is the cloud healthy?"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "ostack", "arguments": '{"argv":["detect"]}'},
                    },
                    {
                        "id": "call_2",
                        "type": "function",
                        "function": {
                            "name": "load_skill",
                            "arguments": '{"name":"openstack-rca"}',
                        },
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "exit_code: 0\nplatform: rhosp"},
            {"role": "tool", "tool_call_id": "call_2", "content": "exit_code: 0\n# skill"},
            {
                "role": "assistant",
                "content": "Checking more.",
                "tool_calls": [
                    {
                        "id": "call_3",
                        "type": "function",
                        "function": {"name": "ostack", "arguments": '{"argv":["cp-health"]}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_3", "content": "exit_code: 0\nok"},
            {"role": "assistant", "content": "All good."},
            {"role": "user", "content": "Thanks"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "ostack",
                    "description": ostack_tool_spec().description,
                    "parameters": {
                        "type": "object",
                        "properties": {"argv": {"type": "array", "items": {"type": "string"}}},
                        "required": ["argv"],
                        "additionalProperties": False,
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "load_skill",
                    "description": "Load a skill.",
                    "parameters": {
                        "type": "object",
                        "properties": {"name": {"enum": ["a", "b"]}},
                    },
                },
            },
        ],
        "stream": False,
    }
    assert server.requests[0]["body"] == expected


def test_tool_parameters_are_plain_copies() -> None:
    spec = ostack_tool_spec()
    body = openai_compat.build_request_body("m", (), (spec,))
    params = body["tools"][0]["function"]["parameters"]
    assert type(params) is dict and params == dict(spec.parameters)
    assert params is not spec.parameters
    params["properties"]["argv"]["type"] = "changed"
    assert spec.parameters["properties"]["argv"]["type"] == "array"


def test_unserializable_arguments_become_empty_object() -> None:
    call = ToolCall(id="c", name="ostack", arguments={"argv": object()})
    message = Message(role="assistant", content="", tool_calls=(call,))
    body = openai_compat.build_request_body("m", (message,), ())
    assert body["messages"][0]["tool_calls"][0]["function"]["arguments"] == "{}"


# --------------------------------------------------------------------------
# 4. headers
# --------------------------------------------------------------------------


def test_headers(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "hi"}))
    list(_provider(server.base).stream(HELLO, ()))
    headers = server.requests[0]["headers"]
    assert headers["content-type"] == "application/json"
    assert headers["authorization"] == "Bearer " + FAKE_KEY
    agent = headers["user-agent"]
    assert agent.startswith("ostack-agent/")
    assert socket.gethostname() not in agent
    assert "python" not in agent.lower()


def test_no_key_no_authorization(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "hi"}))
    list(_provider(server.base, key=None).stream(HELLO, ()))
    assert "authorization" not in server.requests[0]["headers"]


# --------------------------------------------------------------------------
# 5. response parsing
# --------------------------------------------------------------------------


def test_text_and_usage(server: FakeServer) -> None:
    server.replies.append(
        _ok(
            {"role": "assistant", "content": "The cloud is healthy."},
            usage={"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
        )
    )
    events = list(_provider(server.base).stream(HELLO, ()))
    assert events == [TextDelta("The cloud is healthy."), Usage(12, 5)]


def test_tool_calls(server: FakeServer) -> None:
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_a",
                "type": "function",
                "function": {"name": "ostack", "arguments": '{"argv": ["detect"]}'},
            },
            {
                "id": "call_b",
                "type": "function",
                "function": {"name": "load_skill", "arguments": '{"name": "openstack-rca"}'},
            },
        ],
    }
    server.replies.append(_ok(message))
    events = list(_provider(server.base).stream(HELLO, ()))
    assert events == [
        ToolCall("call_a", "ostack", {"argv": ["detect"]}),
        ToolCall("call_b", "load_skill", {"name": "openstack-rca"}),
    ]
    assert all(type(event.arguments) is dict for event in events)


def test_text_before_tool_calls(server: FakeServer) -> None:
    message = {
        "role": "assistant",
        "content": "Let me check.",
        "tool_calls": [{"id": "c", "function": {"name": "ostack", "arguments": "{}"}}],
    }
    server.replies.append(_ok(message, usage={"prompt_tokens": 1, "completion_tokens": 2}))
    events = list(_provider(server.base).stream(HELLO, ()))
    assert events == [TextDelta("Let me check."), ToolCall("c", "ostack", {}), Usage(1, 2)]


@pytest.mark.parametrize(
    "arguments",
    [
        "not json",
        "[1, 2]",
        '"string"',
        "42",
        "null",
        "",
        None,
        {"argv": ["detect"]},  # must be a JSON string
        "[" * 100000 + "]" * 100000,
        json.dumps({"argv": ["x" * MAX_ARGUMENTS_CHARS]}),
    ],
)
def test_bad_arguments_become_empty(server: FakeServer, arguments: Any) -> None:
    message = {
        "role": "assistant",
        "tool_calls": [{"id": "c", "function": {"name": "ostack", "arguments": arguments}}],
    }
    server.replies.append(_ok(message))
    events = list(_provider(server.base).stream(HELLO, ()))
    assert events == [ToolCall("c", "ostack", {})]


def test_arguments_at_limit_are_decoded() -> None:
    value = "x" * (MAX_ARGUMENTS_CHARS - len('{"a":""}'))
    raw = json.dumps({"a": value}, separators=(",", ":"))
    assert len(raw) == MAX_ARGUMENTS_CHARS
    assert openai_compat._decode_arguments(raw) == {"a": value}
    assert openai_compat._decode_arguments(raw + " ") == {}


@pytest.mark.parametrize(
    "usage, expected",
    [
        ({"prompt_tokens": 3, "completion_tokens": 4}, Usage(3, 4)),
        ({"prompt_tokens": -1, "completion_tokens": 4}, Usage(0, 4)),
        ({"prompt_tokens": True, "completion_tokens": False}, Usage(0, 0)),
        ({"prompt_tokens": 1.5, "completion_tokens": "7"}, Usage(0, 0)),
        ({"prompt_tokens": None}, Usage(0, 0)),
        ({}, Usage(0, 0)),
    ],
)
def test_usage_values(server: FakeServer, usage: Dict[str, Any], expected: Usage) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "x"}, usage=usage))
    events = list(_provider(server.base).stream(HELLO, ()))
    assert events == [TextDelta("x"), expected]


def test_empty_content_and_no_usage(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": ""}))
    assert list(_provider(server.base).stream(HELLO, ())) == []


def test_usage_not_a_dict_is_ignored(server: FakeServer) -> None:
    server.replies.append(_ok({"role": "assistant", "content": "x"}, usage=[1, 2]))
    assert list(_provider(server.base).stream(HELLO, ())) == [TextDelta("x")]


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"\xff\xfe",
        b"[" * 100000 + b"]" * 100000,
        b"",
        json.dumps([]).encode(),
        json.dumps({}).encode(),
        json.dumps({"choices": []}).encode(),
        json.dumps({"choices": {}}).encode(),
        json.dumps({"choices": ["x"]}).encode(),
        json.dumps({"choices": [{}]}).encode(),
        json.dumps({"choices": [{"message": "hi"}]}).encode(),
        json.dumps({"choices": [{"message": {"content": 5}}]}).encode(),
        json.dumps({"choices": [{"message": {"content": ["a"]}}]}).encode(),
        json.dumps({"choices": [{"message": {"tool_calls": {}}}]}).encode(),
        json.dumps({"choices": [{"message": {"tool_calls": ["x"]}}]}).encode(),
        json.dumps({"choices": [{"message": {"tool_calls": [{"id": "c"}]}}]}).encode(),
        json.dumps(
            {"choices": [{"message": {"tool_calls": [{"id": 1, "function": {"name": "o"}}]}}]}
        ).encode(),
        json.dumps(
            {"choices": [{"message": {"tool_calls": [{"id": "c", "function": {"name": 1}}]}}]}
        ).encode(),
        json.dumps({"error": {"message": FAKE_SECRET}}).encode(),
    ],
)
def test_invalid_response(server: FakeServer, body: bytes) -> None:
    server.replies.append(Reply(200, body))
    with pytest.raises(ProviderError) as info:
        list(_provider(server.base).stream(HELLO, ()))
    assert str(info.value) == "openai-compat: invalid response"
    assert info.value.__cause__ is None and info.value.__context__ is None


# --------------------------------------------------------------------------
# 6. transport limits
# --------------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_not_followed(server: FakeServer, other_server: FakeServer, status: int) -> None:
    target = other_server.base + "/v1/chat/completions"
    server.replies.append(Reply(status, b"", headers={"Location": target}))
    other_server.replies.append(_ok({"role": "assistant", "content": "redirected"}))
    with pytest.raises(ProviderError) as info:
        list(_provider(server.base).stream(HELLO, ()))
    assert str(info.value) == f"openai-compat: redirect not followed (HTTP {status})"
    assert other_server.requests == []
    assert len(server.requests) == 1


def test_tls_context_verifies(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = OpenAICompatProvider(base_url="https://llm.example.com/v1", model="m")
    opener = provider._opener()
    https = [h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert len(https) == 1
    context = https[0]._context
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert not any(
        isinstance(h, urllib.request.HTTPRedirectHandler)
        and type(h) is urllib.request.HTTPRedirectHandler
        for h in opener.handlers
    )


def test_tls_source_never_disables_verification() -> None:
    source = (PROVIDERS_PKG / "openai_compat.py").read_text(encoding="utf-8")
    assert "ssl.create_default_context()" in source
    for bad in ("CERT_NONE", "check_hostname", "_create_unverified_context", "verify_mode"):
        assert bad not in source


def test_https_uses_default_proxy_handling_http_loopback_none(
    monkeypatch: pytest.MonkeyPatch, server: FakeServer, other_server: FakeServer
) -> None:
    # A proxy configured in the environment is never used for loopback http.
    monkeypatch.setenv("http_proxy", other_server.base)
    monkeypatch.setenv("no_proxy", "")
    server.replies.append(_ok({"role": "assistant", "content": "hi"}))
    list(_provider(server.base).stream(HELLO, ()))
    assert len(server.requests) == 1 and other_server.requests == []


@pytest.mark.parametrize(
    "timeout_s, expected",
    [(0.001, 1.0), (1, 1.0), (30, 30.0), (300, 300.0), (600, 300.0), (1800, 300.0)],
)
def test_socket_timeout(timeout_s: float, expected: float) -> None:
    assert socket_timeout(timeout_s) == expected
    provider = OpenAICompatProvider(
        base_url="https://llm.example.com/v1", model="m", timeout_s=timeout_s
    )
    assert provider._timeout == expected


def test_timeout_passed_to_open(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[Any] = []

    class FakeOpener:
        def open(self, request: Any, timeout: Any = None) -> Any:
            seen.append(timeout)
            raise TimeoutError("timed out " + FAKE_SECRET)

    provider = OpenAICompatProvider(base_url="https://llm.example.com/v1", model="m", timeout_s=900)
    monkeypatch.setattr(provider, "_opener", lambda: FakeOpener())
    with pytest.raises(ProviderError) as info:
        list(provider.stream(HELLO, ()))
    assert seen == [300.0]
    assert str(info.value) == "openai-compat: request failed (TimeoutError)"


def test_socket_timeout_real(server: FakeServer) -> None:
    server.replies.append(Reply(200, b"{}", delay=5))
    provider = _provider(server.base, timeout_s=1)
    with pytest.raises(ProviderError) as info:
        list(provider.stream(HELLO, ()))
    assert str(info.value).startswith("openai-compat: request failed (")
    assert "timeout" in str(info.value).lower() or "Timeout" in str(info.value)


def test_response_at_limit_is_read(server: FakeServer) -> None:
    prefix = b'{"choices":[{"message":{"content":"ok"}}],"pad":"'
    pad = MAX_RESPONSE_BYTES - len(prefix) - 2
    server.replies.append(Reply(200, prefix + b"x" * pad + b'"}'))
    events = list(_provider(server.base).stream(HELLO, ()))
    assert events == [TextDelta("ok")]


def test_response_too_large(server: FakeServer) -> None:
    prefix = b'{"choices":[{"message":{"content":"ok"}}],"pad":"'
    pad = MAX_RESPONSE_BYTES - len(prefix) - 1
    server.replies.append(Reply(200, prefix + b"x" * pad + b'"}'))
    with pytest.raises(ProviderError) as info:
        list(_provider(server.base).stream(HELLO, ()))
    assert str(info.value) == "openai-compat: response too large"


def test_read_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: List[Any] = []

    class FakeResponse:
        def __enter__(self) -> "FakeResponse":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, size: Any = None) -> bytes:
            sizes.append(size)
            return b"x" * (MAX_RESPONSE_BYTES + 1)

    class FakeOpener:
        def open(self, request: Any, timeout: Any = None) -> Any:
            return FakeResponse()

    provider = OpenAICompatProvider(base_url="https://llm.example.com/v1", model="m")
    monkeypatch.setattr(provider, "_opener", lambda: FakeOpener())
    with pytest.raises(ProviderError) as info:
        provider.complete(HELLO, ())
    assert str(info.value) == "openai-compat: response too large"
    # Read in bounded chunks; stops at the first read past the limit.
    assert sizes == [openai_compat.READ_CHUNK_BYTES]


# --------------------------------------------------------------------------
# 7. errors never leak key, URL or body
# --------------------------------------------------------------------------


def _assert_clean(exc: BaseException, base_url: str) -> None:
    for text in (str(exc), repr(exc)):
        assert FAKE_KEY not in text
        assert FAKE_SECRET not in text
        assert base_url not in text
        assert "127.0.0.1" not in text
    assert exc.__cause__ is None
    assert exc.__context__ is None


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500, 502, 503])
def test_http_error_status_only(server: FakeServer, status: int) -> None:
    body = {"error": {"message": f"bad key {FAKE_KEY} password {FAKE_SECRET}"}}
    server.replies.append(Reply(status, body))
    with pytest.raises(ProviderError) as info:
        list(_provider(server.base).stream(HELLO, ()))
    assert str(info.value) == f"openai-compat: HTTP {status}"
    _assert_clean(info.value, server.base)


def test_connection_refused() -> None:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    base = f"http://127.0.0.1:{port}/{FAKE_SECRET}"
    provider = OpenAICompatProvider(base_url=base, model="m", api_key=FAKE_KEY)
    with pytest.raises(ProviderError) as info:
        list(provider.stream(HELLO, ()))
    assert str(info.value) == "openai-compat: request failed (ConnectionRefusedError)"
    _assert_clean(info.value, base)


@pytest.mark.parametrize(
    "exc, name",
    [
        (ssl.SSLError(1, f"certificate verify failed {FAKE_SECRET}"), "SSLError"),
        (urllib.error.URLError(f"weird {FAKE_SECRET}"), "URLError"),
        (
            urllib.error.URLError(ssl.SSLCertVerificationError(FAKE_SECRET)),
            "SSLCertVerificationError",
        ),
        (socket.timeout(FAKE_SECRET), socket.timeout.__name__),
        (OSError(FAKE_SECRET), "OSError"),
        (ValueError(f"Invalid header value {FAKE_KEY}"), "ValueError"),
    ],
)
def test_transport_errors_type_name_only(
    monkeypatch: pytest.MonkeyPatch, exc: BaseException, name: str
) -> None:
    class FakeOpener:
        def open(self, request: Any, timeout: Any = None) -> Any:
            raise exc

    base = f"https://llm.example.com/{FAKE_SECRET}/v1"
    provider = OpenAICompatProvider(base_url=base, model="m", api_key=FAKE_KEY)
    monkeypatch.setattr(provider, "_opener", lambda: FakeOpener())
    with pytest.raises(ProviderError) as info:
        list(provider.stream(HELLO, ()))
    assert str(info.value) == f"openai-compat: request failed ({name})"
    _assert_clean(info.value, base)


def test_keyboard_interrupt_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeOpener:
        def open(self, request: Any, timeout: Any = None) -> Any:
            raise KeyboardInterrupt

    provider = OpenAICompatProvider(base_url="https://llm.example.com/v1", model="m")
    monkeypatch.setattr(provider, "_opener", lambda: FakeOpener())
    with pytest.raises(KeyboardInterrupt):
        list(provider.stream(HELLO, ()))


def test_repr_hides_key_and_url(server: FakeServer) -> None:
    base = server.base + "/" + FAKE_SECRET
    provider = OpenAICompatProvider(base_url=base, model="example-model", api_key=FAKE_KEY)
    text = repr(provider) + str(provider)
    assert FAKE_KEY not in text and FAKE_SECRET not in text and "127.0.0.1" not in text
    assert "example-model" in repr(provider)


def test_invalid_response_does_not_echo_body(server: FakeServer) -> None:
    server.replies.append(Reply(200, f"<html>{FAKE_SECRET} {FAKE_KEY}</html>".encode()))
    with pytest.raises(ProviderError) as info:
        list(_provider(server.base).stream(HELLO, ()))
    _assert_clean(info.value, server.base)


# --------------------------------------------------------------------------
# 8. end-to-end with run_turn
# --------------------------------------------------------------------------


def test_run_turn_end_to_end(server: FakeServer) -> None:
    server.replies.append(
        _ok(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_detect",
                        "type": "function",
                        "function": {"name": "ostack", "arguments": '{"argv": ["detect"]}'},
                    }
                ],
            },
            usage={"prompt_tokens": 100, "completion_tokens": 10},
        )
    )
    server.replies.append(
        _ok(
            {"role": "assistant", "content": "This is RHOSP 17.1."},
            usage={"prompt_tokens": 150, "completion_tokens": 8},
        )
    )
    ran: List[Any] = []

    def runner(argv: Any) -> ToolResult:
        ran.append(argv)
        return ToolResult(exit_code=0, output="platform: rhosp")

    provider = OpenAICompatProvider.from_config(_cfg(server.base), {ENV_NAME: FAKE_KEY})
    result = run_turn(
        provider,
        [Message(role="user", content="Which platform is this?")],
        max_steps=5,
        timeout_s=60,
        tool_runner=runner,
    )
    assert result.stop_reason == "done", result.error
    assert result.text == "This is RHOSP 17.1."
    assert result.steps == 2
    assert result.usage == Usage(250, 18)
    assert ran == [["detect"]]
    assert len(server.requests) == 2
    second = server.requests[1]["body"]["messages"]
    assert second[1]["tool_calls"][0]["id"] == "call_detect"
    assert second[2] == {
        "role": "tool",
        "tool_call_id": "call_detect",
        "content": "exit_code: 0\nplatform: rhosp",
    }
    for request in server.requests:
        assert request["headers"]["authorization"] == "Bearer " + FAKE_KEY
        assert FAKE_KEY.encode() not in request["raw"]
    assert FAKE_KEY not in repr(result)
    assert FAKE_KEY not in render_markdown(result.messages)


def test_run_turn_provider_error_is_type_only(server: FakeServer) -> None:
    server.replies.append(Reply(401, {"error": FAKE_SECRET}))
    provider = OpenAICompatProvider.from_config(_cfg(server.base), {ENV_NAME: FAKE_KEY})
    result = run_turn(provider, HELLO, max_steps=2, timeout_s=60, tool_runner=lambda a: None)
    assert result.stop_reason == "error"
    assert result.error == "provider error (ProviderError)"
    assert FAKE_SECRET not in repr(result) and FAKE_KEY not in repr(result)


# --------------------------------------------------------------------------
# 9. isolation
# --------------------------------------------------------------------------

_FORBIDDEN_MODULES = {"subprocess", "os", "shlex", "pty", "multiprocessing", "pexpect"}
_FORBIDDEN_CALLS = {"exec", "eval", "system", "popen", "__import__", "compile", "spawn"}


def _providers_files() -> List[Path]:
    files = sorted(PROVIDERS_PKG.rglob("*.py"))
    assert len(files) >= 2
    return files


def test_providers_never_start_processes() -> None:
    for path in _providers_files():
        for name in _imported_modules(path):
            assert name.split(".")[0] not in _FORBIDDEN_MODULES, (path.name, name)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                assert called not in _FORBIDDEN_CALLS, (path.name, called)
                assert not called.startswith(("exec", "spawn", "popen")), (path.name, called)
                assert all(kw.arg != "shell" for kw in node.keywords), path.name
        text = path.read_text(encoding="utf-8")
        assert "subprocess" not in text and "os.system" not in text


def test_providers_import_only_allowed_modules() -> None:
    allowed = {
        "contextlib",
        "dataclasses",
        "json",
        "math",
        "ssl",
        "time",
        "urllib",
        "typing",
        "ostack_agent",
    }
    for path in _providers_files():
        for name in _imported_modules(path):
            assert name.split(".")[0] in allowed, (path.name, name)
            assert "agent_cli" not in name and "export" not in name, (path.name, name)


def _imports_providers(name: str) -> bool:
    if name.startswith("."):
        bare = name.lstrip(".")
        return bare == "providers" or bare.startswith("providers.")
    return name == "ostack_agent.providers" or name.startswith("ostack_agent.providers.")


def test_providers_import_matcher() -> None:
    assert _imports_providers("ostack_agent.providers")
    assert _imports_providers("ostack_agent.providers.openai_compat")
    assert _imports_providers(".providers")
    assert _imports_providers("..providers.openai_compat")
    assert not _imports_providers("ostack_agent.providers_x")
    assert not _imports_providers("ostack_agent.agent.provider")
    assert not _imports_providers(".provider")


def test_no_other_module_imports_providers() -> None:
    # Read tool modules and the agent package never import providers/.
    offenders = []
    checked = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        # claude_runner.py runs the claude-code provider's process; it is
        # itself never imported by read tool modules, agent/ or providers/
        # (tests/test_claude_runner.py).
        # agent_app.py (`ostack-agent ask`) builds the openai-compat provider;
        # only agent_cli.py imports it (tests/test_agent_app.py).
        if rel.startswith("providers/") or rel in ("claude_runner.py", "agent_app.py"):
            continue
        checked.add(rel)
        for name in _imported_modules(path):
            if _imports_providers(name):
                offenders.append((rel, name))
        if "ostack_agent.providers" in path.read_text(encoding="utf-8"):
            offenders.append((rel, "string reference"))
    assert offenders == []
    for required in (
        "cli.py",
        "config.py",
        "normalize.py",
        "cphealth.py",
        "readonly.py",
        "redact.py",
        "launcher.py",
        "detect.py",
        "api/client.py",
        "platform/base.py",
        "agent/loop.py",
        "agent/provider.py",
        "agent_cli.py",
    ):
        assert required in checked


def test_agent_package_has_no_network_imports() -> None:
    for path in sorted((PKG / "agent").rglob("*.py")):
        for name in _imported_modules(path):
            top = name.split(".")[0]
            assert top not in ("http", "urllib", "socket", "ssl"), (path.name, name)


def test_no_new_dependencies() -> None:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    start = text.index("dependencies = [")
    deps = text[start : text.index("]", start)]
    names = [line.strip().strip('",') for line in deps.splitlines()[1:]]
    names = [n.split(">")[0] for n in names if n and not n.startswith("#")]
    assert names == ["typer", "pyyaml", "openstacksdk", "keystoneauth1"]


def test_no_events_beyond_contract() -> None:
    events: Tuple[Any, ...] = tuple(openai_compat.parse_response({"choices": [{"message": {}}]}))
    assert events == ()
