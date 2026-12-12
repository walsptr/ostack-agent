"""Tests for ``ostack-agent [chat]`` through the agent loop (``openai-compat``).

Line-based chat with a scripted fake provider and injected ``read_line``,
``out`` and ``err``: no network and no ``claude`` binary. Tool calls run the
real in-process ``ostack`` tool; platform detection is the conftest fake.
All keys below are fake values.
"""

import ast
import io
import json
import os
import re
import subprocess  # noqa: S404 - real-interpreter exit status tests
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import __version__, agent_app, agent_cli, cli, launcher
from ostack_agent.agent.prompt import SYSTEM_PROMPT, build_messages
from ostack_agent.agent.provider import (
    ROLE_ASSISTANT,
    ROLE_SYSTEM,
    ROLE_TOOL,
    ROLE_USER,
    Message,
    TextDelta,
)
from ostack_agent.config import Config
from ostack_agent.tui.banner import ASCII_ART, banner_lines
from tests.test_agent_app import (
    ENV_NAME,
    FAKE_KEY,
    FAKE_URL,
    Factory,
    Scripted,
    _call,
    _config,
    _openai_agent,
    _user_preflight,
    _write_config,
    make_env,
)
from tests.test_banner import CHAT_COLUMNS, strip_banner
from tests.test_cli_launcher import CLAUDE, REPO_PROFILE, Recorder, after_note
from tests.test_cli_launcher import _preflight as _claude_preflight

runner = CliRunner()
Q1 = "is the control plane healthy?"
Q2 = "and the computes?"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    return make_env(tmp_path, monkeypatch)


class Lines:
    """Scripted ``read_line``: returns the lines, then EOF; records prompts."""

    def __init__(self, items: Sequence[Any]) -> None:
        self.items = list(items)
        self.prompts: List[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.items:
            raise EOFError
        item = self.items.pop(0)
        if isinstance(item, BaseException) or (
            isinstance(item, type) and issubclass(item, BaseException)
        ):
            raise item
        return item


def _chat(
    cfg: Config, lines: Sequence[Any], factory: Any = None, **kw: Any
) -> Tuple[int, List[str], List[str], Lines]:
    out: List[str] = kw.pop("out_list", [])
    err: List[str] = []
    reader = Lines(lines)
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    kw.setdefault("out", out.append)
    kw.setdefault("err", err.append)
    strip = "columns" not in kw
    kw.setdefault("columns", lambda: CHAT_COLUMNS)
    code = agent_app.run_chat(cfg, read_line=reader, provider_factory=factory, **kw)
    if strip:
        # The banner is checked and removed (its own tests pass ``columns``).
        err[:] = strip_banner(err, agent_app.LINE_TIPS)
    return code, out, err, reader


def _answers(*texts: str) -> Scripted:
    return Scripted([[TextDelta(t)] for t in texts])


# --------------------------------------------------------------------------
# 1. routing
# --------------------------------------------------------------------------


@pytest.mark.parametrize("args", [[], ["chat"]])
def test_openai_compat_routes_to_run_chat(env, monkeypatch, args):
    _write_config(env, _openai_agent())
    calls: List[Dict[str, Any]] = []

    def fake_run_chat(cfg, **kw):
        calls.append({"cfg": cfg, **kw})
        return 0

    def never(*a, **kw):
        raise AssertionError("launcher must not run")

    monkeypatch.setattr(agent_app, "run_chat", fake_run_chat)
    monkeypatch.setattr(cli, "run_chat", never)
    monkeypatch.setattr(cli, "launcher_exec", never)
    monkeypatch.setattr(os, "execvp", never)
    monkeypatch.setattr(os, "execve", never)
    result = runner.invoke(agent_cli.app, args)
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    assert calls[0]["cfg"].agent.provider == "openai-compat"
    assert calls[0]["allow_user"] is None


@pytest.mark.parametrize("args", [[], ["chat"]])
def test_run_chat_exit_code_passed_through(env, monkeypatch, args):
    _write_config(env, _openai_agent())
    monkeypatch.setattr(agent_app, "run_chat", lambda cfg, **kw: 130)
    assert runner.invoke(agent_cli.app, args).exit_code == 130


def test_allow_user_reaches_agent_preflight(env, monkeypatch):
    _write_config(env, _openai_agent())
    seen: List[Tuple[Any, Any]] = []

    def preflight(deploy_root, allow_user):
        seen.append((deploy_root, allow_user))
        raise launcher.LaunchError("refusing to run as stack")

    monkeypatch.setattr(launcher, "agent_preflight", preflight)
    monkeypatch.setattr(
        agent_app.OpenAICompatProvider,
        "from_config",
        lambda *a: pytest.fail("provider must not be built"),
    )
    result = runner.invoke(agent_cli.app, ["chat", "--allow-user", "stack"])
    assert result.exit_code == 1
    assert seen == [(str(env["root"]), "stack")]
    assert result.stderr == "ostack-agent: refusing to run as stack\n"


@pytest.fixture
def claude_deploy(env):
    (env["root"] / "runtime").mkdir()
    (env["root"] / "runtime" / "claude-settings.json").write_bytes(REPO_PROFILE.read_bytes())
    return env


# claude-code has its own chat since wiring part 3b
# (tests/test_agent_app_claude_chat.py).
@pytest.mark.parametrize("agent", [None])
@pytest.mark.parametrize(
    "agent_args, ostack_args",
    [
        ([], ["chat"]),
        (["chat"], ["chat"]),
        (["chat", "--allow-user", "x"], ["chat", "--allow-user", "x"]),
    ],
)
def test_launcher_path_without_openai_compat(
    claude_deploy, monkeypatch, agent, agent_args, ostack_args
):
    _write_config(claude_deploy, agent)
    monkeypatch.setattr(agent_app, "run_chat", lambda *a, **kw: pytest.fail("no agent loop"))
    _claude_preflight(monkeypatch, name="x" if "x" in agent_args else "ostack-agent")
    rec = Recorder()
    monkeypatch.setattr(cli, "launcher_exec", rec.exec_hook)
    agent_res = runner.invoke(agent_cli.app, agent_args)
    os.chdir(claude_deploy["tmp"])
    tool_res = runner.invoke(cli.app, ostack_args)
    assert agent_res.exit_code == tool_res.exit_code == 0, agent_res.output
    assert len(rec.calls) == 2 and rec.calls[0] == rec.calls[1]
    assert rec.calls[0]["argv"][:2] == [CLAUDE, "--settings"]
    assert agent_res.stderr == after_note(tool_res.stderr)


@pytest.mark.parametrize("args", [[], ["chat"]])
def test_invalid_config_falls_back_to_ostack_chat_error(claude_deploy, monkeypatch, args):
    _write_config(claude_deploy, "agent:\n  provider: nope\n")
    monkeypatch.setattr(agent_app, "run_chat", lambda *a, **kw: pytest.fail("no agent loop"))
    calls: List[Any] = []
    real_chat = cli.run_chat

    def spy(allow_user=None):
        calls.append(allow_user)
        real_chat(allow_user=allow_user)

    monkeypatch.setattr(cli, "run_chat", spy)
    agent_res = runner.invoke(agent_cli.app, args)
    assert calls == [None]
    tool_res = runner.invoke(cli.app, ["chat"])
    assert agent_res.exit_code == tool_res.exit_code == 1
    assert agent_res.stderr == after_note(tool_res.stderr) != ""


def test_ostack_chat_never_runs_agent_loop(claude_deploy, monkeypatch):
    _write_config(claude_deploy, _openai_agent())
    monkeypatch.setattr(agent_app, "run_chat", lambda *a, **kw: pytest.fail("no agent loop"))
    _claude_preflight(monkeypatch)
    rec = Recorder()
    monkeypatch.setattr(cli, "launcher_exec", rec.exec_hook)
    result = runner.invoke(cli.app, ["chat"])
    assert result.exit_code == 0
    assert rec.calls[0]["argv"][0] == CLAUDE


def test_run_chat_refuses_non_openai_config(env):
    _write_config(env, None)
    from ostack_agent.config import load_config

    factory = Factory(Scripted([]))
    code, _out, err, reader = _chat(load_config(), ["hi"], factory)
    assert code == 1 and err == ["ostack-agent: agent.provider is not openai-compat"]
    assert factory.calls == [] and reader.prompts == []


# --------------------------------------------------------------------------
# 2. preflight and setup
# --------------------------------------------------------------------------


def test_preflight_failure_builds_no_provider(env):
    cfg = _config(env)
    factory = Factory(Scripted([]))
    code, out, err, reader = _chat(cfg, [Q1], factory, preflight=_user_preflight(0, "root"))
    assert code == 1
    assert factory.calls == [] and out == [] and reader.prompts == []
    assert err[0].startswith("ostack-agent: refusing to run as root")


def test_provider_setup_error_static(env):
    cfg = _config(env)
    code, out, err, reader = _chat(cfg, [Q1], None, environ={})
    assert code == 1 and out == [] and reader.prompts == []
    assert err == [
        f"ostack-agent: openai-compat: environment variable {ENV_NAME} is not set or empty"
    ]


def test_symlinked_skills_dir_exits_1(env):
    cfg = _config(env)
    real = env["root"] / ".claude" / "skills"
    moved = env["tmp"] / "skills-real"
    real.rename(moved)
    real.symlink_to(moved)
    code, _out, err, _r = _chat(cfg, [Q1], Factory(Scripted([])))
    assert code == 1 and err[-1] == agent_app.SKILLS_UNUSABLE


def test_header_once_without_base_url(env):
    cfg = _config(env)
    code, out, err, _r = _chat(cfg, [Q1, Q2], Factory(_answers("a1", "a2")))
    assert code == 0
    assert out == ["a1", "a2"]
    headers = [line for line in err if line.startswith("provider:")]
    assert headers == ["provider: openai-compat, model: example-model"]
    assert not any("127.0.0.1" in line or "KEYPART" in line for line in err)


# --------------------------------------------------------------------------
# 3. reading loop
# --------------------------------------------------------------------------


def test_prompt_only_through_read_line_and_stdout_only_answers(env):
    cfg = _config(env)
    provider = Scripted(
        [[_call("ostack", {"argv": ["detect"]})], [TextDelta("answer one")], [TextDelta("two")]]
    )
    code, out, err, reader = _chat(cfg, [Q1, Q2], Factory(provider))
    assert code == 0
    assert out == ["answer one", "two"]
    assert reader.prompts == ["> ", "> ", "> "]
    assert "> ostack detect" in err


@pytest.mark.parametrize("blank", ["", "   ", "\t", " \t  "])
def test_blank_lines_start_no_turn(env, blank):
    cfg = _config(env)
    provider = _answers("x")
    code, out, _err, reader = _chat(cfg, [blank, blank], Factory(provider))
    assert code == 0 and out == [] and provider.calls == []
    assert len(reader.prompts) == 3


def test_invalid_question_static_message_and_session_continues(env):
    cfg = _config(env)
    long_q = "secretword " * 1000
    provider = _answers("fine")
    code, out, err, _r = _chat(cfg, [long_q, "\ud800 bad", Q1], Factory(provider))
    assert code == 0
    assert out == ["fine"]
    assert len(provider.calls) == 1
    assert "ostack-agent chat: question is too long (max 8000 characters)" in err
    assert not any("secretword" in line for line in err)
    assert sum(line.startswith("ostack-agent chat: ") for line in err) == 2


@pytest.mark.parametrize("ending", [[], ["/exit"], ["/quit"], ["  /exit  "]])
def test_eof_and_exit_commands(env, ending):
    cfg = _config(env)
    provider = _answers("a", "should not run")
    code, out, _err, reader = _chat(cfg, [Q1, *ending, Q2], Factory(provider))
    assert code == 0
    if ending:
        assert out == ["a"] and len(provider.calls) == 1
    else:
        # No exit command: Q2 runs, then EOF.
        assert out == ["a", "should not run"]


def test_default_read_line_prompt_on_stderr(monkeypatch):
    stdin = io.StringIO("first line\r\nsecond\n")
    stderr = io.StringIO()
    stdout = io.StringIO()
    monkeypatch.setattr("sys.stdin", stdin)
    monkeypatch.setattr("sys.stderr", stderr)
    monkeypatch.setattr("sys.stdout", stdout)
    assert agent_app._read_line("> ") == "first line"
    assert agent_app._read_line("> ") == "second"
    with pytest.raises(EOFError):
        agent_app._read_line("> ")
    assert stderr.getvalue() == "> > > "
    assert stdout.getvalue() == ""


def test_default_read_line_bounds_long_lines(monkeypatch):
    limit = agent_app.MAX_INPUT_CHARS
    stdin = io.StringIO("x" * (limit * 3 + 5) + "\nnext\n")
    monkeypatch.setattr("sys.stdin", stdin)
    monkeypatch.setattr("sys.stderr", io.StringIO())
    line = agent_app._read_line("> ")
    assert len(line) == limit
    assert cli.question_problem(line) is not None
    # The tail of the long line is discarded, not read as the next question.
    assert agent_app._read_line("> ") == "next"


@pytest.mark.parametrize("exc", [OSError("io"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "x")])
def test_unreadable_input_exits_1(env, exc):
    cfg = _config(env)
    code, _out, err, _r = _chat(cfg, [exc], Factory(_answers()))
    assert code == 1 and err[-1] == agent_app.INPUT_UNREADABLE


# --------------------------------------------------------------------------
# 4. conversation context
# --------------------------------------------------------------------------


def test_second_turn_carries_first_turn_messages(env):
    cfg = _config(env)
    provider = Scripted(
        [
            [TextDelta("checking"), _call("ostack", {"argv": ["detect"]}, "c1")],
            [TextDelta("all good")],
            [TextDelta("computes fine")],
        ]
    )
    code, out, _err, _r = _chat(cfg, [Q1, Q2], Factory(provider))
    assert code == 0 and out == ["all good", "computes fine"]
    assert list(provider.calls[0]) == build_messages(Q1)
    second = provider.calls[2]
    assert [m.role for m in second].count(ROLE_SYSTEM) == 1
    assert second[0] == Message(role=ROLE_SYSTEM, content=SYSTEM_PROMPT)
    assert second[1] == Message(role=ROLE_USER, content=Q1)
    assert second[2].role == ROLE_ASSISTANT and second[2].tool_calls[0].id == "c1"
    assert second[3].role == ROLE_TOOL and second[3].tool_call_id == "c1"
    assert second[4] == Message(role=ROLE_ASSISTANT, content="all good")
    assert second[5] == Message(role=ROLE_USER, content=Q2)
    assert len(second) == 6


def test_stopped_turn_keeps_history_and_session_continues(env):
    cfg = _config(env, extra="  max_steps: 1\n")
    provider = Scripted(
        [
            [TextDelta("partial"), _call("ostack", {"argv": ["detect"]}, "c9")],
            [TextDelta("second answer")],
        ]
    )
    code, out, err, _r = _chat(cfg, [Q1, Q2], Factory(provider))
    assert code == 0
    assert out == ["partial", "second answer"]
    assert "ostack-agent: turn stopped (max_steps)" in err
    second = provider.calls[1]
    assert [m.role for m in second] == [
        ROLE_SYSTEM,
        ROLE_USER,
        ROLE_ASSISTANT,
        ROLE_TOOL,
        ROLE_USER,
    ]
    assert second[3].tool_call_id == "c9"


def test_provider_error_turn_continues(env):
    cfg = _config(env)
    provider = Scripted([RuntimeError("boom " + FAKE_KEY), [TextDelta("ok")]])
    code, out, err, _r = _chat(cfg, [Q1, Q2], Factory(provider))
    assert code == 0 and out == ["ok"]
    assert "ostack-agent: turn stopped (error): provider error (RuntimeError)" in err
    assert not any(FAKE_KEY in line for line in err)


# --------------------------------------------------------------------------
# 5. context limits
# --------------------------------------------------------------------------


def test_too_many_messages_refused_without_provider_call(env, monkeypatch):
    cfg = _config(env)
    monkeypatch.setattr(agent_app, "MAX_CHAT_MESSAGES", 3)
    provider = _answers("a1", "a2", "a3")
    code, out, err, _r = _chat(cfg, [Q1, Q2, "/clear", Q2], Factory(provider))
    assert code == 0
    # Q1: 3 messages after the turn; Q2 would make 3 + 1 = 4 > 3.
    assert out == ["a1", "a2"]
    assert err.count(agent_app.CONVERSATION_TOO_LONG) == 1
    assert len(provider.calls) == 2
    # After /clear the system prompt is back at the start.
    assert list(provider.calls[1]) == build_messages(Q2)


def test_too_many_chars_refused(env, monkeypatch):
    cfg = _config(env)
    monkeypatch.setattr(agent_app, "MAX_CHAT_CHARS", len(SYSTEM_PROMPT) + 50)
    provider = _answers("x" * 60, "never")
    code, out, err, _r = _chat(cfg, [Q1, Q2], Factory(provider))
    assert code == 0 and len(provider.calls) == 1
    assert err[-1] == "ostack-agent: conversation too long; use /clear"


def test_conversation_too_long_rules():
    assert not agent_app.conversation_too_long(build_messages(Q1))
    many = build_messages(Q1) + [Message(role=ROLE_USER, content="q")] * 400
    assert agent_app.conversation_too_long(many)
    big = build_messages("x" * (agent_app.MAX_CHAT_CHARS + 1))
    assert agent_app.conversation_too_long(big)
    assert agent_app.MAX_CHAT_MESSAGES == 400 and agent_app.MAX_CHAT_CHARS == 1_000_000


# --------------------------------------------------------------------------
# 6. slash commands
# --------------------------------------------------------------------------


def test_help_lists_commands_on_stderr(env):
    cfg = _config(env)
    provider = _answers()
    code, out, err, _r = _chat(cfg, ["/help"], Factory(provider))
    assert code == 0 and out == [] and provider.calls == []
    text = "\n".join(err)
    for command in ("/help", "/clear", "/export [FILE.md]", "/exit", "/quit"):
        assert command in text


def test_clear_restarts_with_build_messages(env):
    cfg = _config(env)
    provider = _answers("a1", "a2")
    code, _out, err, _r = _chat(cfg, [Q1, " /clear ", Q2], Factory(provider))
    assert code == 0
    assert list(provider.calls[1]) == build_messages(Q2)
    assert agent_app.CONVERSATION_CLEARED in err


@pytest.mark.parametrize(
    "line", ["/foo", "/exportx secret-file.md", "/EXPORT", "/", "/HELP", "/exit now"]
)
def test_unknown_command_not_echoed(env, line):
    cfg = _config(env)
    provider = _answers("x")
    code, out, err, _r = _chat(cfg, [line], Factory(provider))
    assert code == 0 and out == [] and provider.calls == []
    assert err[-1] == agent_app.UNKNOWN_COMMAND
    fixed = (
        "provider: openai-compat, model: example-model",
        agent_app.UNKNOWN_COMMAND,
    )
    assert all(e in fixed for e in err)


def test_text_not_starting_with_slash_is_a_question(env):
    cfg = _config(env)
    provider = _answers("logs are in /var/log")
    code, out, _err, _r = _chat(cfg, ["what is in /var/log? /help"], Factory(provider))
    assert code == 0 and out == ["logs are in /var/log"]
    assert provider.calls[0][-1].content == "what is in /var/log? /help"


# --------------------------------------------------------------------------
# 7. Ctrl-C
# --------------------------------------------------------------------------


def test_ctrl_c_during_turn_drops_it(env):
    cfg = _config(env)
    provider = Scripted([[TextDelta("a1")], KeyboardInterrupt(), [TextDelta("a3")]])
    code, out, err, _r = _chat(cfg, [Q1, Q2, "third"], Factory(provider))
    assert code == 0
    assert out == ["a1", "a3"]
    assert agent_app.INTERRUPTED in err
    third = provider.calls[2]
    # Q2 is gone from the history: Q1 turn, then the third question.
    assert [m.content for m in third if m.role == ROLE_USER] == [Q1, "third"]


def test_ctrl_c_while_waiting_exits_130(env):
    cfg = _config(env)
    code, out, err, _r = _chat(cfg, [Q1, KeyboardInterrupt], Factory(_answers("a1")))
    assert code == 130
    assert out == ["a1"] and err[-1] == agent_app.INTERRUPTED


def test_ctrl_c_through_cli_has_no_traceback(env, monkeypatch):
    _write_config(env, _openai_agent())
    monkeypatch.setattr(launcher, "agent_preflight", _user_preflight())
    monkeypatch.setattr(agent_app.OpenAICompatProvider, "from_config", lambda *a: _answers("never"))

    def interrupt(prompt):
        raise KeyboardInterrupt

    monkeypatch.setattr(agent_app, "_read_line", interrupt)
    result = runner.invoke(agent_cli.app, ["chat"])
    assert result.exit_code == 130
    assert "Traceback" not in result.output
    assert result.stderr.endswith("ostack-agent: interrupted\n")


# --------------------------------------------------------------------------
# 8. output per turn
# --------------------------------------------------------------------------


def test_answer_cleaned_redacted_and_scrubbed(env):
    cfg = _config(env)
    provider = Scripted(
        [
            [
                _call("ostack", {"argv": ["detect", FAKE_KEY]}),
            ],
            [TextDelta("\x1b[31mred\x1b[0m password=hunter2 " + FAKE_KEY + " " + FAKE_URL)],
        ]
    )
    code, out, err, _r = _chat(cfg, [Q1], Factory(provider))
    assert code == 0
    assert len(out) == 1
    assert "\x1b" not in out[0] and "hunter2" not in out[0]
    assert FAKE_KEY not in out[0] and FAKE_URL not in out[0]
    assert "> ostack detect ***" in err
    assert any(line.startswith("  exit_code ") for line in err)


# --------------------------------------------------------------------------
# 9. follow-ups: scrub before cut, write errors, blank answer
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pad", range(180, 200))
def test_key_across_line_cut_never_partly_shown(env, pad):
    cfg = _config(env)
    argv = ["logs", "a" * pad + FAKE_KEY]
    provider = Scripted([[_call("ostack", {"argv": argv})], [TextDelta("done")]])
    code, _out, err, _r = _chat(cfg, [Q1], Factory(provider))
    assert code == 0
    for line in err:
        assert FAKE_KEY[: agent_app.MIN_SCRUB_CHARS] not in line


class Broken:
    def __init__(self, after: int = 0, exc: Optional[BaseException] = None) -> None:
        self.after = after
        self.lines: List[str] = []
        self.exc = exc or BrokenPipeError(32, "Broken pipe")

    def __call__(self, text: str) -> None:
        if len(self.lines) >= self.after:
            raise self.exc
        self.lines.append(text)


@pytest.mark.parametrize("exc", [BrokenPipeError(32, "Broken pipe"), OSError(5, "I/O error")])
def test_stdout_write_error_exits_1(env, exc):
    cfg = _config(env)
    provider = _answers("a1", "a2")
    code, _out, _err, reader = _chat(cfg, [Q1, Q2], Factory(provider), out=Broken(0, exc))
    assert code == 1
    assert len(provider.calls) == 1 and len(reader.prompts) == 1


@pytest.mark.parametrize("after", [0, 1, 2, 3])
def test_stderr_write_error_exits_1(env, after):
    cfg = _config(env)
    provider = Scripted([[_call("ostack", {"argv": ["detect"]})], [TextDelta("a")]])
    code, _out, _err, _r = _chat(cfg, [Q1, Q2], Factory(provider), err=Broken(after))
    assert code == 1


def test_whitespace_only_answer_not_printed(env):
    cfg = _config(env)
    code, out, _err, _r = _chat(cfg, [Q1], Factory(_answers("  \n \t \n")))
    assert code == 0 and out == []


# --------------------------------------------------------------------------
# 10. isolation
# --------------------------------------------------------------------------


def test_agent_app_reads_no_files_and_starts_no_process():
    text = Path(agent_app.__file__).read_text(encoding="utf-8")
    for word in ("subprocess", "os.system", "execv", "Popen", "write_text", "read_text"):
        assert word not in text
    # No builtin open(). os.open: /dev/null after a broken pipe, and the
    # read-only scenario reader of `ostack-agent eval` (fixed flags).
    assert re.findall(r"(?<![\w.])open\(", text) == []
    assert re.findall(r"os\.open\(([^)]*)\)", text) == [
        "os.devnull, os.O_WRONLY",
        "os.path.join(directory, name",
        "EVAL_SCENARIO_FILE, _FILE_FLAGS, dir_fd=dir_fd",
    ]
    assert agent_app._DIR_FLAGS & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) == 0
    assert agent_app._FILE_FLAGS & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC) == 0


def test_broken_pipe_through_cli_has_no_traceback(env, monkeypatch):
    _write_config(env, _openai_agent())
    monkeypatch.setattr(launcher, "agent_preflight", _user_preflight())
    monkeypatch.setattr(agent_app.OpenAICompatProvider, "from_config", lambda *a: _answers("a"))

    def broken(text):
        raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(agent_app, "_stdout", broken)
    monkeypatch.setattr(agent_app, "_read_line", Lines([Q1, Q2]))
    result = runner.invoke(agent_cli.app, ["chat"])
    assert result.exit_code == 1
    assert "Traceback" not in result.output


def test_silence_ignores_streams_without_a_file_descriptor():
    agent_app._silence(io.StringIO())  # no fileno(): nothing to redirect


# Real interpreter: the exit status after a failed write must be 1, not the
# 120 that Python uses when the final flush of stdout/stderr fails. The
# conftest fixtures do not reach the child: its audit log is an explicit
# AuditLog under the temporary home in argv[2], and the passwd home lookup
# fails, so no default log can ever reach the real home. The banner's
# credential probe is replaced, so the child never runs the real ostack.
CHILD_SCRIPT = """
import functools
import sys

from ostack_agent import agent_app, launcher, provider_token
from ostack_agent.agent.provider import Provider, TextDelta
from ostack_agent.audit import AuditLog
from ostack_agent.config import load_config


def no_real_home():
    raise KeyError("the child must not use the real home")


provider_token.passwd_home = no_real_home
agent_app.new_audit_log = no_real_home
agent_app.credential_probe = lambda: None  # never the real ostack child


class Stub(Provider):
    def stream(self, messages, tools):
        yield TextDelta("answer " + "x" * 200)


preflight = functools.partial(
    launcher.agent_preflight, geteuid=lambda: 1001, username=lambda uid: "ostack-agent"
)
kw = dict(
    provider_factory=lambda cfg, env: Stub(),
    preflight=preflight,
    audit=AuditLog(home=sys.argv[2]),
)
cfg = load_config()
if sys.argv[1] == "ask":
    code = agent_app.run_ask(cfg, "is the control plane healthy?", **kw)
else:
    code = agent_app.run_chat(cfg, **kw)
sys.exit(code)
"""


def _child_env(env: Dict[str, Any]) -> Dict[str, str]:
    _write_config(env, _openai_agent())
    child = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    child[ENV_NAME] = FAKE_KEY
    return child


def _child_audit_file(env: Dict[str, Any]) -> Path:
    return env["tmp"] / "child-home" / ".local" / "state" / "ostack-agent" / "audit.jsonl"


def _run_child(env: Dict[str, Any], mode: str, stdout: Any, stderr: Any) -> int:
    script = env["tmp"] / "child.py"
    script.write_text(CHILD_SCRIPT, encoding="utf-8")
    home = env["tmp"] / "child-home"
    home.mkdir(mode=0o700, exist_ok=True)
    proc = subprocess.run(  # noqa: S603 - fixed argv, test interpreter
        [sys.executable, str(script), mode, str(home)],
        input=b"q1\nq2\n",
        stdout=stdout,
        stderr=stderr,
        env=_child_env(env),
        cwd=str(env["tmp"]),
        timeout=60,
        check=False,
    )
    return proc.returncode


def _closed_pipe() -> int:
    read_end, write_end = os.pipe()
    os.close(read_end)  # every write gets EPIPE (Python ignores SIGPIPE)
    return write_end


@pytest.mark.parametrize("mode", ["ask", "chat"])
@pytest.mark.parametrize("stream", ["stdout", "stderr", "both"])
def test_real_process_closed_pipe_exits_1(env, mode, stream):
    fds = []
    try:
        out = err = subprocess.DEVNULL
        if stream in ("stdout", "both"):
            out = _closed_pipe()
            fds.append(out)
        if stream in ("stderr", "both"):
            err = _closed_pipe()
            fds.append(err)
        assert _run_child(env, mode, out, err) == 1
    finally:
        for fd in fds:
            os.close(fd)


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@pytest.mark.parametrize("mode", ["ask", "chat"])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_real_process_full_device_exits_1(env, mode, stream):
    with open("/dev/full", "wb") as full:
        out = full if stream == "stdout" else subprocess.DEVNULL
        err = full if stream == "stderr" else subprocess.DEVNULL
        assert _run_child(env, mode, out, err) == 1


@pytest.mark.parametrize("mode", ["ask", "chat"])
def test_real_process_happy_path_exits_0(env, mode):
    assert _run_child(env, mode, subprocess.DEVNULL, subprocess.DEVNULL) == 0
    # The child wrote its audit records under the temporary home.
    lines = _child_audit_file(env).read_text(encoding="ascii").splitlines()
    questions = [json.loads(line)["question"] for line in lines]
    assert questions == (["is the control plane healthy?"] if mode == "ask" else ["q1", "q2"])


def test_prompt_write_failure_is_an_output_failure(env, monkeypatch):
    class Failing(io.StringIO):
        def write(self, text):
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr("sys.stderr", Failing())
    monkeypatch.setattr("sys.stdin", io.StringIO("q1\n"))
    cfg = _config(env)
    err: List[str] = []
    provider = _answers("never")
    code = agent_app.run_chat(
        cfg,
        out=lambda t: None,
        err=err.append,
        provider_factory=Factory(provider),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 1
    assert provider.calls == []
    assert agent_app.INPUT_UNREADABLE not in err


# --------------------------------------------------------------------------
# 11. README
# --------------------------------------------------------------------------


def test_readme_documents_openai_compat_chat():
    text = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    start = text.index("### `ostack-agent chat` with `openai-compat`")
    section = text[start : text.index("\n## ", start)]
    flat = " ".join(section.split())
    for phrase in (
        "`ostack-agent` (no arguments) and `ostack-agent chat [--allow-user NAME]`",
        "`/help`",
        "`/clear`",
        "`/exit` or `/quit`",
        "`unknown command`",
        "400 messages or 1,000,000 characters",
        "`conversation too long; use /clear`",
        "Ctrl-C during a turn drops that turn",
        "exit code 130",
        "kept in memory only",
        "gone when the chat ends",
        "**Data leaves the host**",
        "exactly `ostack chat`",
    ):
        assert phrase in flat, phrase


# --------------------------------------------------------------------------
# launch banner (M5.2 item 1)
# --------------------------------------------------------------------------


def _banner(err: Sequence[str]) -> List[str]:
    """The banner lines (up to the tips line) that are not the provider header."""
    head = err[: err.index(agent_app.LINE_TIPS) + 1]
    return [line for line in head if not line.startswith("provider: ")]


def test_chat_banner_on_stderr_once_before_ready(env):
    cfg = _config(env)
    code, out, err, _r = _chat(cfg, ["/exit"], Factory(_answers()), columns=lambda: 120)
    assert code == 0 and out == []
    status = "platform: rhosp | cloud: - | provider: openai-compat | model: example-model"
    expected = banner_lines(
        __version__, status, 120, agent_app.LINE_TIPS, agent_app.CREDENTIAL_UNREADABLE
    )
    assert _banner(err) == expected
    # The tips are written once (M5.5 R4-d: no second ready line).
    assert sum("/help" in line and "/exit" in line for line in err) == 1
    assert err.count(agent_app.LINE_TIPS) == 1
    assert err.count(f"ostack-agent {__version__}") == 1
    assert ASCII_ART[1] in err
    assert "/help" in agent_app.LINE_TIPS and "/exit" in agent_app.LINE_TIPS


def test_chat_banner_compact_and_width_fallback(env):
    cfg = _config(env)
    _c, _o, err, _r = _chat(cfg, [], Factory(_answers()), columns=lambda: 40)
    banner = _banner(err)
    assert len(banner) == 4 and all(len(line) <= 40 for line in banner)
    assert not any(art in err for art in ASCII_ART)

    def broken() -> int:
        raise OSError("no terminal")

    _c, _o, err, _r = _chat(cfg, [], Factory(_answers()), columns=broken)
    assert _banner(err)[: len(ASCII_ART)] == list(ASCII_ART)


def test_chat_banner_scrubs_secrets(env):
    env["monkeypatch"].setenv(ENV_NAME, FAKE_KEY)
    cfg = _config(env)
    cfg = replace(
        cfg, cloud="lab password=hunter2", agent=replace(cfg.agent, model=f"model-{FAKE_KEY}")
    )
    code, out, err, _r = _chat(cfg, [], Factory(_answers()), columns=lambda: 200)
    assert code == 0 and out == []
    text = "\n".join(err)
    assert "hunter2" not in text and FAKE_KEY not in text and FAKE_URL not in text
    status = [line for line in _banner(err) if line.startswith("platform: ")]
    assert len(status) == 1 and "password=***" in status[0]


def test_stderr_columns_default(monkeypatch):
    monkeypatch.setattr(os, "get_terminal_size", lambda fd: os.terminal_size((132, 40)))
    assert agent_app.stderr_columns() == 132

    def fail(fd: int) -> Any:
        raise OSError("not a terminal")

    monkeypatch.setattr(os, "get_terminal_size", fail)
    assert agent_app.stderr_columns() == agent_app.BANNER_FALLBACK_COLUMNS == 80
    monkeypatch.setattr(sys, "stderr", None)
    assert agent_app.stderr_columns() == 80


def test_chat_banner_default_width_from_stderr(env, monkeypatch):
    monkeypatch.setattr(agent_app, "stderr_columns", lambda: 50)
    # columns=None: the default width source (the helper injects one otherwise).
    _c, _o, err, _r = _chat(_config(env), [], Factory(_answers()), columns=None)
    assert all(len(line) <= 50 for line in _banner(err))
    assert not any(art in err for art in ASCII_ART)


def test_ask_prints_no_banner(env, monkeypatch):
    def never(*a: Any, **kw: Any) -> None:
        raise AssertionError("ask must not print the banner")

    monkeypatch.setattr(agent_app, "chat_banner", never)
    out: List[str] = []
    err: List[str] = []
    code = agent_app.run_ask(
        _config(env),
        Q1,
        out=out.append,
        err=err.append,
        provider_factory=Factory(_answers("fine")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 0 and out == ["fine"]
    assert f"ostack-agent {__version__}" not in err
    assert not any(art in err for art in ASCII_ART)


def test_eval_prints_no_banner(env, monkeypatch):
    from tests.test_agent_eval_cli import NAME, _eval
    from tests.test_agent_eval_cli import _provider as _eval_provider

    def never(*a: Any, **kw: Any) -> None:
        raise AssertionError("eval must not print the banner")

    monkeypatch.setattr(agent_app, "chat_banner", never)
    _write_config(env, _openai_agent())
    code, out, err = _eval([NAME], provider=_eval_provider())
    assert code == 0
    assert not any(art in out + err for art in ASCII_ART)
    assert f"ostack-agent {__version__}" not in out + err


def test_chat_banner_called_only_by_the_line_chats():
    import ast

    tree = ast.parse(Path(agent_app.__file__).read_text(encoding="utf-8"))
    callers = []
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            for node in ast.walk(func):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "chat_banner"
                ):
                    callers.append(func.name)
    assert sorted(callers) == ["run_chat", "run_chat_claude_code"]


# --------------------------------------------------------------------------
# line-mode spinner (stderr TTY only)
# --------------------------------------------------------------------------


def assert_screen_clean(log: Sequence[Tuple[str, Any]]) -> None:
    """Every chat write and every read happens with no spinner line on screen."""
    from tests.test_line_spinner import is_erase

    shown = False
    for kind, text in log:
        if kind == "spin":
            shown = not is_erase(text)
        else:
            assert not shown, f"{kind} {text!r} written over the spinner line"


def _spin_chat(
    cfg: Config, lines: Sequence[Any], factory: Any, probe: Any, **kw: Any
) -> Tuple[int, List[Tuple[str, Any]]]:
    reader = Lines(lines)

    def read_line(prompt: str) -> str:
        probe.log.append(("read", probe.active()))
        return reader(prompt)

    kw.setdefault("err", probe.err)
    code = agent_app.run_chat(
        cfg,
        read_line=read_line,
        provider_factory=factory,
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        out=probe.out,
        columns=lambda: CHAT_COLUMNS,
        spinner_factory=probe,
        **kw,
    )
    return code, probe.log


def _tool_turns() -> Scripted:
    return Scripted(
        [
            [TextDelta("checking"), _call("ostack", {"argv": ["detect"]}, "c1")],
            [TextDelta("all good")],
            [TextDelta("computes fine")],
        ]
    )


def test_spinner_runs_during_each_turn_only(env):
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()
    code, log = _spin_chat(_config(env), [Q1, Q2], Factory(_tool_turns()), probe)
    assert code == 0
    assert len(probe.spinners) == 2  # one per turn
    probe.assert_all_stopped()
    # Never while waiting for input.
    assert [item for item in log if item[0] == "read"] == [("read", False)] * 3
    assert_screen_clean(log)
    assert [text for kind, text in log if kind == "out"] == ["all good", "computes fine"]
    # The tool lines were written while the spinner ran (erased first).
    tool = log.index(("err", "> ostack detect"))
    assert log[tool - 1][0] == "spin"
    assert log[tool - 2][0] == "spin"  # the frame drawn at start, then its erase


def test_spinner_line_is_fixed_and_never_secret(env):
    from tests.test_line_spinner import SpinnerProbe, frame

    probe = SpinnerProbe()
    provider = Scripted([[TextDelta("token " + FAKE_KEY)]])
    _spin_chat(_config(env), [Q1], Factory(provider), probe)
    spins = [text for kind, text in probe.log if kind == "spin"]
    assert spins[0] == frame(0)
    assert not any(FAKE_KEY in text or "token" in text for text in spins)
    assert not any("\x1b" in text for text in spins)


@pytest.mark.parametrize(
    "tty, environ", [(False, {"TERM": "xterm"}), (False, {}), (True, {"TERM": "dumb"})]
)
def test_no_tty_or_dumb_term_output_identical(env, tty, environ):
    from ostack_agent.tui.line_spinner import make_line_spinner

    made: List[Any] = []

    def factory() -> Any:
        spinner = make_line_spinner(
            lambda text: pytest.fail("no spinner write"),
            lambda: CHAT_COLUMNS,
            isatty=lambda: tty,
            environ=environ,
        )
        made.append(spinner)
        return spinner

    cfg = _config(env)
    plain = _chat(cfg, [Q1, Q2], Factory(_tool_turns()))
    spun = _chat(cfg, [Q1, Q2], Factory(_tool_turns()), spinner_factory=factory)
    assert made == [None, None]
    assert spun[:3] == plain[:3]


def test_injected_err_uses_no_default_spinner(env, monkeypatch):
    monkeypatch.setattr(agent_app, "default_line_spinner", lambda: pytest.fail("no spinner"))
    code, out, _err, _r = _chat(_config(env), [Q1], Factory(_answers("ok")))
    assert code == 0 and out == ["ok"]


def test_default_streams_use_default_spinner(env, monkeypatch, capsys):
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()
    monkeypatch.setattr(agent_app, "default_line_spinner", probe)
    code = agent_app.run_chat(
        _config(env),
        read_line=Lines([Q1]),
        provider_factory=Factory(_answers("ok")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        columns=lambda: CHAT_COLUMNS,
    )
    assert code == 0
    assert len(probe.spinners) == 1
    probe.assert_all_stopped()
    assert capsys.readouterr().out == "ok\n"


def _clock_jumps() -> Any:
    state = {"now": 0.0}

    def clock() -> float:
        state["now"] += 10_000.0
        return state["now"]

    return clock


@pytest.mark.parametrize(
    "case, extra, expected_err",
    [
        ("done", "", None),
        ("error", "", "ostack-agent: turn stopped (error)"),
        ("max_steps", "  max_steps: 1\n", "ostack-agent: turn stopped (max_steps)"),
        ("timeout", "", "ostack-agent: turn stopped (timeout)"),
        ("interrupt", "", "ostack-agent: interrupted"),
    ],
)
def test_spinner_stopped_on_every_turn_end(env, case, extra, expected_err):
    from tests.test_line_spinner import SpinnerProbe

    steps: Dict[str, List[Any]] = {
        "done": [[TextDelta("ok")]],
        "error": [RuntimeError("boom")],
        "max_steps": [[_call("ostack", {"argv": ["detect"]}, "c1")]],
        "timeout": [[_call("ostack", {"argv": ["detect"]}, "c1")], [TextDelta("late")]],
        "interrupt": [KeyboardInterrupt()],
    }
    kw: Dict[str, Any] = {"clock": _clock_jumps()} if case == "timeout" else {}
    probe = SpinnerProbe()
    code, log = _spin_chat(
        _config(env, extra=extra), [Q1], Factory(Scripted(steps[case])), probe, **kw
    )
    assert code == 0
    probe.assert_all_stopped()
    assert_screen_clean(log)
    errs = [text for kind, text in log if kind == "err"]
    if expected_err is not None:
        assert any(text.startswith(expected_err) for text in errs), errs
    # After the turn: the next read finds no spinner.
    assert log[-1] == ("read", False)


@pytest.mark.parametrize("error", [TypeError("x"), ValueError("y")])
def test_spinner_stopped_when_turn_not_started(env, monkeypatch, error):
    from tests.test_line_spinner import SpinnerProbe

    def turn(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(agent_app, "_turn", turn)
    probe = SpinnerProbe()
    code, log = _spin_chat(_config(env), [Q1], Factory(_answers("ok")), probe)
    assert code == 1
    probe.assert_all_stopped()
    assert_screen_clean(log)
    assert ("err", f"ostack-agent: cannot start the turn ({type(error).__name__})") in log


def test_spinner_stopped_on_output_failure(env):
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()

    def err(text: str) -> None:
        if text.startswith("> ostack"):
            raise BrokenPipeError()
        probe.err(text)

    code, log = _spin_chat(_config(env), [Q1, Q2], Factory(_tool_turns()), probe, err=err)
    assert code == 1
    probe.assert_all_stopped()
    assert len(probe.spinners) == 1
    assert ("read", False) == [item for item in log if item[0] == "read"][-1]


def test_spinner_write_failure_keeps_chat_running(env):
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()
    real = probe.__call__

    def factory() -> Any:
        spinner = real()

        def broken(text: str) -> None:
            raise OSError("eio")

        spinner._write = broken  # type: ignore[assignment]
        return spinner

    reader = Lines([Q1, Q2])
    out: List[str] = []
    errs: List[str] = []
    code = agent_app.run_chat(
        _config(env),
        read_line=reader,
        provider_factory=Factory(_tool_turns()),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        out=out.append,
        err=errs.append,
        columns=lambda: CHAT_COLUMNS,
        spinner_factory=factory,
    )
    assert code == 0
    assert out == ["all good", "computes fine"]
    assert not probe.active()


def test_ask_and_eval_never_make_a_spinner(env, monkeypatch, capsys):
    from tests.test_agent_eval_cli import EVAL_DIR, NAME
    from tests.test_agent_eval_cli import _provider as _eval_provider

    def never(*a: Any, **kw: Any) -> Any:
        raise AssertionError("no spinner outside the line-mode chat")

    from ostack_agent.tui import line_spinner

    for name in ("default_line_spinner", "turn_spinner"):
        monkeypatch.setattr(agent_app, name, never)
    monkeypatch.setattr(line_spinner, "make_line_spinner", never)
    monkeypatch.setattr(line_spinner.LineSpinner, "start", never)
    cfg = _config(env)
    code = agent_app.run_ask(
        cfg,
        Q1,
        provider_factory=Factory(_answers("ok")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 0
    code = agent_app.run_eval_command(
        [NAME],
        scenario_dir=str(EVAL_DIR),
        provider_factory=Factory(_eval_provider()),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 0
    captured = capsys.readouterr()
    assert "\r" not in captured.err


# --------------------------------------------------------------------------
# banner credential line (M5.5 R4-e5b)
# --------------------------------------------------------------------------


class RecordingProbe:
    """A fake credential probe: records each call, answers ``role`` (or raises it)."""

    def __init__(self, role: Any) -> None:
        self.role = role
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        if isinstance(self.role, BaseException):
            raise self.role
        return self.role


@pytest.mark.parametrize(
    "role, line",
    [
        ("admin", "credential: admin (read-only enforced by ostack-agent)"),
        ("reader", "credential: reader"),
        ("member", "credential: member"),
        ("unknown", "credential: unknown"),
        (None, "credential: unknown (run 'ostack-agent doctor')"),
        (RuntimeError("probe broke"), "credential: unknown (run 'ostack-agent doctor')"),
    ],
)
def test_chat_banner_has_the_credential_line(env, monkeypatch, role, line):
    probe = RecordingProbe(role)
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    out: List[str] = []
    code, _o, err, _r = _chat(
        _config(env), [Q1, Q2, "/exit"], Factory(_answers("a1", "a2")), columns=lambda: 120,
        out_list=out,
    )  # fmt: skip
    assert code == 0
    assert probe.calls == 1  # once per chat, not per turn
    banner = _banner(err)
    status = banner.index(next(b for b in banner if b.startswith("platform: ")))
    assert banner[status + 1] == line
    assert banner[status + 2] == agent_app.LINE_TIPS
    assert err.count(line) == 1
    assert out == ["a1", "a2"]  # nothing of the banner on stdout


def test_chat_probes_before_the_banner(env, monkeypatch):
    order: List[str] = []

    def probe() -> str:
        order.append("probe")
        return "reader"

    real = agent_app.chat_banner

    def banner(*a: Any, **kw: Any) -> None:
        order.append("banner")
        real(*a, **kw)

    monkeypatch.setattr(agent_app, "credential_probe", probe)
    monkeypatch.setattr(agent_app, "chat_banner", banner)
    _chat(_config(env), [], Factory(_answers()), columns=lambda: 120)
    assert order == ["probe", "banner"]


def test_chat_probe_interrupt_ends_the_chat(env, monkeypatch):
    monkeypatch.setattr(agent_app, "credential_probe", RecordingProbe(KeyboardInterrupt()))
    code, out, err, _r = _chat(_config(env), [Q1], Factory(_answers("a")), columns=lambda: 120)
    assert code == agent_app.INTERRUPTED_EXIT and out == []
    assert agent_app.LINE_TIPS not in err


def test_chat_not_started_does_not_probe(env, monkeypatch):
    probe = RecordingProbe("admin")
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    cfg = replace(_config(env), agent=None)
    code, _o, _e, _r = _chat(cfg, [], Factory(_answers()), columns=lambda: 120)
    assert code == 1 and probe.calls == 0


def test_ask_and_eval_do_not_probe(env, monkeypatch, tmp_path):
    probe = RecordingProbe("admin")
    monkeypatch.setattr(agent_app, "credential_probe", probe)
    out: List[str] = []
    err: List[str] = []
    code = agent_app.run_ask(
        _config(env), Q1, out=out.append, err=err.append,
        provider_factory=Factory(_answers("fine")), preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )  # fmt: skip
    assert code == 0
    assert not any(line.startswith("credential:") for line in out + err)
    agent_app.run_eval_command(
        [], scenario_dir=str(tmp_path / "no-scenarios"), out=out.append, err=err.append,
        provider_factory=Factory(_answers()), preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )  # fmt: skip
    assert probe.calls == 0
    assert not any(line.startswith("credential:") for line in out + err)


def test_default_credential_probe_is_the_doctor_probe(monkeypatch):
    from ostack_agent import doctor

    calls: List[Any] = []

    def fake() -> str:
        calls.append(())
        return "member"

    monkeypatch.setattr(doctor, "probe_credential_role", fake)
    assert agent_app.default_credential_probe() == "member"
    assert calls == [()]
    # The chat uses the default when nothing replaced it.
    monkeypatch.setattr(agent_app, "credential_probe", agent_app.default_credential_probe)
    assert agent_app.chat_credential_role() == "member"
    assert len(calls) == 2


@pytest.mark.parametrize("role", ["Admin", "", "reader ", 1, b"admin", ["admin"], object()])
def test_credential_line_of_anything_else_is_unreadable(role):
    assert agent_app.credential_line(role) == agent_app.CREDENTIAL_UNREADABLE


def _code_uses(tree: ast.AST, names: Sequence[str]) -> Dict[str, List[str]]:
    """Functions of ``tree`` naming each of ``names`` (as a name or an attribute)."""
    users: Dict[str, List[str]] = {name: [] for name in names}
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef):
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Name) and node.id in users:
                users[node.id].append(func.name)
            elif isinstance(node, ast.Attribute) and node.attr in users:
                users[node.attr].append(func.name)
    return users


def test_credential_line_only_from_chat_functions():
    """Only the four chats probe the credential; only chat_credential_role calls the probe."""
    tree = ast.parse((Path(agent_app.__file__)).read_text(encoding="utf-8"))
    users: Dict[str, List[str]] = {"chat_credential_role": [], "credential_probe": []}
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef):
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Name) and node.id in users:
                users[node.id].append(func.name)
    assert sorted(users["chat_credential_role"]) == ["run_chat", "run_chat_claude_code"]
    assert users["credential_probe"] == ["chat_credential_role"]
    assert not hasattr(agent_app, "chat_credential_line")  # one probe entry point only
    pkg = Path(agent_app.__file__).parent
    run_py = pkg / "tui" / "run.py"
    for path in pkg.rglob("*.py"):
        if path.name == "agent_app.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        uses = _code_uses(tree, ["credential_probe", "chat_credential_role"])
        assert uses["credential_probe"] == [], path
        if path == run_py:
            # The full-screen chats (M5.5 R4-e5c): once each.
            assert sorted(uses["chat_credential_role"]) == ["run_tui", "run_tui_claude_code"]
        else:
            assert uses["chat_credential_role"] == [], path


# --------------------------------------------------------------------------
# M5.5 R4-d: tips once, spinner end-to-end
# --------------------------------------------------------------------------


def _tips_count(err: Sequence[str]) -> int:
    return sum("/help" in line and "/exit" in line for line in err)


def test_chat_tips_once_and_stdout_empty_before_first_answer(env):
    events: List[Tuple[str, str]] = []

    def read_line(prompt: str) -> str:
        events.append(("read", prompt))
        return reader(prompt)

    reader = Lines([Q1])
    code = agent_app.run_chat(
        _config(env),
        read_line=read_line,
        provider_factory=Factory(_answers("a1")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        out=lambda text: events.append(("out", text)),
        err=lambda text: events.append(("err", text)),
        columns=lambda: 120,
    )
    assert code == 0
    first_read = events.index(("read", "> "))
    before = events[:first_read]
    # The tips text once on stderr, before the first prompt; nothing on stdout.
    assert _tips_count([text for kind, text in events if kind == "err"]) == 1
    assert _tips_count([text for kind, text in before if kind == "err"]) == 1
    assert ("err", agent_app.LINE_TIPS) in before
    assert not any(kind == "out" for kind, _ in before)
    assert [text for kind, text in events if kind == "out"] == ["a1"]


def test_chat_banner_shows_the_configured_model(env):
    _c, _o, err, _r = _chat(_config(env), [], Factory(_answers()), columns=lambda: 120)
    status = [line for line in err if line.startswith("platform: ")]
    assert status == ["platform: rhosp | cloud: - | provider: openai-compat | model: example-model"]


def test_spinner_stops_before_the_answer_is_written(env):
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()
    states: List[Tuple[str, bool]] = []

    def out(text: str) -> None:
        states.append((text, probe.active()))
        probe.out(text)

    def err(text: str) -> None:
        if text.startswith("> ostack"):
            states.append((text, probe.active()))
        probe.err(text)

    reader = Lines([Q1, Q2])
    code = agent_app.run_chat(
        _config(env),
        read_line=reader,
        provider_factory=Factory(_tool_turns()),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        out=out,
        err=err,
        columns=lambda: CHAT_COLUMNS,
        spinner_factory=probe,
    )
    assert code == 0
    probe.assert_all_stopped()
    # Active while the turn waits (tool line), stopped before each answer.
    assert states == [
        ("> ostack detect", True),
        ("all good", False),
        ("computes fine", False),
    ]
    assert_screen_clean(probe.log)


@pytest.mark.parametrize("tty", [True, False])
def test_default_spinner_bytes_only_on_stderr(env, monkeypatch, capsys, tty):
    monkeypatch.setattr(agent_app, "_stderr_isatty", lambda: tty)
    monkeypatch.setenv("TERM", "xterm")
    code = agent_app.run_chat(
        _config(env),
        read_line=Lines([Q1]),
        provider_factory=Factory(_answers("ok")),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
        columns=lambda: CHAT_COLUMNS,
    )
    assert code == 0
    captured = capsys.readouterr()
    assert captured.out == "ok\n"
    assert "\r" not in captured.out and "working" not in captured.out
    if tty:
        assert "\r" in captured.err and "working" in captured.err
    else:
        assert "\r" not in captured.err and "working" not in captured.err
