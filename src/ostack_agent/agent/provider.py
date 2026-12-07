"""Provider-neutral message and event types for the agent loop.

A :class:`Provider` turns a conversation (a sequence of :class:`Message`)
plus the declared tools (:class:`ToolSpec`) into a stream of events:
:class:`TextDelta` (a piece of assistant text), :class:`ToolCall` (the
model asks to run a tool) and :class:`Usage` (token counts). Concrete
providers live outside this package (``openai-compat`` in
the separate ``providers`` package; ``claude-code`` comes later); this
module has no network or process access of its own.

All types are frozen dataclasses. A provider that fails raises
:class:`ProviderError` (or any other ``Exception``); the agent loop never
shows the exception text, only a fixed message with the exception type.
"""

import abc
from dataclasses import dataclass
from typing import Any, Dict, Iterator, Mapping, Optional, Sequence, Tuple, Union

ROLE_SYSTEM = "system"
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_TOOL = "tool"
ROLES: Tuple[str, ...] = (ROLE_SYSTEM, ROLE_USER, ROLE_ASSISTANT, ROLE_TOOL)

# Names of the tools the agent exposes to a model. ``ostack`` is always
# offered; the two skill tools only when the loop is given a skill library.
OSTACK_TOOL_NAME = "ostack"
LOAD_SKILL_TOOL_NAME = "load_skill"
READ_REFERENCE_TOOL_NAME = "read_reference"


class ProviderError(Exception):
    """A provider failed; its message must be static or already redacted."""


@dataclass(frozen=True)
class TextDelta:
    """A piece of assistant text streamed by the provider."""

    text: str


@dataclass(frozen=True)
class ToolCall:
    """The model asks to run tool ``name`` with ``arguments``.

    Every field comes from the model and is untrusted: the agent loop checks
    the name and the argument shape before anything runs.
    """

    id: str
    name: str
    arguments: Mapping[str, Any]


@dataclass(frozen=True)
class Usage:
    """Token counts reported by the provider (summed across a turn)."""

    input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
        )


Event = Union[TextDelta, ToolCall, Usage]


@dataclass(frozen=True)
class Message:
    """One provider-neutral conversation message.

    ``tool_calls`` is set on ``assistant`` messages that asked for tools;
    ``tool_call_id`` is set on ``tool`` messages (the answer to one call).
    """

    role: str
    content: str
    tool_calls: Tuple[ToolCall, ...] = ()
    tool_call_id: Optional[str] = None

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError("message role must be one of: " + ", ".join(ROLES))
        if not isinstance(self.content, str):
            raise ValueError("message content must be a string")
        if not isinstance(self.tool_calls, tuple):
            raise ValueError("message tool_calls must be a tuple")


@dataclass(frozen=True)
class ToolSpec:
    """Declaration of one tool: name, description and JSON schema parameters."""

    name: str
    description: str
    parameters: Mapping[str, Any]


def ostack_tool_spec() -> ToolSpec:
    """Return a fresh declaration of the ``ostack`` tool (``{"argv": [str]}``)."""
    return ToolSpec(
        name=OSTACK_TOOL_NAME,
        description=(
            "Run one read-only ostack command (detect, info, events, logs, "
            "cp-health, node, os) and return its exit code and output. argv is the "
            'argument list without the program name, e.g. ["info", "server", "<id>"] '
            'or ["os", "port", "show", "<id>"] (guarded openstack list/show; '
            '["os", "--help"] lists the allowed commands).'
        ),
        parameters={
            "type": "object",
            "properties": {
                "argv": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["argv"],
            "additionalProperties": False,
        },
    )


def load_skill_tool_spec(names: Sequence[str] = ()) -> ToolSpec:
    """Return a fresh declaration of the ``load_skill`` tool (``{"name": str}``).

    When ``names`` is not empty the schema lists them as an ``enum``.
    """
    name_schema: Dict[str, Any] = {"type": "string"}
    if names:
        name_schema["enum"] = list(names)
    return ToolSpec(
        name=LOAD_SKILL_TOOL_NAME,
        description=(
            "Load the instructions (SKILL.md) of one shipped skill by name, "
            'e.g. {"name": "openstack-rca"}. Read-only.'
        ),
        parameters={
            "type": "object",
            "properties": {"name": name_schema},
            "required": ["name"],
            "additionalProperties": False,
        },
    )


def read_reference_tool_spec() -> ToolSpec:
    """Return a fresh declaration of the ``read_reference`` tool (``{"path": str}``)."""
    return ToolSpec(
        name=READ_REFERENCE_TOOL_NAME,
        description=(
            "Read one markdown file of a skill, given as a path relative to the "
            'skills directory, e.g. {"path": "openstack-rca/references/rhosp.md"}. '
            "Read-only."
        ),
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    )


class Provider(abc.ABC):
    """A language model backend (implementations come in later tasks)."""

    @abc.abstractmethod
    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Event]:
        """Stream the events of one model response to ``messages``."""
