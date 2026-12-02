"""``openai-compat`` provider: one non-streaming ``POST {base_url}/chat/completions``.

:class:`OpenAICompatProvider` maps the provider-neutral conversation
(:class:`~ostack_agent.agent.provider.Message`, ``ToolSpec``) to an
OpenAI-compatible chat completions request with ``"stream": false`` and turns
the single JSON response into events: one ``TextDelta`` (the message text),
one ``ToolCall`` per requested tool call and one ``Usage``.

Transport limits (stdlib ``urllib`` only):

- ``base_url`` is re-checked with the config helper (https, or http only for
  a loopback host); http (loopback) requests never go through a proxy, https
  requests use urllib's default proxy handling (``https_proxy``/``no_proxy``);
- redirects are never followed (urllib would forward ``Authorization`` to the
  redirect target);
- TLS uses ``ssl.create_default_context()`` (certificate and host name
  verification on);
- socket timeout ``min(timeout_s, 300)``, at least 1 second;
- the response body is read up to :data:`MAX_RESPONSE_BYTES`.

Errors are :class:`~ostack_agent.agent.provider.ProviderError` with a fixed
message (an HTTP status or an exception type name at most): never the key,
the full ``base_url`` (its path may hold a key) or the response body. They
are raised outside ``except`` blocks, so no exception is chained.
"""

import contextlib
import json
import math
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence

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
SOCKET_TIMEOUT_CAP_S = 300.0
SOCKET_TIMEOUT_MIN_S = 1.0
USER_AGENT = f"ostack-agent/{__version__}"

INVALID_RESPONSE = "openai-compat: invalid response"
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
    model: str, messages: Sequence[Message], tools: Sequence[ToolSpec]
) -> Dict[str, Any]:
    """Return the JSON body of one non-streaming chat completions request."""
    return {
        "model": model,
        "messages": [_message_payload(message) for message in messages],
        "tools": [_tool_payload(spec) for spec in tools],
        "stream": False,
    }


def _count(value: Any) -> int:
    return value if type(value) is int and value >= 0 else 0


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
        events.append(
            Usage(
                input_tokens=_count(usage.get("prompt_tokens")),
                output_tokens=_count(usage.get("completion_tokens")),
            )
        )
    return events


def socket_timeout(timeout_s: float) -> float:
    """``min(timeout_s, 300)``, at least 1 second."""
    return max(SOCKET_TIMEOUT_MIN_S, min(float(timeout_s), SOCKET_TIMEOUT_CAP_S))


class OpenAICompatProvider(Provider):
    """Non-streaming OpenAI-compatible chat completions provider."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: Optional[str] = None,
        timeout_s: float = 600,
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
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._scheme = urllib.parse.urlsplit(base_url).scheme
        self._model = model
        self._api_key = api_key
        self._timeout = socket_timeout(timeout_s)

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

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self._api_key is not None:
            headers["Authorization"] = "Bearer " + self._api_key
        return headers

    def _post(self, body: bytes) -> bytes:
        # The URL scheme is limited to https (or http for loopback) by
        # check_agent_base_url, so no file:// or other scheme can be opened.
        request = urllib.request.Request(  # noqa: S310 - scheme checked above
            self._url, data=body, headers=self._headers(), method="POST"
        )
        failure: Optional[str] = None
        payload = b""
        try:
            with self._opener().open(request, timeout=self._timeout) as response:
                payload = response.read(MAX_RESPONSE_BYTES + 1)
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
        if len(payload) > MAX_RESPONSE_BYTES:
            raise ProviderError(RESPONSE_TOO_LARGE)
        return payload

    def complete(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> List[Event]:
        """Send one request and return the events of its response."""
        body = json.dumps(build_request_body(self._model, messages, tools)).encode("utf-8")
        payload = self._post(body)
        data: Any = None
        valid = True
        try:
            data = json.loads(payload.decode("utf-8"))
        except (ValueError, RecursionError):
            valid = False
        if not valid:
            raise ProviderError(INVALID_RESPONSE)
        return parse_response(data)

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Event]:
        """Events of one (non-streaming) response, yielded in order."""
        return iter(self.complete(messages, tools))
