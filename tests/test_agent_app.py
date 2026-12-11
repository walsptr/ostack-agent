"""Tests for ``ostack-agent ask`` through the agent loop (``openai-compat``).

No network and no real key: the provider is either a scripted fake or the
real ``OpenAICompatProvider`` talking to a fake HTTP server on 127.0.0.1
(``tests/test_provider_openai_compat.py``). Tool calls run the real
in-process ``ostack`` tool; platform detection is the conftest fake.
All keys and secrets below are fake values.
"""

import ast
import dataclasses
import functools
import json
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, launcher
from ostack_agent.agent.loop import ToolOutput
from ostack_agent.agent.prompt import SYSTEM_PROMPT, build_messages
from ostack_agent.agent.provider import (
    ROLE_SYSTEM,
    ROLE_TOOL,
    ROLE_USER,
    Message,
    Provider,
    ProviderError,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from ostack_agent.config import Config, load_config
from ostack_agent.launcher import PROFILE_REL, SECRET_ENV_VARS
from tests.test_agent_cli import _imported_modules
from tests.test_cli_launcher import CLAUDE, PERSONA_ARGS, REPO_PROFILE, Recorder, after_note
from tests.test_cli_launcher import _preflight as _claude_preflight
from tests.test_provider_openai_compat import FakeServer, Reply

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
SKILLS_DIR = ROOT / ".claude" / "skills"
ENV_NAME = "OSTACK_TEST_LLM_KEY"
FAKE_KEY = "sk-test-SECRET-4d9e2a7b"  # noqa: S105  # fake, must never leak
FAKE_URL = "http://127.0.0.1:9/v1/path-with-KEYPART"
QUESTION = "is the control plane healthy?"

runner = CliRunner()


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    return make_env(tmp_path, monkeypatch)


def make_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """Deploy root with the shipped skills, fake key in the environment."""
    root = tmp_path / "deploy"
    shutil.copytree(SKILLS_DIR, root / ".claude" / "skills")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(ENV_NAME, FAKE_KEY)
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return {"root": root, "tmp": tmp_path, "monkeypatch": monkeypatch}


def _write_config(env: Dict[str, Any], agent: Optional[str], deploy_root: Any = None) -> Path:
    root = env["root"] if deploy_root is None else deploy_root
    text = f"platform: rhosp\ndeploy_root: {root}\n"
    if agent is not None:
        text += agent
    path = env["tmp"] / "config.yaml"
    path.write_text(text, encoding="utf-8")
    env["monkeypatch"].setenv("OSTACK_CONFIG", str(path))
    return path


def _openai_agent(base_url: str = FAKE_URL, extra: str = "") -> str:
    return (
        "agent:\n"
        "  provider: openai-compat\n"
        f"  base_url: {base_url}\n"
        "  model: example-model\n"
        f"  api_key_env: {ENV_NAME}\n" + extra
    )


def _config(env: Dict[str, Any], base_url: str = FAKE_URL, extra: str = "", **kw: Any) -> Config:
    _write_config(env, _openai_agent(base_url, extra), **kw)
    return load_config()


def _user_preflight(euid: int = 1001, name: str = "ostack-agent") -> Callable[..., Any]:
    return functools.partial(
        launcher.agent_preflight, geteuid=lambda: euid, username=lambda uid: name
    )


class Scripted(Provider):
    """Fake provider: each ``stream`` call yields the next scripted step."""

    def __init__(self, steps: Sequence[Any]) -> None:
        self.steps = list(steps)
        self.calls: List[Tuple[Message, ...]] = []
        self.tools: List[Tuple[ToolSpec, ...]] = []

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        self.calls.append(tuple(messages))
        self.tools.append(tuple(tools))
        step = self.steps.pop(0) if self.steps else [TextDelta("no more steps")]
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            step = step()
        yield from step


class Factory:
    def __init__(self, provider: Any = None, raises: Optional[BaseException] = None) -> None:
        self.provider = provider
        self.raises = raises
        self.calls: List[Tuple[Any, Any]] = []

    def __call__(self, agent_cfg: Any, environ: Any) -> Any:
        self.calls.append((agent_cfg, environ))
        if self.raises is not None:
            raise self.raises
        return self.provider


def _run(
    cfg: Config, question: str = QUESTION, factory: Any = None, **kw: Any
) -> Tuple[int, List[str], List[str]]:
    out: List[str] = []
    err: List[str] = []
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    code = agent_app.run_ask(
        cfg, question, out=out.append, err=err.append, provider_factory=factory, **kw
    )
    return code, out, err


def _call(name: str, arguments: Dict[str, Any], call_id: str = "c1") -> ToolCall:
    return ToolCall(id=call_id, name=name, arguments=arguments)


def _tool_messages(messages: Sequence[Message]) -> List[str]:
    return [m.content for m in messages if m.role == ROLE_TOOL]


# --------------------------------------------------------------------------
# 1. tool call then answer
# --------------------------------------------------------------------------


def test_tool_call_runs_ostack_in_process_then_answers(env):
    cfg = _config(env)
    provider = Scripted(
        [
            [_call("ostack", {"argv": ["detect"]}), Usage(10, 2)],
            [TextDelta("The platform "), TextDelta("is rhosp."), Usage(20, 5)],
        ]
    )
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 0, err
    assert out == ["The platform is rhosp."]
    assert err[0] == "provider: openai-compat, model: example-model"
    assert "> ostack detect" in err
    assert "  exit_code 0, 1 lines" in err
    # The tool really ran (conftest detector: platform from config).
    tool_out = _tool_messages(provider.calls[1])
    assert tool_out == ["exit_code: 0\nplatform: rhosp | source: config"]
    # System prompt + question, and the three tools offered.
    first = provider.calls[0]
    assert [m.role for m in first] == [ROLE_SYSTEM, ROLE_USER]
    assert first[0].content == SYSTEM_PROMPT
    assert first[1].content == QUESTION
    assert [t.name for t in provider.tools[0]] == ["ostack", "load_skill", "read_reference"]


def test_skill_tools_read_the_deploy_skills(env):
    cfg = _config(env)
    provider = Scripted(
        [
            [
                _call("load_skill", {"name": "check-control-plane"}, "a"),
                _call("read_reference", {"path": "openstack-rca/references/rhosp.md"}, "b"),
            ],
            [TextDelta("ok")],
        ]
    )
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 0
    assert "> load_skill check-control-plane" in err
    assert "> read_reference openstack-rca/references/rhosp.md" in err
    outputs = _tool_messages(provider.calls[1])
    assert all(o.startswith("exit_code: 0\n") for o in outputs), outputs
    # Output content is never printed, only the counts.
    skill_text = (SKILLS_DIR / "check-control-plane" / "SKILL.md").read_text(encoding="utf-8")
    first_line = skill_text.splitlines()[1]
    assert all(first_line not in line for line in err + out)


def test_end_to_end_through_cli_with_fake_http_server(env):
    server = FakeServer()
    try:
        _write_config(env, _openai_agent(server.base + "/v1"))
        env["monkeypatch"].setattr(launcher, "agent_preflight", _user_preflight())
        tool_reply = {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "ostack", "arguments": '{"argv":["detect"]}'},
                            }
                        ],
                    }
                }
            ],
            "usage": {"prompt_tokens": 11, "completion_tokens": 3},
        }
        text_reply = {
            "choices": [{"message": {"role": "assistant", "content": "It is RHOSP."}}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 4},
        }
        server.replies = [
            Reply(body=tool_reply, headers={"Content-Type": "application/json"}),
            Reply(body=text_reply, headers={"Content-Type": "application/json"}),
        ]
        result = runner.invoke(agent_cli.app, ["ask", QUESTION])
        assert result.exit_code == 0, result.output
        assert result.stdout == "It is RHOSP.\n"
        assert "> ostack detect" in result.stderr
        assert "exit_code 0, 1 lines" in result.stderr
        assert len(server.requests) == 2
        assert server.requests[0]["headers"]["authorization"] == "Bearer " + FAKE_KEY
        second = server.requests[1]["body"]["messages"]
        assert second[-1]["role"] == "tool"
        assert "platform: rhosp" in second[-1]["content"]
        assert FAKE_KEY not in result.output
        assert server.base not in result.output
    finally:
        server.close()


# --------------------------------------------------------------------------
# 2. redaction and terminal escapes
# --------------------------------------------------------------------------


def test_answer_is_cleaned_and_redacted(env):
    cfg = _config(env)
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEfakefakefake\nAAAAfakefake\n"
        "-----END RSA PRIVATE KEY-----"
    )
    pieces = [
        "db password=hunter2 \x1b]0;evil title\x07 \x1b[31mred\x1b[0m\n",
        pem[:20],
        pem[20:45],
        pem[45:],
    ]
    provider = Scripted([[TextDelta(p) for p in pieces]])
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 0
    joined = "\n".join(out + err)
    assert "hunter2" not in joined
    assert "\x1b" not in joined and "\x07" not in joined
    assert "MIIEfakefakefake" not in joined
    assert "password=***" in joined


def test_tool_call_line_is_redacted_and_clean(env):
    cfg = _config(env)
    provider = Scripted(
        [
            [_call("ostack", {"argv": ["info", "server", "password=hunter2\x1b[2J\nx"]})],
            [TextDelta("done")],
        ]
    )
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 0
    lines = [line for line in err if line.startswith("> ")]
    assert len(lines) == 1
    assert "hunter2" not in lines[0] and "\x1b" not in lines[0] and "\n" not in lines[0]
    assert lines[0].startswith("> ostack info server password=***")
    # The control characters make the tool refuse the call.
    assert "  exit_code 2, 1 lines" in err


def test_tool_call_line_is_capped():
    line = agent_app.tool_call_line(_call("ostack", {"argv": ["info"] + ["x" * 100] * 10}))
    assert len(line) == agent_app.MAX_LINE_CHARS
    assert line.startswith("> ostack info x")


@pytest.mark.parametrize(
    "call, expected",
    [
        (_call("rm -rf /", {"argv": ["x"]}), "> (unknown tool)"),
        (_call("ostack", {"argv": "detect"}), "> ostack (invalid arguments)"),
        (_call("ostack", {"argv": []}), "> ostack (invalid arguments)"),
        (_call("ostack", {"argv": ["a", 1]}), "> ostack (invalid arguments)"),
        (_call("ostack", {"argv": ["a"], "x": 1}), "> ostack (invalid arguments)"),
        (_call("load_skill", {"name": 3}), "> load_skill (invalid arguments)"),
        (_call("read_reference", {"name": "x"}), "> read_reference (invalid arguments)"),
    ],
)
def test_tool_call_line_never_echoes_bad_calls(call, expected):
    assert agent_app.tool_call_line(call) == expected


def test_tool_output_line_counts_only():
    line = agent_app.tool_output_line(ToolOutput("c", 1, "secret line\nsecond\n"))
    assert line == "  exit_code 1, 2 lines"
    assert agent_app.tool_output_line(ToolOutput("c", 0, "")) == "  exit_code 0, 0 lines"


def test_display_line_rules():
    assert agent_app.display_line("a\n b\t\x1b[1mc\x00") == "a b c"
    assert "abc" not in agent_app.display_line("token=abc def")
    assert len(agent_app.display_line("y" * 500)) == agent_app.MAX_LINE_CHARS


def test_model_name_in_header_is_cleaned(env):
    cfg = _config(env)
    provider = Scripted([[TextDelta("ok")]])
    code, _out, err = _run(cfg, factory=Factory(provider))
    assert code == 0
    assert err[0] == "provider: openai-compat, model: example-model"
    assert all("127.0.0.1" not in line and "KEYPART" not in line for line in err)


# --------------------------------------------------------------------------
# 3. refusals by the existing layers
# --------------------------------------------------------------------------


def test_forbidden_tool_calls_are_refused_and_turn_finishes(env):
    cfg = _config(env)
    calls = [
        _call("ostack", {"argv": ["chat"]}, "1"),
        _call("ostack", {"argv": ["ask", "x"]}, "2"),
        _call("ostack", {"argv": ["info", "server", "a;b"]}, "3"),
        _call("read_reference", {"path": "../x.md"}, "4"),
        _call("shell", {"cmd": "id"}, "5"),
    ]
    provider = Scripted([calls, [TextDelta("refused, done")]])
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 0
    assert out == ["refused, done"]
    assert err.count("  exit_code 2, 1 lines") == 5
    assert "> ostack chat" in err
    assert "> ostack ask x" in err
    assert "> read_reference ../x.md" in err
    assert "> (unknown tool)" in err
    assert all("shell" not in line for line in err)
    outputs = _tool_messages(provider.calls[1])
    assert len(outputs) == 5 and all(o.startswith("exit_code: 2\n") for o in outputs)


# --------------------------------------------------------------------------
# 4. the key and base_url never appear
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        Reply(401, body=("bad key " + FAKE_KEY + " hunter2").encode()),
        Reply(500, body=("Authorization: Bearer " + FAKE_KEY).encode()),
        Reply(302, headers={"Location": "https://evil.example.com/?k=" + FAKE_KEY}),
        Reply(200, body=b"not json " + FAKE_KEY.encode(), headers={"Content-Type": "text/plain"}),
    ],
)
def test_http_failures_never_show_key_or_url(env, reply):
    server = FakeServer()
    try:
        _write_config(env, _openai_agent(server.base + "/v1"))
        env["monkeypatch"].setattr(launcher, "agent_preflight", _user_preflight())
        server.replies = [reply]
        result = runner.invoke(agent_cli.app, ["ask", QUESTION])
        assert result.exit_code == 1
        assert "ostack-agent: turn stopped (error): provider error (ProviderError)" in (
            result.stderr
        )
        for text in (result.stdout, result.stderr):
            assert FAKE_KEY not in text
            assert "hunter2" not in text
            assert server.base not in text
            assert "Traceback" not in text
    finally:
        server.close()


def test_missing_key_env_names_variable_only(env):
    cfg = _config(env)
    code, out, err = _run(cfg, factory=None, environ={})
    assert code == 1
    assert out == []
    assert err == [
        f"ostack-agent: openai-compat: environment variable {ENV_NAME} is not set or empty"
    ]


def test_invalid_key_characters_not_echoed(env):
    cfg = _config(env)
    bad = "sk-test bad\x1bkey"
    code, _out, err = _run(cfg, factory=None, environ={ENV_NAME: bad})
    assert code == 1
    assert len(err) == 1 and "bad" not in err[0] and "invalid characters" in err[0]


def test_writer_scrubs_key_and_base_url_as_last_layer(env):
    cfg = _config(env)
    # A (hypothetical) buggy provider error that holds the key and base_url.
    factory = Factory(raises=ProviderError("boom " + FAKE_KEY + " at " + FAKE_URL + "/x"))
    code, out, err = _run(cfg, factory=factory)
    assert code == 1
    assert err == ["ostack-agent: boom *** at ***/x"]
    provider = Scripted([[TextDelta("echo " + FAKE_KEY + " " + FAKE_URL)]])
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 0
    assert out == ["echo *** ***"]


def test_short_key_values_are_not_scrubbed(env):
    cfg = _config(env)
    provider = Scripted([[TextDelta("a b c")]])
    code, out, _err = _run(cfg, factory=Factory(provider), environ={ENV_NAME: "b"})
    assert code == 0 and out == ["a b c"]


# --------------------------------------------------------------------------
# 5. stop reasons and Ctrl-C
# --------------------------------------------------------------------------


def test_max_steps_exits_1(env):
    cfg = _config(env, extra="  max_steps: 1\n")
    provider = Scripted([[TextDelta("checking"), _call("ostack", {"argv": ["detect"]})]])
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 1
    assert out == ["checking"]
    assert err[-1] == "ostack-agent: turn stopped (max_steps)"


def test_timeout_exits_1(env):
    cfg = _config(env, extra="  timeout_s: 5\n")
    ticks = iter([0.0, 1.0, 100.0, 100.0, 100.0, 100.0, 100.0])
    provider = Scripted([[_call("ostack", {"argv": ["detect"]})], [TextDelta("late")]])
    code, out, err = _run(cfg, factory=Factory(provider), clock=lambda: next(ticks))
    assert code == 1
    assert err[-1] == "ostack-agent: turn stopped (timeout)"
    assert len(provider.calls) == 1


def test_provider_error_exits_1_with_static_message(env):
    cfg = _config(env)
    provider = Scripted([RuntimeError("secret " + FAKE_KEY + " password=hunter2")])
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 1
    assert out == []
    assert err[-1] == "ostack-agent: turn stopped (error): provider error (RuntimeError)"


def test_keyboard_interrupt_exits_130(env):
    cfg = _config(env)
    provider = Scripted([KeyboardInterrupt()])
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 130
    assert err[-1] == "ostack-agent: interrupted"


def test_keyboard_interrupt_through_cli_has_no_traceback(env):
    _write_config(env, _openai_agent())
    env["monkeypatch"].setattr(launcher, "agent_preflight", _user_preflight())

    def factory(agent_cfg, environ):
        return Scripted([KeyboardInterrupt()])

    env["monkeypatch"].setattr(agent_app.OpenAICompatProvider, "from_config", factory)
    result = runner.invoke(agent_cli.app, ["ask", QUESTION])
    assert result.exit_code == 130
    assert "Traceback" not in result.output
    assert result.stderr.endswith("ostack-agent: interrupted\n")


def test_bad_provider_object_exits_1(env):
    cfg = _config(env)
    code, _out, err = _run(cfg, factory=Factory(provider=object()))
    assert code == 1
    assert err[-1] == "ostack-agent: cannot start the turn (TypeError)"


def _two_step_provider() -> Scripted:
    return Scripted(
        [
            [
                TextDelta("Checking "),
                TextDelta("\x1b[31mthe\x1b[0m platform, password=hunter2\nfirst."),
                _call("ostack", {"argv": ["detect"]}),
                Usage(10, 2),
            ],
            [TextDelta("The platform is rhosp."), Usage(20, 5)],
        ]
    )


def test_step_text_before_tool_call_goes_to_stderr_only(env):
    # R3-13: text of a step followed by a tool call is progress, never the answer.
    cfg = _config(env)
    code, out, err = _run(cfg, factory=Factory(_two_step_provider()))
    assert code == 0, err
    assert out == ["The platform is rhosp."]
    assert err == [
        "provider: openai-compat, model: example-model",
        "  ... Checking the platform, password=*** first.",
        "> ostack detect",
        "  exit_code 0, 1 lines",
    ]
    joined = "\n".join(out + err)
    assert "hunter2" not in joined and "\x1b" not in joined
    assert all(len(line) <= agent_app.MAX_LINE_CHARS for line in err)


def test_step_text_before_tool_call_json(env):
    cfg = _config(env)
    code, out, err = _run(cfg, factory=Factory(_two_step_provider()), json_out=True)
    assert code == 0 and len(out) == 1
    data = json.loads(out[0])
    assert data["text"] == "The platform is rhosp."
    assert data["steps"] == 2
    assert "  ... Checking the platform, password=*** first." in err
    assert "Checking" not in out[0] and "hunter2" not in "\n".join(out + err)


def test_one_progress_line_per_step_and_blank_text_skipped(env):
    cfg = _config(env)
    provider = Scripted(
        [
            [TextDelta("step one " + "x" * 400), _call("ostack", {"argv": ["detect"]}, "a")],
            [TextDelta(" \n "), _call("ostack", {"argv": ["detect"]}, "b")],
            [_call("ostack", {"argv": ["detect"]}, "c")],
            [TextDelta("done")],
        ]
    )
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 0, err
    assert out == ["done"]
    progress = [line for line in err if line.startswith(agent_app.PROGRESS_PREFIX)]
    assert len(progress) == 1
    assert progress[0].startswith("  ... step one xxx")
    assert len(progress[0]) == agent_app.MAX_LINE_CHARS
    assert err.index(progress[0]) == 1 and err[2] == "> ostack detect"


# --------------------------------------------------------------------------
# 6. --json
# --------------------------------------------------------------------------


def test_json_output_has_exact_keys(env):
    cfg = _config(env)
    provider = Scripted(
        [
            [_call("ostack", {"argv": ["detect"]}), Usage(10, 2)],
            [TextDelta("token=abc123 is fine"), Usage(5, 1)],
        ]
    )
    code, out, _err = _run(cfg, factory=Factory(provider), json_out=True)
    assert code == 0
    assert len(out) == 1
    data = json.loads(out[0])
    assert list(data) == ["text", "stop_reason", "steps", "usage"]
    assert "abc123" not in data["text"] and data["text"].startswith("token=***")
    assert data["stop_reason"] == "done"
    assert data["steps"] == 2
    assert data["usage"] == {"input_tokens": 15, "output_tokens": 3}


def test_json_output_on_stop_still_valid(env):
    cfg = _config(env)
    provider = Scripted([RuntimeError("x")])
    code, out, err = _run(cfg, factory=Factory(provider), json_out=True)
    assert code == 1
    assert json.loads(out[0])["stop_reason"] == "error"
    assert err[-1].startswith("ostack-agent: turn stopped (error)")


def test_json_through_cli(env):
    _write_config(env, _openai_agent())
    env["monkeypatch"].setattr(launcher, "agent_preflight", _user_preflight())
    env["monkeypatch"].setattr(
        agent_app.OpenAICompatProvider,
        "from_config",
        lambda agent_cfg, environ: Scripted([[TextDelta("hi")]]),
    )
    result = runner.invoke(agent_cli.app, ["ask", "--json", QUESTION])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["text"] == "hi"


# --------------------------------------------------------------------------
# 7. question validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question, problem",
    [
        ("", "question is empty"),
        ("   \n", "question is empty"),
        ("MARKER" + "x" * cli.MAX_QUESTION_LEN, "question is too long (max 8000 characters)"),
        ("MARKER\udcff", "question is not valid UTF-8"),
    ],
)
def test_invalid_question_exits_2_without_echo(env, question, problem):
    cfg = _config(env)
    factory = Factory(Scripted([]))
    code, out, err = _run(cfg, question=question, factory=factory)
    assert code == 2
    assert out == []
    assert err == [f"ostack-agent ask: {problem}"]
    assert factory.calls == []


def test_question_validation_matches_ostack_ask():
    for question in ("", "  ", "x" * (cli.MAX_QUESTION_LEN + 1), "ok", "x" * cli.MAX_QUESTION_LEN):
        problem = cli.question_problem(question)
        assert (problem is None) == bool(question.strip() and len(question) <= 8000)


def test_question_with_leading_dash_is_text(env):
    _write_config(env, _openai_agent())
    env["monkeypatch"].setattr(launcher, "agent_preflight", _user_preflight())
    provider = Scripted([[TextDelta("it is a flag")]])
    env["monkeypatch"].setattr(
        agent_app.OpenAICompatProvider, "from_config", lambda agent_cfg, environ: provider
    )
    result = runner.invoke(agent_cli.app, ["ask", "--", "--json -p is a flag?"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "it is a flag\n"
    assert provider.calls[0][1].content == "--json -p is a flag?"


def test_long_question_through_cli_exits_2(env):
    _write_config(env, _openai_agent())
    result = runner.invoke(agent_cli.app, ["ask", "MARKER" + "x" * 8000])
    assert result.exit_code == 2
    assert "MARKER" not in result.output


# --------------------------------------------------------------------------
# 8. preflight
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "euid, name, allow_user, message",
    [
        (0, "root", None, "refusing to run as root"),
        (0, "ostack-agent", None, "refusing to run as root"),
        (1001, "stack", None, "refusing to run as user 'stack'"),
        (1001, "ostack-agent", "root", "allow_user cannot allow root"),
    ],
)
def test_preflight_user_refusals_never_build_provider(env, euid, name, allow_user, message):
    cfg = _config(env)
    factory = Factory(Scripted([]))
    code, out, err = _run(
        cfg, factory=factory, preflight=_user_preflight(euid, name), allow_user=allow_user
    )
    assert code == 1
    assert out == []
    assert len(err) == 1 and err[0].startswith("ostack-agent: ") and message in err[0]
    assert factory.calls == []


def test_allow_user_stack_warns_and_runs(env):
    cfg = _config(env)
    factory = Factory(Scripted([[TextDelta("ok")]]))
    code, out, err = _run(
        cfg, factory=factory, preflight=_user_preflight(1001, "stack"), allow_user="stack"
    )
    assert code == 0 and out == ["ok"]
    assert err[0].startswith("WARNING: running as user 'stack' allowed by allow_user")
    assert len(factory.calls) == 1


def test_missing_deploy_root_or_skills(env):
    factory = Factory(Scripted([]))
    cfg = _config(env, deploy_root=env["tmp"] / "nope")
    code, _out, err = _run(cfg, factory=factory)
    assert code == 1 and "deploy root is not a directory" in err[0]
    shutil.rmtree(env["root"] / ".claude" / "skills")
    cfg = _config(env)
    code, _out, err = _run(cfg, factory=factory)
    assert code == 1 and "skills directory missing" in err[0]
    assert factory.calls == []


def test_relative_deploy_root_refused(env):
    factory = Factory(Scripted([]))
    # config.yaml refuses a relative deploy_root; agent_preflight checks again.
    cfg = dataclasses.replace(_config(env), deploy_root="relative/dir")
    code, _out, err = _run(cfg, factory=factory)
    assert code == 1 and err == ["ostack-agent: deploy root must be an absolute path"]
    assert factory.calls == []


def test_symlinked_skills_dir_refused_by_library(env):
    real = env["tmp"] / "real-skills"
    shutil.move(str(env["root"] / ".claude" / "skills"), str(real))
    (env["root"] / ".claude" / "skills").symlink_to(real)
    cfg = _config(env)
    provider = Scripted([[TextDelta("never")]])
    code, out, err = _run(cfg, factory=Factory(provider))
    assert code == 1 and out == []
    assert err == ["ostack-agent: the skills directory cannot be used"]
    assert provider.calls == []


def test_agent_preflight_needs_no_claude_or_profile(env, monkeypatch):
    def no_which(*args, **kwargs):
        raise AssertionError("which must not be called")

    monkeypatch.setattr(shutil, "which", no_which)
    monkeypatch.setattr(launcher.shutil, "which", no_which)
    assert not (env["root"] / PROFILE_REL).exists()
    pre = _user_preflight()(str(env["root"]), None)
    assert pre == launcher.AgentPreflight(
        deploy_root=str(env["root"]),
        skills_dir=str(env["root"] / ".claude" / "skills"),
        warnings=(),
    )


def test_agent_preflight_default_root_expands_home(env):
    home = Path(env["tmp"] / "home")
    (home / "ostack-agent" / ".claude" / "skills").mkdir(parents=True)
    pre = _user_preflight()(None, None)
    assert pre.deploy_root == str(home / "ostack-agent")


def test_agent_preflight_through_cli_never_builds_provider(env):
    _write_config(env, _openai_agent())
    env["monkeypatch"].setattr(launcher, "agent_preflight", _user_preflight(0, "root"))

    def factory(agent_cfg, environ):
        raise AssertionError("provider must not be built")

    env["monkeypatch"].setattr(agent_app.OpenAICompatProvider, "from_config", factory)
    result = runner.invoke(agent_cli.app, ["ask", QUESTION])
    assert result.exit_code == 1
    assert result.stderr.startswith("ostack-agent: refusing to run as root")


# --------------------------------------------------------------------------
# 9. launcher path unchanged without openai-compat
# --------------------------------------------------------------------------


@pytest.fixture
def claude_deploy(env):
    (env["root"] / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, env["root"] / PROFILE_REL)
    return env


# claude-code has its own path since wiring part 3a
# (tests/test_agent_app_claude_code.py).
@pytest.mark.parametrize("agent", [None])
@pytest.mark.parametrize("args", [["ask", QUESTION], ["ask", "--json", QUESTION]])
def test_launcher_path_without_openai_compat(claude_deploy, monkeypatch, agent, args):
    _write_config(claude_deploy, agent)

    def no_agent_loop(*a, **kw):
        raise AssertionError("agent loop must not run")

    monkeypatch.setattr(agent_app, "run_ask", no_agent_loop)
    monkeypatch.setattr(agent_app, "run_ask_claude_code", no_agent_loop)
    _claude_preflight(monkeypatch)
    rec = Recorder()
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    agent_res = runner.invoke(agent_cli.app, args)
    tool_res = runner.invoke(cli.app, args)
    assert agent_res.exit_code == tool_res.exit_code == 0, agent_res.output
    assert len(rec.calls) == 2
    assert rec.calls[0] == rec.calls[1]
    expected = [
        CLAUDE,
        "-p",
        "--settings",
        str(claude_deploy["root"] / PROFILE_REL),
        *PERSONA_ARGS,
    ]
    if "--json" in args:
        expected += ["--output-format", "json"]
    assert rec.calls[0]["argv"] == expected
    assert rec.calls[0]["input"] == QUESTION.encode()
    assert agent_res.stderr == after_note(tool_res.stderr)


def test_invalid_config_falls_back_to_ostack_ask_error(claude_deploy, monkeypatch):
    path = _write_config(claude_deploy, "agent:\n  provider: nope\n")
    assert path.exists()
    monkeypatch.setattr(agent_app, "run_ask", lambda *a, **kw: pytest.fail("no agent loop"))
    monkeypatch.setattr(
        agent_app, "run_ask_claude_code", lambda *a, **kw: pytest.fail("no claude-code path")
    )
    agent_res = runner.invoke(agent_cli.app, ["ask", QUESTION])
    tool_res = runner.invoke(cli.app, ["ask", QUESTION])
    assert agent_res.exit_code == tool_res.exit_code == 1
    assert agent_res.stderr == after_note(tool_res.stderr) != ""


def test_ostack_ask_ignores_openai_compat(claude_deploy, monkeypatch):
    _write_config(claude_deploy, _openai_agent())
    monkeypatch.setattr(agent_app, "run_ask", lambda *a, **kw: pytest.fail("no agent loop"))
    _claude_preflight(monkeypatch)
    rec = Recorder()
    monkeypatch.setattr(cli, "launcher_run", rec.run_hook)
    result = runner.invoke(cli.app, ["ask", QUESTION])
    assert result.exit_code == 0
    assert rec.calls[0]["argv"][:2] == [CLAUDE, "-p"]


def test_agent_loop_config_selection(env):
    _write_config(env, None)
    assert agent_app.agent_loop_config() is None
    _write_config(env, "agent:\n  provider: claude-code\n")
    assert agent_app.agent_loop_config() is None
    _write_config(env, "agent: [1]\n")
    assert agent_app.agent_loop_config() is None
    _write_config(env, _openai_agent())
    cfg = agent_app.agent_loop_config()
    assert cfg is not None and cfg.agent.provider == "openai-compat"


def test_run_ask_refuses_non_openai_config(env):
    _write_config(env, None)
    factory = Factory(Scripted([]))
    code, _out, err = _run(load_config(), factory=factory)
    assert code == 1 and err == ["ostack-agent: agent.provider is not openai-compat"]
    assert factory.calls == []


# --------------------------------------------------------------------------
# 10. prompt module and import isolation
# --------------------------------------------------------------------------


def test_system_prompt_content():
    lowered = SYSTEM_PROMPT.lower()
    assert "read-only" in lowered
    for tool in ("ostack", "load_skill", "read_reference"):
        assert tool in SYSTEM_PROMPT
    for skill in ("openstack-info", "trace-request-id", "check-control-plane", "openstack-rca"):
        assert skill in SYSTEM_PROMPT
        assert (SKILLS_DIR / skill / "SKILL.md").is_file()
    assert "refuse" in lowered and "do not guess" in lowered and "evidence" in lowered
    # M5.2 item 8: "ostack-agent" is only the persona identity, never a command.
    assert SYSTEM_PROMPT.count("ostack-agent") == 1
    assert SYSTEM_PROMPT.startswith("You are ostack-agent, ")


def test_system_prompt_never_suggests_widening_permissions():
    # R3-10: one numbered rule for refused/denied commands.
    section = SYSTEM_PROMPT.split("\nRules:\n", 1)[1]
    rules = re.findall(r"^\d+\. (.*?)(?=^\d+\. |\Z)", section, re.MULTILINE | re.DOTALL)
    matching = [" ".join(r.split()).lower() for r in rules if "never suggest" in r.lower()]
    assert len(matching) == 1
    rule = matching[0]
    for phrase in (
        "refused",
        "denied",
        "403",
        "never suggest",
        "permissions",
        "allowlist",
        "settings",
        "/permissions",
        "sudoers",
        "policy",
        "admin credentials or any other credentials",
        "never offer a change to the cloud as a way around the refusal",
        "a 403 is final whatever role the credential has",
        "matching ostack command",
        "run the command themselves",
        "paste the output",
    ):
        assert phrase in rule, phrase
    assert SYSTEM_PROMPT.count("ostack-agent") == 1


def test_build_messages():
    messages = build_messages("q?")
    assert [(m.role, m.content) for m in messages] == [
        (ROLE_SYSTEM, SYSTEM_PROMPT),
        (ROLE_USER, "q?"),
    ]
    assert build_messages("q?") == messages and build_messages("q?") is not messages
    with pytest.raises(TypeError):
        build_messages(b"q")  # type: ignore[arg-type]


def test_prompt_module_imports():
    names = _imported_modules(PKG / "agent" / "prompt.py")
    assert {n.split(".")[0] for n in names} <= {"typing", "ostack_agent"}
    package = {n for n in names if n.startswith("ostack_agent")}
    assert package <= {
        "ostack_agent.agent.provider",
        "ostack_agent.agent.provider.ROLE_SYSTEM",
        "ostack_agent.agent.provider.ROLE_USER",
        "ostack_agent.agent.provider.Message",
        "ostack_agent.persona",
        "ostack_agent.persona.PERSONA",
    }


def _imports_agent_app(name: str) -> bool:
    if name.startswith("."):
        bare = name.lstrip(".")
        return bare == "agent_app" or bare.startswith("agent_app.")
    return name == "ostack_agent.agent_app" or name.startswith("ostack_agent.agent_app.")


def test_agent_app_import_matcher():
    assert _imports_agent_app("ostack_agent.agent_app")
    assert _imports_agent_app("ostack_agent.agent_app.run_ask")
    assert _imports_agent_app(".agent_app")
    assert not _imports_agent_app("ostack_agent.agent_apps")
    assert not _imports_agent_app("ostack_agent.agent")


def test_only_agent_cli_imports_agent_app():
    offenders = []
    checked = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        # tui/ is the full-screen chat of the agent application (M5.4).
        if rel in ("agent_app.py", "agent_cli.py") or rel.startswith("tui/"):
            continue
        checked.add(rel)
        names = _imported_modules(path)
        # `from ostack_agent import agent_app` records "ostack_agent.agent_app".
        if any(_imports_agent_app(n) for n in names):
            offenders.append(rel)
        if "agent_app" in path.read_text(encoding="utf-8"):
            offenders.append((rel, "string reference"))
    assert offenders == []
    for required in (
        "cli.py",
        "config.py",
        "launcher.py",
        "redact.py",
        "readonly.py",
        "claude_runner.py",
        "agent/loop.py",
        "agent/tools.py",
        "agent/prompt.py",
        "providers/openai_compat.py",
        "providers/claude_code.py",
        "api/client.py",
        "platform/base.py",
    ):
        assert required in checked


def test_agent_app_imports():
    names = _imported_modules(PKG / "agent_app.py")
    tops = {n.split(".")[0] for n in names}
    assert tops <= {
        "contextlib",
        "dataclasses",
        "datetime",
        "json",
        "os",
        "re",
        "shlex",  # claude_audit_argv: split only, never run (M5.4 item 1d)
        "stat",  # read_scenario: regular file check of `eval`
        "threading",  # ClosableClaudeSession (cancel event, lock)
        "sys",
        "time",
        "typing",
        "typer",
        "unicodedata",
        "ostack_agent",
    }
    package = {n for n in names if n.startswith("ostack_agent")}
    allowed_prefixes = (
        "ostack_agent.claude_runner",
        "ostack_agent.cli",
        "ostack_agent.launcher",
        # `ostack-agent eval` (M5 part 5b): parse, replay and score scenarios.
        "ostack_agent.agent.evaluate",
        "ostack_agent.agent.loop",
        "ostack_agent.agent.prompt",
        "ostack_agent.agent.provider",
        "ostack_agent.agent.skills",
        "ostack_agent.agent.transcript",
        # Audit log of openai-compat `ask` and line chat (M5.4 item 1b).
        "ostack_agent.audit",
        # The credential line of the line chat banner (M5.5 R4-e5b).
        "ostack_agent.doctor",
        "ostack_agent.config",
        "ostack_agent.exit_signals",
        "ostack_agent.export",
        # Stored provider token of the claude-code path (M5.2 item 13b).
        "ostack_agent.provider_token",
        "ostack_agent.providers.claude_code",
        "ostack_agent.providers.openai_compat",
        "ostack_agent.redact",
    )
    # The version of the banner, the two lazy banner imports of chat_banner
    # and the lazy spinner import of default_line_spinner
    # (test_agent_app_imports_tui_only_in_chat_banner).
    exact = {
        "ostack_agent",
        "ostack_agent.__version__",
        "ostack_agent.tui.banner",
        "ostack_agent.tui.banner.banner_lines",
        "ostack_agent.tui.view",
        "ostack_agent.tui.view.status_line",
        "ostack_agent.tui.line_spinner",
        "ostack_agent.tui.line_spinner.make_line_spinner",
    }
    for name in package - exact:
        assert name.startswith(allowed_prefixes), name
    # export: the only file writer, used by `/export` in chat. claude_runner:
    # the claude-code process of `ask` (wiring part 3a) and the session of
    # `chat` (wiring part 3b).
    claude = {n for n in names if "claude" in n}
    assert claude == {
        "ostack_agent.claude_runner",
        "ostack_agent.providers.claude_code",
        "ostack_agent.providers.claude_code.BASH_TOOL_NAME",
        "ostack_agent.providers.claude_code.STREAM_ENDED_EARLY",
        "ostack_agent.providers.claude_code.PROVIDER_NAME",
        "ostack_agent.providers.claude_code.ResultInfo",
        "ostack_agent.providers.claude_code.SessionInfo",
        "ostack_agent.providers.claude_code.ToolResultView",
        "ostack_agent.providers.claude_code.ToolUseView",
        # Messages of the Claude CLI itself (M5.2 item 13e).
        "ostack_agent.providers.claude_code.NOTICE_LOGIN",
        "ostack_agent.providers.claude_code.NOTICE_PROVIDER_ERROR",
        "ostack_agent.providers.claude_code.NOTICE_USAGE_LIMIT",
        "ostack_agent.providers.claude_code.ProviderNotice",
    }


def test_agent_app_imports_tui_only_in_chat_banner():
    tree = ast.parse((PKG / "agent_app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
            assert not any("tui" in n.split(".") for n in names), names
    lazy = []
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            for node in ast.walk(func):
                if isinstance(node, ast.ImportFrom) and "tui" in (node.module or "").split("."):
                    lazy.append((func.name, node.module, [a.name for a in node.names]))
    assert sorted(lazy) == [
        ("chat_banner", "ostack_agent.tui.banner", ["banner_lines"]),
        ("chat_banner", "ostack_agent.tui.view", ["status_line"]),
        ("default_line_spinner", "ostack_agent.tui.line_spinner", ["make_line_spinner"]),
    ]


def test_agent_app_uses_only_agent_preflight_from_launcher():
    tree = ast.parse((PKG / "agent_app.py").read_text(encoding="utf-8"))
    used = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "launcher"
    }
    # openai-compat: the light agent preflight. claude-code (`ask`, `chat`): the
    # full preflight, the clean environment and the secret variable names.
    assert used == {
        "agent_preflight",
        "AgentPreflight",
        "LaunchError",
        "preflight",
        "Preflight",
        "launch_env",
        "secret_env_names",
    }


def test_agent_app_starts_no_process():
    # claude_runner starts the claude-code process; agent_app itself never does.
    text = (PKG / "agent_app.py").read_text(encoding="utf-8")
    for word in ("subprocess", "os.system", "execv", "Popen", "shell=True"):
        assert word not in text
    tree = ast.parse(text)
    runner_calls = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "claude_runner"
    }
    assert runner_calls == {"run_stream", "ClaudeCodeSession", "TIMED_OUT", "CANCELLED"}


# --------------------------------------------------------------------------
# 11. wiring part 1 follow-ups (shared with chat)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pad", range(180, 200))
def test_key_across_line_cut_never_partly_shown(env, pad):
    cfg = _config(env)
    argv = ["logs", "a" * pad + FAKE_KEY]
    provider = Scripted([[_call("ostack", {"argv": argv})], [TextDelta("done")]])
    code, _out, err = _run(cfg, factory=Factory(provider))
    assert code == 0
    for line in err:
        assert FAKE_KEY[: agent_app.MIN_SCRUB_CHARS] not in line


@pytest.mark.parametrize("pad", range(380, 400))
def test_key_across_error_line_cut_never_partly_shown(env, pad):
    cfg = _config(env)
    factory = Factory(raises=ProviderError("b" * pad + FAKE_KEY))
    code, _out, err = _run(cfg, factory=factory)
    assert code == 1
    assert FAKE_KEY[: agent_app.MIN_SCRUB_CHARS] not in err[-1]


def test_display_line_scrubs_before_cut():
    text = "x" * 195 + FAKE_KEY
    assert agent_app.display_line(text, secrets=[FAKE_KEY]) == "x" * 195 + "***"
    assert agent_app.display_line(text, limit=197, secrets=[FAKE_KEY]) == "x" * 195 + "**"


class _BrokenWriter:
    def __init__(self, after: int = 0, exc: Optional[BaseException] = None) -> None:
        self.after = after
        self.lines: List[str] = []
        self.exc = exc if exc is not None else BrokenPipeError(32, "Broken pipe")

    def __call__(self, text: str) -> None:
        if len(self.lines) >= self.after:
            raise self.exc
        self.lines.append(text)


@pytest.mark.parametrize("exc", [BrokenPipeError(32, "Broken pipe"), OSError(5, "I/O error")])
@pytest.mark.parametrize("json_out", [False, True])
def test_stdout_write_error_exits_1(env, exc, json_out):
    cfg = _config(env)
    provider = Scripted([[TextDelta("answer")]])
    err: List[str] = []
    code = agent_app.run_ask(
        cfg,
        QUESTION,
        json_out=json_out,
        out=_BrokenWriter(0, exc),
        err=err.append,
        provider_factory=Factory(provider),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 1


@pytest.mark.parametrize("after", [0, 1, 2])
def test_stderr_write_error_exits_1(env, after):
    cfg = _config(env)
    provider = Scripted([[_call("ostack", {"argv": ["detect"]})], [TextDelta("a")]])
    out: List[str] = []
    code = agent_app.run_ask(
        cfg,
        QUESTION,
        out=out.append,
        err=_BrokenWriter(after),
        provider_factory=Factory(provider),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 1


def test_stderr_write_error_on_invalid_question_exits_1(env):
    cfg = _config(env)
    code = agent_app.run_ask(cfg, "", out=lambda t: None, err=_BrokenWriter(0))
    assert code == 1


def test_broken_pipe_through_cli_has_no_traceback(env):
    _write_config(env, _openai_agent())
    env["monkeypatch"].setattr(launcher, "agent_preflight", _user_preflight())
    env["monkeypatch"].setattr(
        agent_app.OpenAICompatProvider,
        "from_config",
        lambda *a: Scripted([[TextDelta("answer")]]),
    )

    def broken(text):
        raise BrokenPipeError(32, "Broken pipe")

    env["monkeypatch"].setattr(agent_app, "_stdout", broken)
    result = runner.invoke(agent_cli.app, ["ask", QUESTION])
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "Traceback" not in result.output


@pytest.mark.parametrize("answer", ["   ", "\n\n", " \t\n  \n"])
def test_whitespace_only_answer_not_printed(env, answer):
    cfg = _config(env)
    code, out, _err = _run(cfg, factory=Factory(Scripted([[TextDelta(answer)]])))
    assert code == 0 and out == []
