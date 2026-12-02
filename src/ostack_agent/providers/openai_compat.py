"""``openai-compat`` provider: ``POST {base_url}/chat/completions``.

:class:`OpenAICompatProvider` maps the provider-neutral conversation
(:class:`~ostack_agent.agent.provider.Message`, ``ToolSpec``) to an
OpenAI-compatible chat completions request.

- :meth:`~OpenAICompatProvider.complete` sends ``"stream": false`` and turns
  the single JSON response into events: one ``TextDelta`` (the message text),
  one ``ToolCall`` per requested tool call and one ``Usage``.
- :meth:`~OpenAICompatProvider.stream` sends ``"stream": true`` (with
  ``stream_options.include_usage``) and parses the server-sent events: every
  non-empty text delta is yielded at once; tool calls are merged per
  ``index`` and yielded only after ``data: [DONE]`` (a cut stream never
  produces a half-built tool call), followed by one ``Usage`` when the server
  sent one. A server that ignores ``stream`` and answers
  ``application/json`` is parsed like :meth:`complete`.

Transport limits (stdlib ``urllib`` only):

- ``base_url`` is re-checked with the config helper (https, or http only for
  a loopback host); http (loopback) requests never go through a proxy, https
  requests use urllib's default proxy handling (``https_proxy``/``no_proxy``);
- redirects are never followed (urllib would forward ``Authorization`` to the
  redirect target);
- TLS uses ``ssl.create_default_context()`` (certificate and host name
  verification on);
- socket timeout ``min(timeout_s, 300)``, at least 1 second, per socket
  operation; on top of it the whole request (connect and every read) has a
  total deadline of the same length, measured with an injectable monotonic
  clock and checked around every read;
- the response body is read in chunks up to :data:`MAX_RESPONSE_BYTES`; one
  server-sent event line is at most :data:`MAX_SSE_LINE_BYTES`.

Errors are :class:`~ostack_agent.agent.provider.ProviderError` with a fixed
message (an HTTP status or an exception type name at most): never the key,
the full ``base_url`` (its path may hold a key) or the response body. They
are raised outside ``except`` blocks, so no exception is chained.
"""

import contextlib
import json
import math
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence

from ostack_agent import __version__
from ostack_agent.agent.provider import (
    ROLE_ASSISTANT,
    ROLE_TOOL,
    Event,
    Message,
    Provider,
    ProviderError,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from ostack_agent.config import (
    AgentConfig,
    ConfigError,
    check_agent_api_key_env,
    check_agent_base_url,
)

PROVIDER_NAME = "openai-compat"
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_ARGUMENTS_CHARS = 64 * 1024
MAX_SSE_LINE_BYTES = 1024 * 1024
MAX_TOOL_CALL_INDEX = 15
MAX_TOKEN_COUNT = 2**31 - 1
READ_CHUNK_BYTES = 64 * 1024
SOCKET_TIMEOUT_CAP_S = 300.0
SOCKET_TIMEOUT_MIN_S = 1.0
USER_AGENT = f"ostack-agent/{__version__}"

INVALID_RESPONSE = "openai-compat: invalid response"
STREAM_ENDED_EARLY = "openai-compat: stream ended early"
PROVIDER_REPORTED_ERROR = "openai-compat: provider reported an error"
TIMED_OUT = "openai-compat: timed out"
RESPONSE_TOO_LARGE = "openai-compat: response too large"
HTTP_ERROR = "openai-compat: HTTP {status}"
REDIRECT_REFUSED = "openai-compat: redirect not followed (HTTP {status})"
REQUEST_FAILED = "openai-compat: request failed ({name})"
INVALID_BASE_URL = "openai-compat: invalid base_url"
INVALID_API_KEY_ENV = "openai-compat: invalid api_key_env"
MISSING_KEY = "openai-compat: environment variable {name} is not set or empty"
INVALID_KEY = "openai-compat: the key in environment variable {name} has invalid characters"

_REDIRECT_CODES = (301, 302, 303, 307, 308)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: the 3xx reaches the caller as an ``HTTPError``."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _valid_key(key: str) -> bool:
    # Printable ASCII without spaces: anything else could break or inject
    # into the Authorization header (http.client would echo it in an error).
    return all("!" <= char <= "~" for char in key)


def _plain(value: Any) -> Any:
    """Plain JSON data copy (``Mapping`` -> ``dict``, tuple/list -> ``list``)."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _tool_payload(spec: ToolSpec) -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": _plain(spec.parameters),
        },
    }


def _arguments_json(arguments: Mapping[str, Any]) -> str:
    try:
        return json.dumps(_plain(arguments), separators=(",", ":"))
    except (TypeError, ValueError):
        return "{}"


def _message_payload(message: Message) -> Dict[str, Any]:
    if message.role == ROLE_TOOL:
        return {
            "role": ROLE_TOOL,
            "tool_call_id": message.tool_call_id or "",
            "content": message.content,
        }
    if message.role == ROLE_ASSISTANT and message.tool_calls:
        return {
            "role": ROLE_ASSISTANT,
            "content": message.content or None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": _arguments_json(call.arguments)},
                }
                for call in message.tool_calls
            ],
        }
    return {"role": message.role, "content": message.content}


def build_request_body(
    model: str, messages: Sequence[Message], tools: Sequence[ToolSpec], *, stream: bool = False
) -> Dict[str, Any]:
    """Return the JSON body of one chat completions request.

    ``stream=True`` asks for server-sent events and a final usage chunk.
    """
    body: Dict[str, Any] = {
        "model": model,
        "messages": [_message_payload(message) for message in messages],
        "tools": [_tool_payload(spec) for spec in tools],
        "stream": bool(stream),
    }
    if stream:
        body["stream_options"] = {"include_usage": True}
    return body


def _count(value: Any) -> int:
    return min(value, MAX_TOKEN_COUNT) if type(value) is int and value >= 0 else 0


def _usage_event(usage: Mapping[str, Any]) -> Usage:
    return Usage(
        input_tokens=_count(usage.get("prompt_tokens")),
        output_tokens=_count(usage.get("completion_tokens")),
    )


def _decode_arguments(raw: Any) -> Dict[str, Any]:
    if type(raw) is not str or len(raw) > MAX_ARGUMENTS_CHARS:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    return value if type(value) is dict else {}


def parse_response(data: Any) -> List[Event]:
    """Turn a decoded chat completions response into events.

    Raises :class:`ProviderError` (``invalid response``) for any other shape.
    """
    error = ProviderError(INVALID_RESPONSE)
    if type(data) is not dict:
        raise error
    choices = data.get("choices")
    if type(choices) is not list or not choices or type(choices[0]) is not dict:
        raise error
    message = choices[0].get("message")
    if type(message) is not dict:
        raise error
    content = message.get("content")
    raw_calls = message.get("tool_calls")
    if (content is not None and type(content) is not str) or (
        raw_calls is not None and type(raw_calls) is not list
    ):
        raise error
    events: List[Event] = []
    if content:
        events.append(TextDelta(text=content))
    for raw in raw_calls or ():
        function = raw.get("function") if type(raw) is dict else None
        if type(function) is not dict:
            raise error
        call_id, name = raw.get("id"), function.get("name")
        if type(call_id) is not str or type(name) is not str:
            raise error
        arguments = _decode_arguments(function.get("arguments"))
        events.append(ToolCall(id=call_id, name=name, arguments=arguments))
    usage = data.get("usage")
    if type(usage) is dict:
        events.append(_usage_event(usage))
    return events


class _PendingCall:
    """One tool call being assembled from stream deltas."""

    __slots__ = ("id", "name", "arguments", "length", "overflow")

    def __init__(self) -> None:
        self.id: Optional[str] = None
        self.name: Optional[str] = None
        self.arguments: List[str] = []
        self.length = 0
        self.overflow = False


def _merge_field(current: Optional[str], value: Any) -> Optional[str]:
    """First string wins; a later different string (or a non-string) is invalid."""
    if value is None:
        return current
    if type(value) is not str or (current is not None and value != current):
        raise ProviderError(INVALID_RESPONSE)
    return value


class StreamState:
    """Accumulate the decoded ``data:`` chunks of one streamed response.

    :meth:`feed` returns the text of one chunk (possibly empty) and merges its
    tool call deltas; :meth:`finish` returns the tool calls (ordered by
    ``index``) and the usage, and is only called after ``data: [DONE]``.
    Every malformed chunk raises :class:`ProviderError` with a fixed message.
    """

    def __init__(self) -> None:
        self._calls: Dict[int, _PendingCall] = {}
        self._usage: Optional[Dict[str, Any]] = None

    def feed(self, data: Any) -> str:
        error = ProviderError(INVALID_RESPONSE)
        if type(data) is not dict:
            raise error
        if data.get("error") is not None:
            raise ProviderError(PROVIDER_REPORTED_ERROR)
        usage = data.get("usage")
        if type(usage) is dict:
            self._usage = usage
        choices = data.get("choices")
        if choices is None or choices == []:
            return ""
        if type(choices) is not list or type(choices[0]) is not dict:
            raise error
        delta = choices[0].get("delta")
        if delta is None:
            return ""
        if type(delta) is not dict:
            raise error
        content = delta.get("content")
        raw_calls = delta.get("tool_calls")
        if (content is not None and type(content) is not str) or (
            raw_calls is not None and type(raw_calls) is not list
        ):
            raise error
        for raw in raw_calls or ():
            self._merge_call(raw)
        return content or ""

    def _merge_call(self, raw: Any) -> None:
        error = ProviderError(INVALID_RESPONSE)
        if type(raw) is not dict:
            raise error
        index = raw.get("index")
        if type(index) is not int or not 0 <= index <= MAX_TOOL_CALL_INDEX:
            raise error
        function = raw.get("function")
        if function is None:
            function = {}
        if type(function) is not dict:
            raise error
        call = self._calls.setdefault(index, _PendingCall())
        call.id = _merge_field(call.id, raw.get("id"))
        call.name = _merge_field(call.name, function.get("name"))
        arguments = function.get("arguments")
        if arguments is None:
            return
        if type(arguments) is not str:
            raise error
        call.length += len(arguments)
        if call.length > MAX_ARGUMENTS_CHARS:
            call.overflow = True
            call.arguments = []
        elif not call.overflow:
            call.arguments.append(arguments)

    def finish(self) -> List[Event]:
        events: List[Event] = []
        for index in sorted(self._calls):
            call = self._calls[index]
            if type(call.id) is not str or type(call.name) is not str:
                raise ProviderError(INVALID_RESPONSE)
            arguments = {} if call.overflow else _decode_arguments("".join(call.arguments))
            events.append(ToolCall(id=call.id, name=call.name, arguments=arguments))
        if self._usage is not None:
            events.append(_usage_event(self._usage))
        return events


def _sse_data(line: bytes) -> Optional[str]:
    """The value of one ``data:`` line, ``None`` for any other line."""
    if line.endswith(b"\r"):
        line = line[:-1]
    if not line.startswith(b"data:"):
        return None  # comment (":"), event:, id:, retry:, blank line
    value = line[5:]
    if value.startswith(b" "):
        value = value[1:]
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        return ""  # not JSON either: reported as an invalid response


def _decode_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return _INVALID


_INVALID = object()


def _is_event_stream(response: Any) -> bool:
    headers = getattr(response, "headers", None)
    value = headers.get("Content-Type", "") if headers is not None else ""
    if not isinstance(value, str):
        return False
    return value.split(";", 1)[0].strip().lower() == "text/event-stream"


def socket_timeout(timeout_s: float) -> float:
    """``min(timeout_s, 300)``, at least 1 second."""
    return max(SOCKET_TIMEOUT_MIN_S, min(float(timeout_s), SOCKET_TIMEOUT_CAP_S))


class OpenAICompatProvider(Provider):
    """OpenAI-compatible chat completions provider (streaming and non-streaming)."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: Optional[str] = None,
        timeout_s: float = 600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        try:
            base_url = check_agent_base_url(base_url)
        except ConfigError:
            base_url = ""
        if not base_url:
            raise ValueError(INVALID_BASE_URL)
        if not isinstance(model, str) or not model:
            raise ValueError("openai-compat: model must be a non-empty string")
        if api_key is not None and (
            not isinstance(api_key, str) or not api_key or not _valid_key(api_key)
        ):
            raise ValueError("openai-compat: api_key must be printable ASCII without spaces")
        if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("openai-compat: timeout_s must be a number above 0")
        if not callable(clock):
            raise ValueError("openai-compat: clock must be callable")
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._scheme = urllib.parse.urlsplit(base_url).scheme
        self._model = model
        self._api_key = api_key
        self._timeout = socket_timeout(timeout_s)
        self._clock = clock

    @classmethod
    def from_config(
        cls, agent_cfg: AgentConfig, environ: Mapping[str, str]
    ) -> "OpenAICompatProvider":
        """Build the provider from a validated ``agent:`` section.

        ``environ`` (normally ``os.environ``) supplies the key named by
        ``api_key_env``; without ``api_key_env`` no Authorization header is
        sent (local models).
        """
        if not isinstance(agent_cfg, AgentConfig):
            raise TypeError("agent_cfg must be an AgentConfig")
        if agent_cfg.provider != PROVIDER_NAME:
            raise ValueError("openai-compat: agent.provider is not openai-compat")
        if agent_cfg.base_url is None or agent_cfg.model is None:
            raise ValueError("openai-compat: agent.base_url and agent.model are required")
        api_key: Optional[str] = None
        if agent_cfg.api_key_env is not None:
            try:
                name = check_agent_api_key_env(agent_cfg.api_key_env)
            except ConfigError:
                name = ""
            if not name:
                raise ProviderError(INVALID_API_KEY_ENV)
            value = environ.get(name)
            if not isinstance(value, str) or not value:
                raise ProviderError(MISSING_KEY.format(name=name))
            if not _valid_key(value):
                raise ProviderError(INVALID_KEY.format(name=name))
            api_key = value
        return cls(
            base_url=agent_cfg.base_url,
            model=agent_cfg.model,
            api_key=api_key,
            timeout_s=agent_cfg.timeout_s,
        )

    def __repr__(self) -> str:
        return f"OpenAICompatProvider(model={self._model!r})"

    def _opener(self) -> urllib.request.OpenerDirector:
        # Loopback http must not be sent to a proxy (the key would leave the
        # host in clear text); https keeps urllib's default proxy handling.
        proxies = urllib.request.ProxyHandler({}) if self._scheme == "http" else None
        handlers: List[urllib.request.BaseHandler] = [
            _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        ]
        if proxies is not None:
            handlers.append(proxies)
        return urllib.request.build_opener(*handlers)

    def _headers(self, accept: str) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": accept,
            "User-Agent": USER_AGENT,
        }
        if self._api_key is not None:
            headers["Authorization"] = "Bearer " + self._api_key
        return headers

    def _deadline(self) -> float:
        return float(self._clock()) + self._timeout

    def _check_deadline(self, deadline: float) -> None:
        if float(self._clock()) > deadline:
            raise ProviderError(TIMED_OUT)

    def _open(self, body: bytes, accept: str, deadline: float) -> Any:
        """Send the request; return the open response (the caller closes it)."""
        # The URL scheme is limited to https (or http for loopback) by
        # check_agent_base_url, so no file:// or other scheme can be opened.
        request = urllib.request.Request(  # noqa: S310 - scheme checked above
            self._url, data=body, headers=self._headers(accept), method="POST"
        )
        failure: Optional[str] = None
        response: Any = None
        try:
            response = self._opener().open(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            status = exc.code if type(exc.code) is int else 0
            with contextlib.suppress(Exception):  # best-effort close of the error body
                exc.close()
            template = REDIRECT_REFUSED if status in _REDIRECT_CODES else HTTP_ERROR
            failure = template.format(status=status)
        except urllib.error.URLError as exc:
            reason = exc.reason
            name = type(reason).__name__ if isinstance(reason, BaseException) else "URLError"
            failure = REQUEST_FAILED.format(name=name)
        except Exception as exc:  # timeout, ssl.SSLError, OSError, http.client errors
            failure = REQUEST_FAILED.format(name=type(exc).__name__)
        if failure is not None:
            raise ProviderError(failure)
        try:
            self._check_deadline(deadline)
        except ProviderError:
            _close(response)
            raise
        return response

    def _read(self, response: Any, deadline: float) -> bytes:
        """One bounded read (at most one socket read when ``read1`` exists)."""
        self._check_deadline(deadline)
        failure: Optional[str] = None
        data: Any = b""
        try:
            read1 = getattr(response, "read1", None)
            data = read1(READ_CHUNK_BYTES) if read1 is not None else response.read(READ_CHUNK_BYTES)
        except Exception as exc:  # timeout, OSError, http.client.IncompleteRead
            failure = REQUEST_FAILED.format(name=type(exc).__name__)
        if failure is not None:
            raise ProviderError(failure)
        if not isinstance(data, bytes):
            raise ProviderError(INVALID_RESPONSE)
        self._check_deadline(deadline)
        return data

    def _read_all(self, response: Any, deadline: float) -> bytes:
        payload = bytearray()
        while True:
            data = self._read(response, deadline)
            if not data:
                return bytes(payload)
            payload += data
            if len(payload) > MAX_RESPONSE_BYTES:
                raise ProviderError(RESPONSE_TOO_LARGE)

    def _lines(self, response: Any, deadline: float) -> Iterator[bytes]:
        """``\n``-terminated lines of the body (without the ``\n``).

        An unterminated last line is dropped (incomplete event).
        """
        buffer = bytearray()
        total = 0
        while True:
            data = self._read(response, deadline)
            if not data:
                return
            total += len(data)
            if total > MAX_RESPONSE_BYTES:
                raise ProviderError(RESPONSE_TOO_LARGE)
            scan = len(buffer)  # the kept partial line has no "\n"
            buffer += data
            start = 0
            while True:
                end = buffer.find(b"\n", max(start, scan))
                if end < 0:
                    break
                if end - start > MAX_SSE_LINE_BYTES:
                    raise ProviderError(RESPONSE_TOO_LARGE)
                yield bytes(buffer[start:end])
                start = end + 1
            del buffer[:start]
            if len(buffer) > MAX_SSE_LINE_BYTES:
                raise ProviderError(RESPONSE_TOO_LARGE)

    def _sse_events(self, response: Any, deadline: float) -> Iterator[Event]:
        state = StreamState()
        for line in self._lines(response, deadline):
            value = _sse_data(line)
            if value is None:
                continue
            if value.strip() == "[DONE]":
                yield from state.finish()
                return
            data = _decode_json(value)
            if data is _INVALID:
                raise ProviderError(INVALID_RESPONSE)
            text = state.feed(data)
            if text:
                yield TextDelta(text=text)
        raise ProviderError(STREAM_ENDED_EARLY)

    def complete(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> List[Event]:
        """Send one non-streaming request and return the events of its response."""
        body = json.dumps(build_request_body(self._model, messages, tools)).encode("utf-8")
        deadline = self._deadline()
        response = self._open(body, "application/json", deadline)
        try:
            payload = self._read_all(response, deadline)
        finally:
            _close(response)
        return _parse_payload(payload)

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Event]:
        """Stream the events of one response (lazy: the request is sent on first ``next``).

        Text deltas are yielded as they arrive; tool calls and usage only
        after ``data: [DONE]``. Closing the generator closes the connection.
        """
        request = build_request_body(self._model, messages, tools, stream=True)
        body = json.dumps(request).encode("utf-8")
        deadline = self._deadline()
        response = self._open(body, "text/event-stream", deadline)
        try:
            if _is_event_stream(response):
                yield from self._sse_events(response, deadline)
            else:  # the server ignored "stream": parse a plain JSON response
                payload = self._read_all(response, deadline)
                yield from _parse_payload(payload)
        finally:
            _close(response)


def _close(response: Any) -> None:
    with contextlib.suppress(Exception):  # best-effort close
        response.close()


def _parse_payload(payload: bytes) -> List[Event]:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    data = _decode_json(text)
    if data is _INVALID:
        raise ProviderError(INVALID_RESPONSE)
    return parse_response(data)
