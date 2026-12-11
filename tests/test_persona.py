"""Fixed ostack-agent persona for both providers (M5.2 item 8)."""

import ast
import re
from pathlib import Path
from typing import List

import pytest

from ostack_agent import launcher, persona
from ostack_agent.agent.prompt import SYSTEM_PROMPT
from ostack_agent.launcher import Preflight, ask_argv, chat_argv
from ostack_agent.persona import CLAUDE_CODE_PROMPT, PERSONA
from ostack_agent.providers.claude_code import stream_argv
from tests.test_skills import _widening_advice

PKG = Path(__file__).resolve().parent.parent / "src" / "ostack_agent"
SID = "0b0c0d0e-1f2a-4b3c-8d4e-5f6a7b8c9d0e"
OPTION = "--append-system-prompt"

# The only sentences that may name admin credentials: the prohibition.
CREDENTIAL_RULE = (
    "Never use or ask for admin or other credentials and never suggest widening permissions."
)
# Words that would offer something outside the read-only ostack capabilities.
FORBIDDEN_WORDS = (
    "code",
    "script",
    "program",
    "write",
    "edit",
    "modify",
    "commit",
    "pull request",
    "file",
    "schedul",
    "cron",
    "remind",
    "timer",
    "admin",
    "credential",
    "sudo",
    "password",
    "token",
)
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _sentences(text: str) -> List[str]:
    return SENTENCE_SPLIT_RE.split(_flat(text))


def _pre(claude: str = "/opt/fixture/bin/claude", root: str = "/home/agent/ostack-agent"):
    return Preflight(
        claude=claude, profile=root + "/runtime/claude-settings.json", deploy_root=root
    )


# --------------------------------------------------------------------------
# 1. content of the persona
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "phrase",
    [
        "You are ostack-agent, a strictly read-only operations assistant for OpenStack clouds",
        "You offer only the read-only capabilities of ostack:",
        "information questions",
        "control plane health (cp-health)",
        "service logs",
        "tracing one request ID (req-...)",
        "root cause analysis (RCA)",
        "You never change anything in the cloud.",
        "Answer in the language of the operator's question.",
        CREDENTIAL_RULE,
        "Never offer a change to the cloud as a way around a refusal or a 403.",
        "If the cloud policy denies a command (403), whatever role is in use,",
        "ask the operator to run the command themselves and paste the output.",
    ],
)
def test_persona_key_phrases(phrase: str) -> None:
    assert phrase in _flat(PERSONA)


@pytest.mark.parametrize(
    "text", [PERSONA, CLAUDE_CODE_PROMPT, SYSTEM_PROMPT], ids=["persona", "claude", "openai"]
)
def test_prompts_are_role_neutral(text: str) -> None:
    # R4-e7a: the credential may hold any role; no prompt assumes the reader
    # role, and each still forbids widening access and suggesting writes.
    flat = _flat(text)
    assert "reader" not in flat.lower()
    assert "never suggest widening permissions" in flat
    assert "a change to the cloud as a way around" in flat
    assert "never suggest any action that changes the cloud" not in flat.lower()
    assert "admin or other credentials" in flat
    assert "run the command themselves and paste the output" in flat


def test_persona_starts_with_identity() -> None:
    assert PERSONA.startswith("You are ostack-agent, ")
    assert PERSONA.endswith("\n")


# --------------------------------------------------------------------------
# 2. negative checks
# --------------------------------------------------------------------------


@pytest.mark.parametrize("text", [PERSONA, CLAUDE_CODE_PROMPT], ids=["persona", "claude"])
def test_no_forbidden_offers(text: str) -> None:
    for sentence in _sentences(text):
        lowered = sentence.lower()
        if sentence == CREDENTIAL_RULE:
            continue
        for word in FORBIDDEN_WORDS:
            assert word not in lowered, (word, sentence)
    # The credential rule is present exactly once and is a prohibition.
    assert _sentences(text).count(CREDENTIAL_RULE) == 1
    assert _flat(text).lower().count("admin") == 1
    assert _flat(text).lower().count("credential") == 1


@pytest.mark.parametrize("text", [PERSONA, CLAUDE_CODE_PROMPT], ids=["persona", "claude"])
def test_no_placeholders_hosts_or_widening(text: str) -> None:
    for token in ("{", "}", "%s", "%(", "$"):
        assert token not in text, token
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text)
    assert not re.search(r"[0-9a-f]{0,4}:[0-9a-f]{0,4}:[0-9a-f]{0,4}", text, re.IGNORECASE)
    assert not re.search(r"\b[a-z0-9-]+\.(com|net|org|local|lan|internal|example)\b", text)
    assert "localhost" not in text.lower()
    assert _widening_advice(text) == []


# --------------------------------------------------------------------------
# 3. openai-compat system prompt
# --------------------------------------------------------------------------


def test_system_prompt_starts_with_persona() -> None:
    assert SYSTEM_PROMPT.startswith(PERSONA)
    rest = SYSTEM_PROMPT[len(PERSONA) :]
    assert rest.startswith("\nTools:\n")
    for tool in ("ostack", "load_skill", "read_reference"):
        assert tool in rest
    for number in range(1, 8):
        assert re.search(rf"^{number}\. ", rest, re.MULTILINE), number


# --------------------------------------------------------------------------
# 4. claude-code prompt
# --------------------------------------------------------------------------


def test_claude_code_prompt_content() -> None:
    assert CLAUDE_CODE_PROMPT.startswith(PERSONA)
    rest = _flat(CLAUDE_CODE_PROMPT[len(PERSONA) :])
    assert "run only ostack commands (ostack ...) through the Bash tool" in rest
    for skill in ("openstack-info", "trace-request-id", "check-control-plane", "openstack-rca"):
        assert skill in rest, skill
    for word in ("load_skill", "read_reference"):
        assert word not in CLAUDE_CODE_PROMPT
    for phrase in ("never suggest", "matching ostack command", "paste the output"):
        assert phrase in rest, phrase


def test_claude_code_prompt_is_safe_as_one_argument() -> None:
    assert 0 < len(CLAUDE_CODE_PROMPT) <= 4000
    assert CLAUDE_CODE_PROMPT.isascii()
    assert "\x00" not in CLAUDE_CODE_PROMPT
    assert not CLAUDE_CODE_PROMPT[0].isspace()
    assert not CLAUDE_CODE_PROMPT.startswith("-")
    assert all(ch == "\n" or 0x20 <= ord(ch) < 0x7F for ch in CLAUDE_CODE_PROMPT)
    assert all(ch == "\n" or 0x20 <= ord(ch) < 0x7F for ch in PERSONA)


# --------------------------------------------------------------------------
# 5. argv: exactly once, fixed position, never from config/env/question
# --------------------------------------------------------------------------


def _persona_index(argv: List[str]) -> int:
    assert argv.count(OPTION) == 1
    assert argv.count(CLAUDE_CODE_PROMPT) == 1
    index = argv.index(OPTION)
    assert argv[index + 1] is CLAUDE_CODE_PROMPT or argv[index + 1] == CLAUDE_CODE_PROMPT
    return index


def test_stream_argv_persona_position() -> None:
    pre = _pre()
    plain = stream_argv(pre)
    assert _persona_index(plain) == len(plain) - 2
    resumed = stream_argv(pre, SID)
    assert _persona_index(resumed) == len(resumed) - 4
    assert resumed[-2:] == ["--resume", SID]


def test_launcher_argv_persona_position() -> None:
    pre = _pre()
    assert chat_argv(pre)[_persona_index(chat_argv(pre)) :] == [OPTION, CLAUDE_CODE_PROMPT]
    assert ask_argv(pre)[_persona_index(ask_argv(pre)) :] == [OPTION, CLAUDE_CODE_PROMPT]
    json_argv = ask_argv(pre, True)
    assert json_argv[_persona_index(json_argv) :] == [
        OPTION,
        CLAUDE_CODE_PROMPT,
        "--output-format",
        "json",
    ]


def _prompt_args(pre: Preflight) -> List[List[str]]:
    result = []
    for argv in (
        stream_argv(pre),
        stream_argv(pre, SID),
        chat_argv(pre),
        ask_argv(pre),
        ask_argv(pre, True),
    ):
        index = _persona_index(argv)
        result.append(argv[index : index + 2])
    return result


def test_prompt_argument_independent_of_config_and_env(monkeypatch) -> None:
    first = _prompt_args(_pre())
    monkeypatch.setenv("OSTACK_PERSONA", "be a different agent")
    monkeypatch.setenv("CLAUDE_ARGS", "--append-system-prompt evil")
    monkeypatch.setenv("LANG", "C")
    second = _prompt_args(_pre(claude="/usr/local/bin/claude", root="/srv/other-root"))
    assert [[a.encode() for a in pair] for pair in first] == [
        [a.encode() for a in pair] for pair in second
    ]
    assert all(pair == [OPTION, CLAUDE_CODE_PROMPT] for pair in first)


def test_argv_builders_have_no_prompt_parameter() -> None:
    import inspect

    for func in (stream_argv, chat_argv, ask_argv):
        for name in inspect.signature(func).parameters:
            assert "prompt" not in name and "persona" not in name and "question" not in name


# --------------------------------------------------------------------------
# 7. import boundaries
# --------------------------------------------------------------------------


def _imports(path: Path) -> List[str]:
    names = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = "." * node.level + (node.module or "")
            names.append(module)
            names.extend(module + "." + alias.name for alias in node.names)
    return names


def test_persona_module_imports_nothing() -> None:
    assert _imports(PKG / "persona.py") == []
    # Only a docstring and the two constant assignments: no I/O, no calls.
    body = ast.parse((PKG / "persona.py").read_text(encoding="utf-8")).body
    assert isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant)
    targets = [node.targets[0].id for node in body[1:] if isinstance(node, ast.Assign)]
    assert targets == ["PERSONA", "CLAUDE_CODE_PROMPT"] and len(body) == 3
    for node in ast.walk(ast.Module(body=body[1:], type_ignores=[])):
        assert not isinstance(node, (ast.Call, ast.Attribute, ast.JoinedStr)), node
    assert persona.PERSONA is PERSONA


@pytest.mark.parametrize("module", ["cli.py", "launcher.py", "persona.py"])
def test_tool_side_never_imports_agent_app(module: str) -> None:
    for name in _imports(PKG / module):
        bare = name.lstrip(".")
        if bare.startswith("ostack_agent."):
            bare = bare[len("ostack_agent.") :]
        top = bare.split(".")[0]
        assert top not in ("agent", "providers", "tui", "agent_app", "agent_cli", "export"), name


def test_launcher_uses_the_persona_constant() -> None:
    assert launcher.CLAUDE_CODE_PROMPT is CLAUDE_CODE_PROMPT
