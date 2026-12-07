"""Tests for ``ostack-agent ask`` through the ``claude-code`` session (wiring part 3a).

No real ``claude`` and no network: the full launcher preflight runs on a
deploy root with the shipped profile, ``which`` resolves to a fake ``claude``
script in ``tmp_path`` (``FAKE_CLAUDE`` of ``tests/test_claude_runner.py``)
that replays ``tests/fixtures/claude_code/*.jsonl``, and ``popen`` is a
recorder that starts only that script. All secrets below are fake values.
"""

import functools
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, launcher
from ostack_agent.config import load_config
from ostack_agent.launcher import PROFILE_REL, SECRET_ENV_VARS
from ostack_agent.providers.claude_code import ToolResultView, ToolUseView
from tests.test_claude_runner import FAKE_CLAUDE
from tests.test_cli_launcher import REPO_PROFILE

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "claude_code"
QUESTION = "why is server 11111111-2222-4333-8444-555555555555 in ERROR?"
FAKE_SECRET = "hunter2"  # noqa: S105 - fictional test value
FAKE_OS_PASSWORD = "fake-os-password-value"  # noqa: S105 - fictional test value
SID_BASIC = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"

runner = CliRunner()


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


class PopenRecorder:
    """popen keeping every (fake ``claude``) process it starts."""

    def __init__(self) -> None:
        self.procs: List[subprocess.Popen] = []
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, argv: List[str], **kwargs: Any) -> subprocess.Popen:
        self.calls.append({"argv": list(argv), **kwargs})
        proc = subprocess.Popen(argv, **kwargs)  # noqa: S603  # nosec B603 - fake binary
        self.procs.append(proc)
        return proc

    def assert_reaped(self) -> None:
        assert self.procs, "no process was started"
        for proc in self.procs:
            assert proc.poll() is not None
            assert proc.stdout is None or proc.stdout.closed


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    root = tmp_path / "deploy"
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / PROFILE_REL)
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_text(f"#!{sys.executable} -I\n" + FAKE_CLAUDE, encoding="utf-8")
    binary.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FAKE_MODE", "replay")
    monkeypatch.setenv("FAKE_FIXTURE", str(FIXTURES / "session_basic.jsonl"))
    monkeypatch.chdir(tmp_path)
    data = {"root": root, "tmp": tmp_path, "binary": binary, "monkeypatch": monkeypatch}
    _write_config(data, "agent:\n  provider: claude-code\n  model: m\n")
    return data


def _write_config(env: Dict[str, Any], agent: Optional[str]) -> None:
    text = f"platform: rhosp\ndeploy_root: {env['root']}\n" + (agent or "")
    path = env["tmp"] / "config.yaml"
    path.write_text(text, encoding="utf-8")
    env["monkeypatch"].setenv("OSTACK_CONFIG", str(path))


def _preflight(
    env: Dict[str, Any], euid: int = 1001, name: str = "ostack-agent", which: Any = None
) -> Any:
    """The real launcher.preflight with injected user and ``which``."""
    if which is None:
        binary = str(env["binary"])

        def which(cmd: str, path: Optional[str] = None) -> Optional[str]:  # type: ignore[misc]
            return binary

    return functools.partial(
        launcher.preflight, geteuid=lambda: euid, username=lambda uid: name, which=which
    )


def _run(
    env: Dict[str, Any],
    question: str = QUESTION,
    *,
    json_out: bool = False,
    preflight: Any = None,
    popen: Any = None,
    out: Any = None,
    err: Any = None,
) -> Tuple[int, List[str], List[str]]:
    stdout: List[str] = []
    stderr: List[str] = []
    code = agent_app.run_ask_claude_code(
        load_config(),
        question,
        json_out=json_out,
        out=out if out is not None else stdout.append,
        err=err if err is not None else stderr.append,
        preflight=preflight if preflight is not None else _preflight(env),
        popen=popen if popen is not None else PopenRecorder(),
    )
    return code, stdout, stderr


def _never(*args: Any, **kwargs: Any) -> Any:
    pytest.fail("claude must not be started", pytrace=False)


# --------------------------------------------------------------------------
# 1. routing
# --------------------------------------------------------------------------


def test_cli_routes_claude_code_ask_to_new_path(env, monkeypatch):
    calls: List[Dict[str, Any]] = []

    def fake(cfg, question, **kw):
        calls.append({"provider": cfg.agent.provider, "question": question, **kw})
        return 0

    monkeypatch.setattr(agent_app, "run_ask_claude_code", fake)
    monkeypatch.setattr(agent_app, "run_ask", lambda *a, **kw: pytest.fail("no agent loop"))
    monkeypatch.setattr(cli, "run_ask", lambda **kw: pytest.fail("no ostack ask"))
    result = runner.invoke(agent_cli.app, ["ask", "--json", "--allow-user", "stack", QUESTION])
    assert result.exit_code == 0, result.output
    assert calls == [
        {"provider": "claude-code", "question": QUESTION, "json_out": True, "allow_user": "stack"}
    ]


def test_cli_end_to_end_with_fake_claude(env, monkeypatch):
    rec = PopenRecorder()
    monkeypatch.setattr(agent_app, "claude_preflight", _preflight(env))
    monkeypatch.setattr(agent_app, "claude_popen", rec)
    result = runner.invoke(agent_cli.app, ["ask", QUESTION])
    assert result.exit_code == 0, result.output
    assert result.stdout.endswith("The server is in ERROR after a failed connection.\n")
    assert "provider: claude-code, model: claude-model-fixture" in result.stderr
    rec.assert_reaped()


@pytest.mark.parametrize("agent", [None, "agent:\n  provider: nope\n"])
def test_no_agent_or_invalid_config_uses_ostack_ask(env, monkeypatch, agent):
    _write_config(env, agent)
    calls: List[Dict[str, Any]] = []
    monkeypatch.setattr(agent_app, "run_ask_claude_code", lambda *a, **kw: pytest.fail("no"))
    monkeypatch.setattr(cli, "run_ask", lambda **kw: calls.append(kw))
    result = runner.invoke(agent_cli.app, ["ask", QUESTION])
    assert result.exit_code == 0
    assert calls == [{"question": QUESTION, "json_out": False, "allow_user": None}]


def test_chat_with_claude_code_is_the_claude_code_chat(env, monkeypatch):
    # Since wiring part 3b (tests/test_agent_app_claude_chat.py).
    calls: List[Dict[str, Any]] = []
    monkeypatch.setattr(agent_app, "run_ask_claude_code", lambda *a, **kw: pytest.fail("no"))
    monkeypatch.setattr(agent_app, "run_chat", lambda *a, **kw: pytest.fail("no agent chat"))
    monkeypatch.setattr(cli, "run_chat", lambda **kw: pytest.fail("no ostack chat"))
    monkeypatch.setattr(agent_app, "run_chat_claude_code", lambda cfg, **kw: calls.append(kw) or 0)
    assert runner.invoke(agent_cli.app, ["chat"]).exit_code == 0
    assert runner.invoke(agent_cli.app, []).exit_code == 0
    assert calls == [{"allow_user": None}, {"allow_user": None}]


def test_claude_code_config_selection(env):
    assert agent_app.claude_code_config() is not None
    _write_config(env, None)
    assert agent_app.claude_code_config() is None
    _write_config(env, "agent: [1]\n")
    assert agent_app.claude_code_config() is None
    _write_config(
        env,
        "agent:\n  provider: openai-compat\n  base_url: http://127.0.0.1:9/v1\n  model: m\n",
    )
    assert agent_app.claude_code_config() is None


def test_run_ask_claude_code_refuses_other_provider(env):
    _write_config(env, None)
    code, out, err = _run(env, popen=_never, preflight=_never)
    assert code == 1 and out == [] and err == ["ostack-agent: agent.provider is not claude-code"]


# --------------------------------------------------------------------------
# 2. preflight and environment
# --------------------------------------------------------------------------


def test_preflight_binary_missing(env):
    code, out, err = _run(env, preflight=_preflight(env, which=lambda cmd, path=None: None))
    assert code == 1 and out == []
    assert err == ["ostack-agent: claude CLI not found on PATH; install Claude Code for this user"]


def test_preflight_profile_hash_mismatch(env):
    (env["root"] / PROFILE_REL).write_text("{}\n", encoding="utf-8")
    code, out, err = _run(env, popen=_never)
    assert code == 1 and out == [] and len(err) == 1
    assert "sha256 mismatch" in err[0]


def test_preflight_settings_local_refused(env):
    (env["root"] / ".claude" / "settings.local.json").write_text("{}", encoding="utf-8")
    code, out, err = _run(env, popen=_never)
    assert code == 1 and out == [] and len(err) == 1
    assert "settings.local.json exists" in err[0]


@pytest.mark.parametrize("euid, name", [(0, "root"), (1001, "stack")])
def test_preflight_refused_user(env, euid, name):
    code, out, err = _run(env, preflight=_preflight(env, euid=euid, name=name), popen=_never)
    assert code == 1 and out == [] and len(err) == 1
    assert err[0].startswith("ostack-agent: refusing to run as ")


def test_os_password_not_passed_to_claude(env, monkeypatch, tmp_path):
    record = tmp_path / "record.json"
    monkeypatch.setenv("OS_PASSWORD", FAKE_OS_PASSWORD)
    monkeypatch.setenv("FAKE_RECORD", str(record))
    rec = PopenRecorder()
    code, out, err = _run(env, popen=rec)
    assert code == 0
    data = json.loads(record.read_text(encoding="utf-8"))
    assert "OS_PASSWORD" not in data["env"]
    assert "OS_PASSWORD" not in rec.calls[0]["env"]
    assert rec.calls[0]["env"]["PATH"].split(":")[0] == launcher.default_venv_bin()
    # Nesting guard: every launched session carries the marker.
    assert rec.calls[0]["env"][launcher.SESSION_ENV_MARKER] == "1"
    assert launcher.SESSION_ENV_MARKER in data["env"]
    assert err[0].startswith("WARNING: not passing OS_PASSWORD to claude")
    assert all(FAKE_OS_PASSWORD not in line for line in out + err)


# --------------------------------------------------------------------------
# 3. argv, stdin, question validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [QUESTION, "-p is a flag?", "--dangerously-skip-permissions", "explain --resume x please"],
)
def test_argv_is_stream_argv_and_question_only_on_stdin(env, monkeypatch, tmp_path, question):
    record = tmp_path / "record.json"
    monkeypatch.setenv("FAKE_RECORD", str(record))
    rec = PopenRecorder()
    code, _out, _err = _run(env, question, popen=rec)
    assert code == 0
    profile = str(env["root"] / PROFILE_REL)
    expected = [
        str(env["binary"]),
        "-p",
        "--settings",
        profile,
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    assert rec.calls[0]["argv"] == expected
    assert rec.calls[0]["cwd"] == str(env["root"])
    data = json.loads(record.read_text(encoding="utf-8"))
    assert data["argv"][1:] == expected[1:]
    assert data["stdin"] == question
    assert question not in data["argv"]
    assert "--dangerously-skip-permissions" not in data["argv"]
    rec.assert_reaped()


@pytest.mark.parametrize("question", ["", "   ", "x" * (cli.MAX_QUESTION_LEN + 1), "a\udcff"])
def test_invalid_question_exit_2_without_echo(env, question):
    code, out, err = _run(env, question, preflight=_never, popen=_never)
    assert code == 2 and out == [] and len(err) == 1
    assert err[0].startswith("ostack-agent ask: question is")
    if question.strip():
        assert question not in err[0]


def test_timeout_is_agent_timeout(env, monkeypatch):
    _write_config(env, "agent:\n  provider: claude-code\n  timeout_s: 0.5\n")
    monkeypatch.setenv("FAKE_MODE", "hang")
    rec = PopenRecorder()
    code, out, err = _run(env, popen=rec)
    assert code == 1 and out == []
    assert err[-1] == "ostack-agent: turn stopped (timeout): claude-code: timed out"
    rec.assert_reaped()


# --------------------------------------------------------------------------
# 4. rendering
# --------------------------------------------------------------------------


def test_render_basic_session(env):
    rec = PopenRecorder()
    code, out, err = _run(env, popen=rec)
    assert code == 0
    assert err == [
        "provider: claude-code, model: claude-model-fixture",
        "> ostack info server 11111111-2222-4333-8444-555555555555",
        "  exit ok, 3 lines",
    ]
    assert out == [
        "Checking the server status.\n\nThe server is in ERROR after a failed connection."
    ]
    joined = "\n".join(out + err)
    assert SID_BASIC not in joined
    assert "/home/agent" not in joined
    rec.assert_reaped()


def test_render_escapes_and_secrets(env, monkeypatch):
    monkeypatch.setenv("FAKE_FIXTURE", str(FIXTURES / "session_escape.jsonl"))
    code, out, err = _run(env)
    assert code == 0
    joined = "\n".join(out + err)
    assert FAKE_SECRET not in joined
    assert "\x1b" not in joined and "\x07" not in joined
    assert "evil-title" not in joined
    assert "example.invalid" not in joined
    assert "skill" not in "\n".join(out)  # tool output is never printed
    assert len(out) == 1
    assert out[0].startswith("Checking the logs.\n\nThe link shows password=")
    assert out[0].endswith("in the log.Done")
    assert err[0] == "provider: claude-code, model: claude-model-fixture"
    assert err[1].startswith("> ostack logs nova-api --since 1h")
    assert "password=" in err[1]
    assert err[2].startswith("> Read {")
    assert err[3:] == ["  exit ok, 3 lines", "  exit ok, 1 lines"]
    assert all(len(line) <= agent_app.MAX_LINE_CHARS for line in err)


def test_tool_lines_are_capped_and_one_line():
    view = ToolUseView(id="t", name="Bash", summary="ostack logs\nnova " + "a" * 500)
    line = agent_app.tool_use_line(view)
    assert "\n" not in line and len(line) == agent_app.MAX_LINE_CHARS
    assert line.startswith("> ostack logs nova ")
    assert agent_app.tool_result_line(ToolResultView("t", True, "a\nb")) == "  exit error, 2 lines"
    assert agent_app.tool_result_line(ToolResultView("t", False, "")) == "  exit ok, 0 lines"


# --------------------------------------------------------------------------
# 5. exit codes and errors
# --------------------------------------------------------------------------


def test_nonzero_exit_prints_partial_text_then_error(env, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "exit")
    monkeypatch.setenv("FAKE_STATUS", "4")
    rec = PopenRecorder()
    code, out, err = _run(env, popen=rec)
    assert code == 1
    assert out == [
        "Checking the server status.\n\nThe server is in ERROR after a failed connection."
    ]
    assert err[-1] == "ostack-agent: turn stopped (error): claude-code: exited with status 4"
    rec.assert_reaped()


def test_stream_ended_early(env, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "no-result")
    code, out, err = _run(env)
    assert code == 1
    assert out == ["partial answer"]
    assert err[-1] == "ostack-agent: turn stopped (error): claude-code: stream ended early"


def test_invalid_output(env, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "invalid")
    rec = PopenRecorder()
    code, out, err = _run(env, popen=rec)
    assert code == 1 and out == []
    assert err[-1] == "ostack-agent: turn stopped (error): claude-code: invalid output"
    assert all(FAKE_SECRET not in line for line in err)
    rec.assert_reaped()


def test_leak_mode_stderr_discarded(env, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "leak")
    code, out, err = _run(env)
    assert code == 1
    assert out == ["password=***"]
    assert err[-1] == "ostack-agent: turn stopped (error): claude-code: exited with status 7"
    assert all(FAKE_SECRET not in line and "stderr" not in line for line in out + err)


def test_result_is_error(env, monkeypatch):
    monkeypatch.setenv("FAKE_FIXTURE", str(FIXTURES / "session_error.jsonl"))
    code, out, err = _run(env)
    assert code == 1 and out == []
    assert err == [
        "provider: claude-code, model: claude-model-fixture",
        "> ostack logs nova-compute --since 1h",
        "  exit error, 1 lines",
        "ostack-agent: turn stopped (error): claude-code: the run ended with an error "
        "(error_max_turns)",
    ]


def test_ctrl_c_reaps_claude(env, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_MODE", "wait-signal")
    monkeypatch.setenv("FAKE_SIGNAL", str(tmp_path / "never"))
    rec = PopenRecorder()
    lines: List[str] = []

    def err(text: str) -> None:
        lines.append(text)
        if text.startswith("provider: "):
            raise KeyboardInterrupt

    code, out, _ = _run(env, popen=rec, err=err)
    assert code == 130 and out == []
    assert lines[-1] == "ostack-agent: interrupted"
    rec.assert_reaped()


def test_stdout_write_error_exit_1(env):
    def broken(text: str) -> None:
        raise BrokenPipeError()

    rec = PopenRecorder()
    code, _out, err = _run(env, popen=rec, out=broken)
    assert code == 1
    assert not any("Traceback" in line for line in err)
    rec.assert_reaped()


def test_stderr_write_error_mid_stream_reaps(env, monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_MODE", "wait-signal")
    monkeypatch.setenv("FAKE_SIGNAL", str(tmp_path / "never"))

    def broken(text: str) -> None:
        raise OSError("disk full")

    rec = PopenRecorder()
    code, out, _err = _run(env, popen=rec, err=broken)
    assert code == 1 and out == []
    rec.assert_reaped()


# --------------------------------------------------------------------------
# 6. --json
# --------------------------------------------------------------------------


def test_json_output_keys(env):
    code, out, err = _run(env, json_out=True)
    assert code == 0 and len(out) == 1
    data = json.loads(out[0])
    assert data == {
        "text": "Checking the server status.\n\nThe server is in ERROR after a failed connection.",
        "stop_reason": "done",
        "steps": 3,
        "usage": {"input_tokens": 2100, "output_tokens": 65},
    }
    assert SID_BASIC not in out[0] and "cwd" not in out[0] and "model" not in out[0]


def test_json_output_on_error_and_timeout(env, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "no-result")
    code, out, _err = _run(env, json_out=True)
    assert code == 1
    assert json.loads(out[0]) == {
        "text": "partial answer",
        "stop_reason": "error",
        "steps": 0,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    _write_config(env, "agent:\n  provider: claude-code\n  timeout_s: 0.5\n")
    monkeypatch.setenv("FAKE_MODE", "hang")
    code, out, _err = _run(env, json_out=True)
    assert code == 1
    assert json.loads(out[0])["stop_reason"] == "timeout"
