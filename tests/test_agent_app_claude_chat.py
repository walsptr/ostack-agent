"""Tests for ``ostack-agent chat`` through the ``claude-code`` session (wiring part 3b).

No real ``claude`` and no network: the full launcher preflight runs on a
deploy root with the shipped profile, ``which`` resolves to a fake
``claude`` script in ``tmp_path`` (``FAKE_CLAUDE`` of
``tests/test_claude_runner.py`` plus a ``replay-hang`` mode) that replays
``tests/fixtures/claude_code/*.jsonl``. ``popen`` starts only that script;
the environment of each process can be changed per call (the session copies
its environment once). All secrets below are fake values.
"""

import functools
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, claude_runner, cli, launcher
from ostack_agent.config import load_config
from ostack_agent.launcher import PROFILE_REL, SECRET_ENV_VARS
from ostack_agent.providers.claude_code import ToolUseView, stream_argv
from tests.test_claude_runner import FAKE_CLAUDE
from tests.test_cli_launcher import REPO_PROFILE

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "claude_code"
QUESTION = "why is server 11111111-2222-4333-8444-555555555555 in ERROR?"
FAKE_SECRET = "hunter2"  # noqa: S105 - fictional test value
FAKE_OS_PASSWORD = "fake-os-password-value"  # noqa: S105 - fictional test value
SID_BASIC = "0b1c2d3e-4f50-4617-8899-aabbccddeeff"
SID_PATHS = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"
SID_ERROR = "9f8e7d6c-5b4a-4392-8170-fedcba987654"
HEADER = "provider: claude-code, model: claude-model-fixture"
BASIC_ANSWER = "Checking the server status.\n\nThe server is in ERROR after a failed connection."
READY = "ostack-agent: type /help for commands, /exit to leave"

FAKE = FAKE_CLAUDE + 'elif mode == "replay-hang":\n    replay()\n    time.sleep(60)\n'

runner = CliRunner()


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


class RecordingProc:
    """A real ``Popen`` that records the lifecycle calls of the runner."""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.methods: List[str] = []

    def __getattr__(self, name: str) -> Any:
        value = getattr(self.proc, name)
        if name in ("poll", "wait", "terminate", "kill"):

            def call(*args: Any, **kwargs: Any) -> Any:
                self.methods.append(name)
                return value(*args, **kwargs)

            return call
        return value


class PlanPopen:
    """popen of the fake ``claude``; ``plan[i]`` updates the env of process ``i``."""

    def __init__(self, plan: Sequence[Dict[str, str]] = ()) -> None:
        self.plan = list(plan)
        self.procs: List[RecordingProc] = []
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, argv: List[str], **kwargs: Any) -> RecordingProc:
        index = len(self.calls)
        self.calls.append({"argv": list(argv), **kwargs})
        env = dict(kwargs["env"])
        if index < len(self.plan):
            env.update(self.plan[index])
        kwargs["env"] = env
        proc = RecordingProc(subprocess.Popen(argv, **kwargs))  # noqa: S603  # nosec B603
        self.procs.append(proc)
        return proc

    def argv(self, index: int) -> List[str]:
        return self.calls[index]["argv"]

    def assert_reaped(self) -> None:
        assert self.procs, "no process was started"
        for proc in self.procs:
            assert proc.proc.poll() is not None
            assert proc.proc.stdout is None or proc.proc.stdout.closed


class Script:
    """read_line: returns ``lines`` in order (an exception instance is raised), then EOF."""

    def __init__(self, lines: Sequence[Any]) -> None:
        self.lines = list(lines)
        self.prompts: List[str] = []

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self.lines:
            raise EOFError
        item = self.lines.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    root = tmp_path / "deploy"
    (root / ".claude" / "skills").mkdir(parents=True)
    (root / "runtime").mkdir()
    shutil.copyfile(REPO_PROFILE, root / PROFILE_REL)
    binary = tmp_path / "bin" / "claude"
    binary.parent.mkdir()
    binary.write_text(f"#!{sys.executable} -I\n" + FAKE, encoding="utf-8")
    binary.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in SECRET_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FAKE_MODE", "replay")
    monkeypatch.setenv("FAKE_FIXTURE", str(FIXTURES / "session_basic.jsonl"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    data = {
        "root": root,
        "home": home,
        "tmp": tmp_path,
        "work": work,
        "binary": binary,
        "monkeypatch": monkeypatch,
    }
    _write_config(data, "agent:\n  provider: claude-code\n  model: m\n")
    paths = tmp_path / "session_paths.jsonl"
    text = (FIXTURES / "session_paths.jsonl").read_text(encoding="utf-8")
    text = text.replace("@DEPLOY_ROOT@", str(root)).replace("@HOME@", str(home))
    paths.write_text(text, encoding="utf-8")
    data["paths"] = str(paths)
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


def _chat(
    env: Dict[str, Any],
    lines: Sequence[Any],
    *,
    popen: Any = None,
    preflight: Any = None,
    read_line: Any = None,
    out: Any = None,
    err: Any = None,
    allow_user: Optional[str] = None,
) -> Tuple[int, List[str], List[str]]:
    stdout: List[str] = []
    stderr: List[str] = []
    code = agent_app.run_chat_claude_code(
        load_config(),
        allow_user=allow_user,
        read_line=read_line if read_line is not None else Script(lines),
        out=out if out is not None else stdout.append,
        err=err if err is not None else stderr.append,
        preflight=preflight if preflight is not None else _preflight(env),
        popen=popen if popen is not None else PlanPopen(),
    )
    return code, stdout, stderr


def _never(*args: Any, **kwargs: Any) -> Any:
    pytest.fail("claude must not be started", pytrace=False)


def _no_read(prompt: str) -> str:
    pytest.fail("no line may be read", pytrace=False)


def _base_argv(env: Dict[str, Any]) -> List[str]:
    return stream_argv(_preflight(env)(str(env["root"]), None))


def _paths_plan(env: Dict[str, Any]) -> Dict[str, str]:
    return {"FAKE_MODE": "replay", "FAKE_FIXTURE": env["paths"]}


# --------------------------------------------------------------------------
# 1. routing
# --------------------------------------------------------------------------


def test_cli_end_to_end_with_fake_claude(env, monkeypatch):
    rec = PlanPopen()
    monkeypatch.setattr(agent_app, "claude_preflight", _preflight(env))
    monkeypatch.setattr(agent_app, "claude_popen", rec)
    result = runner.invoke(agent_cli.app, ["chat"], input=QUESTION + "\n/exit\n")
    assert result.exit_code == 0, result.output
    assert result.stdout == BASIC_ANSWER + "\n"
    assert HEADER in result.stderr and READY in result.stderr
    assert len(rec.calls) == 1
    rec.assert_reaped()


def test_run_chat_claude_code_refuses_other_provider(env):
    _write_config(env, None)
    code, out, err = _chat(env, [], popen=_never, preflight=_never, read_line=_no_read)
    assert code == 1 and out == [] and err == ["ostack-agent: agent.provider is not claude-code"]


# --------------------------------------------------------------------------
# 2. preflight once, environment, one session
# --------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["binary", "hash", "local", "root", "stack"])
def test_preflight_failure_no_process_no_read(env, case):
    preflight = _preflight(env)
    if case == "binary":
        preflight = _preflight(env, which=lambda cmd, path=None: None)
    elif case == "hash":
        (env["root"] / PROFILE_REL).write_text("{}\n", encoding="utf-8")
    elif case == "local":
        (env["root"] / ".claude" / "settings.local.json").write_text("{}", encoding="utf-8")
    elif case == "root":
        preflight = _preflight(env, euid=0, name="root")
    else:
        preflight = _preflight(env, name="stack")
    code, out, err = _chat(env, [], popen=_never, preflight=preflight, read_line=_no_read)
    assert code == 1 and out == [] and len(err) == 1
    assert err[0].startswith("ostack-agent: ")
    assert READY not in err


def test_preflight_env_and_session_made_once(env, monkeypatch, tmp_path):
    monkeypatch.setenv("OS_PASSWORD", FAKE_OS_PASSWORD)
    seen: List[Tuple[Any, Any]] = []
    real = _preflight(env)

    def preflight(root: Any, allow_user: Any) -> Any:
        seen.append((root, allow_user))
        return real(root, allow_user)

    sessions: List[Any] = []
    real_session = claude_runner.ClaudeCodeSession

    def make_session(*args: Any, **kwargs: Any) -> Any:
        session = real_session(*args, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(claude_runner, "ClaudeCodeSession", make_session)
    records = [tmp_path / f"record{i}.json" for i in range(3)]
    rec = PlanPopen([{"FAKE_RECORD": str(path)} for path in records])
    code, out, err = _chat(
        env, [QUESTION, "second", "third"], popen=rec, preflight=preflight, allow_user="x"
    )
    assert code == 0
    assert seen == [(str(env["root"]), "x")]
    assert len(sessions) == 1 and len(rec.calls) == 3
    notices = [line for line in err if line.startswith("WARNING: not passing")]
    assert notices == [
        "WARNING: not passing OS_PASSWORD to claude; "
        "ostack reads the credential from clouds.yaml (OS_CLOUD)"
    ]
    for call, path in zip(rec.calls, records):
        assert "OS_PASSWORD" not in call["env"]
        assert "OS_PASSWORD" not in json.loads(path.read_text(encoding="utf-8"))["env"]
        assert call["env"]["PATH"].split(":")[0] == launcher.default_venv_bin()
    assert all(FAKE_OS_PASSWORD not in line for line in out + err)
    rec.assert_reaped()


# --------------------------------------------------------------------------
# 3. resume, question only on stdin
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "first, second",
    [
        (QUESTION, "and now?"),
        ("-p is a flag?", "--dangerously-skip-permissions"),
        ("explain --resume x please", "--settings /tmp/x"),
    ],
)
def test_second_turn_resumes_first_session(env, tmp_path, first, second):
    records = [tmp_path / "r0.json", tmp_path / "r1.json"]
    rec = PlanPopen([{"FAKE_RECORD": str(path)} for path in records])
    code, out, _err = _chat(env, [first, second], popen=rec)
    assert code == 0 and out == [BASIC_ANSWER, BASIC_ANSWER]
    base = _base_argv(env)
    assert rec.argv(0) == base
    assert rec.argv(1) == base + ["--resume", SID_BASIC]
    assert rec.argv(1) == stream_argv(_preflight(env)(str(env["root"]), None), SID_BASIC)
    for question, path in zip((first, second), records):
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["stdin"] == question
        assert question not in data["argv"]
        assert "--dangerously-skip-permissions" not in data["argv"]
    for call in rec.calls:
        assert call["cwd"] == str(env["root"])
        assert "--dangerously-skip-permissions" not in call["argv"]
    rec.assert_reaped()


def test_resumed_turn_reporting_new_id_is_used(env):
    rec = PlanPopen([{}, _paths_plan(env), {}])
    code, _out, _err = _chat(env, ["one", "two", "three"], popen=rec)
    assert code == 0
    base = _base_argv(env)
    assert rec.argv(1) == base + ["--resume", SID_BASIC]
    assert rec.argv(2) == base + ["--resume", SID_PATHS]


# --------------------------------------------------------------------------
# 4. /clear and failed turns
# --------------------------------------------------------------------------


def test_clear_resets_the_session(env):
    rec = PlanPopen()
    code, out, err = _chat(env, ["one", "/clear", "two", "three"], popen=rec)
    assert code == 0 and len(out) == 3
    assert "ostack-agent: conversation cleared" in err
    base = _base_argv(env)
    assert rec.argv(0) == base
    assert rec.argv(1) == base
    assert rec.argv(2) == base + ["--resume", SID_BASIC]


@pytest.mark.parametrize(
    "plan, timeout, stop",
    [
        (
            {"FAKE_MODE": "exit", "FAKE_STATUS": "4"},
            None,
            "ostack-agent: turn stopped (error): claude-code: exited with status 4",
        ),
        (
            {"FAKE_MODE": "no-result"},
            None,
            "ostack-agent: turn stopped (error): claude-code: stream ended early",
        ),
        (
            {"FAKE_FIXTURE": str(FIXTURES / "session_error.jsonl")},
            None,
            "ostack-agent: turn stopped (error): claude-code: the run ended with an error "
            "(error_max_turns)",
        ),
        (
            {"FAKE_MODE": "hang"},
            "2",
            "ostack-agent: turn stopped (timeout): claude-code: timed out",
        ),
    ],
)
def test_failed_turn_keeps_last_good_session(env, plan, timeout, stop):
    if timeout is not None:
        _write_config(env, f"agent:\n  provider: claude-code\n  timeout_s: {timeout}\n")
    rec = PlanPopen([_paths_plan(env), plan, _paths_plan(env)])
    code, out, err = _chat(env, ["one", "two", "three"], popen=rec)
    assert code == 0
    assert stop in err
    assert out[0] == "The skill was read." and out[-1] == "The skill was read."
    base = _base_argv(env)
    assert rec.argv(0) == base
    assert rec.argv(1) == base + ["--resume", SID_PATHS]
    assert rec.argv(2) == base + ["--resume", SID_PATHS]
    joined = "\n".join(out + err)
    assert SID_PATHS not in joined and SID_BASIC not in joined and SID_ERROR not in joined
    rec.assert_reaped()


# --------------------------------------------------------------------------
# 5. rendering
# --------------------------------------------------------------------------


def test_render_two_turns_header_once(env):
    rec = PlanPopen()
    code, out, err = _chat(env, [QUESTION, "again"], popen=rec)
    assert code == 0
    turn = [
        "> ostack info server 11111111-2222-4333-8444-555555555555",
        "  exit ok, 3 lines",
    ]
    assert err == [READY, HEADER] + turn + turn
    assert out == [BASIC_ANSWER, BASIC_ANSWER]
    joined = "\n".join(out + err)
    assert FAKE_SECRET not in joined
    assert SID_BASIC not in joined and "/home/agent" not in joined
    rec.assert_reaped()


def test_render_escapes_and_secrets(env):
    plan = {"FAKE_FIXTURE": str(FIXTURES / "session_escape.jsonl")}
    code, out, err = _chat(env, ["one", "two"], popen=PlanPopen([plan, plan]))
    assert code == 0 and len(out) == 2
    joined = "\n".join(out + err)
    assert FAKE_SECRET not in joined
    assert "\x1b" not in joined and "\x07" not in joined
    assert "evil-title" not in joined and "example.invalid" not in joined
    assert err.count(HEADER) == 1
    assert all(len(line) <= agent_app.MAX_LINE_CHARS for line in err)


# --------------------------------------------------------------------------
# 6. deploy root and $HOME in non-Bash tool lines
# --------------------------------------------------------------------------


EXPECTED_PATH_LINES = [
    '> Read {"file_path":"./.claude/skills/openstack-rca/SKILL.md"}',
    '> Glob {"path":"~/notes","pattern":"*.md"}',
    '> Grep {"path":".","pattern":"req-"}',
]


def _assert_paths_hidden(env: Dict[str, Any], err: List[str]) -> None:
    joined = "\n".join(err)
    assert str(env["root"]) not in joined
    assert str(env["home"]) not in joined
    assert str(env["tmp"]) not in joined


def test_chat_tool_lines_alias_paths(env):
    code, out, err = _chat(env, ["one"], popen=PlanPopen([_paths_plan(env)]))
    assert code == 0 and out == ["The skill was read."]
    tool_lines = [line for line in err if line.startswith("> ")]
    assert sorted(tool_lines) == sorted(EXPECTED_PATH_LINES)
    _assert_paths_hidden(env, err)


def test_ask_tool_lines_alias_paths(env, monkeypatch):
    monkeypatch.setenv("FAKE_FIXTURE", env["paths"])
    out: List[str] = []
    err: List[str] = []
    code = agent_app.run_ask_claude_code(
        load_config(), QUESTION, out=out.append, err=err.append,
        preflight=_preflight(env), popen=PlanPopen(),
    )  # fmt: skip
    assert code == 0 and out == ["The skill was read."]
    assert sorted(line for line in err if line.startswith("> ")) == sorted(EXPECTED_PATH_LINES)
    _assert_paths_hidden(env, err)


def test_path_aliases_rules():
    aliases = agent_app.path_aliases("/srv/deploy/", "/home/op")
    assert aliases == (("/srv/deploy", "."), ("/home/op", "~"))
    assert agent_app.path_aliases("/", "") == ()
    assert agent_app.path_aliases("relative", None) == ()
    assert agent_app.path_aliases("/home/op", "/home/op") == (("/home/op", "."),)

    def line(name: str, summary: str) -> str:
        return agent_app.tool_use_line(ToolUseView("t", name, summary), (), aliases)

    assert line("Read", '{"file_path":"/srv/deploy/a"}') == '> Read {"file_path":"./a"}'
    assert line("Read", '{"file_path":"/srv/deploy"}') == '> Read {"file_path":"."}'
    # Not a path component boundary: unchanged.
    assert line("Read", '{"file_path":"/srv/deploy2/a"}') == '> Read {"file_path":"/srv/deploy2/a"}'
    assert line("Glob", '{"path":"/home/op/x"}') == '> Glob {"path":"~/x"}'
    assert line("Glob", '{"path":"/home/opx"}') == '> Glob {"path":"/home/opx"}'
    assert line("Glob", '{"path":"/x/home/op/y"}') == '> Glob {"path":"/x/home/op/y"}'
    assert line("Grep", "/srv/deploy/a /home/op/b") == "> Grep ./a ~/b"
    # Bash shows its command as is.
    assert line("Bash", "ostack logs /srv/deploy/x") == "> ostack logs /srv/deploy/x"


# --------------------------------------------------------------------------
# 7. commands and invalid input
# --------------------------------------------------------------------------


def test_help_lists_claude_commands(env):
    code, out, err = _chat(env, ["/help"], popen=_never)
    assert code == 0 and out == []
    assert err[1:] == list(agent_app.CLAUDE_CHAT_HELP)
    assert not any("/export" in line for line in err)


@pytest.mark.parametrize("lines", [["/exit"], ["/quit"], [], ["  /exit  "]])
def test_exit_commands_and_eof(env, lines):
    script = Script(lines + ["never read"])
    if not lines:
        script = Script([])
    code, out, err = _chat(env, [], popen=_never, read_line=script)
    assert code == 0 and out == [] and err == [READY]
    assert script.prompts == ["> "]


def test_unknown_command_not_echoed(env):
    code, out, err = _chat(env, ["/secret password=hunter2", "/HELP"], popen=_never)
    assert code == 0 and out == []
    assert err == [READY, agent_app.UNKNOWN_COMMAND, agent_app.UNKNOWN_COMMAND]


@pytest.mark.parametrize("line", ["/export", "/export notes.md", "/export ~/x.md"])
def test_export_not_available(env, line):
    code, out, err = _chat(env, ["one", line], popen=PlanPopen())
    assert code == 0 and len(out) == 1
    assert err[-1] == "ostack-agent: export is not available with claude-code"
    assert list(env["work"].iterdir()) == []
    assert list(env["home"].iterdir()) == []


@pytest.mark.parametrize("question", ["x" * (cli.MAX_QUESTION_LEN + 1), "a\udcff"])
def test_invalid_question_not_echoed_no_process(env, question):
    code, out, err = _chat(env, [question, "/help"], popen=_never)
    assert code == 0 and out == []
    assert err[1].startswith("ostack-agent chat: question is")
    assert question not in err[1]
    assert err[2:] == list(agent_app.CLAUDE_CHAT_HELP)


def test_session_turn_value_error_is_static(env, monkeypatch):
    real_turn = claude_runner.ClaudeCodeSession.turn
    calls: List[str] = []

    def turn(self: Any, question: str, **kwargs: Any) -> Any:
        calls.append(question)
        if len(calls) == 1:
            raise ValueError(claude_runner.INVALID_QUESTION)
        return real_turn(self, question, **kwargs)

    monkeypatch.setattr(claude_runner.ClaudeCodeSession, "turn", turn)
    rec = PlanPopen()
    code, out, err = _chat(env, ["first password=hunter2", "second"], popen=rec)
    assert code == 0
    assert err[1] == "ostack-agent: cannot start the turn (ValueError)"
    assert len(rec.calls) == 1 and rec.argv(0) == _base_argv(env)
    assert out == [BASIC_ANSWER]
    assert all(FAKE_SECRET not in line for line in err)


# --------------------------------------------------------------------------
# 8. Ctrl-C and output errors
# --------------------------------------------------------------------------


def test_ctrl_c_during_turn_reaps_and_keeps_session(env, tmp_path):
    partial = tmp_path / "partial.jsonl"
    lines = (FIXTURES / "session_basic.jsonl").read_text(encoding="utf-8").splitlines(True)
    partial.write_text("".join(lines[:2]), encoding="utf-8")
    hang = {"FAKE_MODE": "replay-hang", "FAKE_FIXTURE": str(partial)}
    rec = PlanPopen([_paths_plan(env), hang, _paths_plan(env)])
    seen: List[str] = []

    def err(text: str) -> None:
        seen.append(text)
        if text.startswith("> ostack info server"):
            raise KeyboardInterrupt

    code, out, _ = _chat(env, ["one", "two", "three"], popen=rec, err=err)
    assert code == 0
    assert "ostack-agent: interrupted" in seen
    assert out == ["The skill was read.", "The skill was read."]
    base = _base_argv(env)
    assert rec.argv(1) == base + ["--resume", SID_PATHS]
    assert rec.argv(2) == base + ["--resume", SID_PATHS]
    interrupted = rec.procs[1]
    assert "wait" in interrupted.methods
    assert "terminate" in interrupted.methods or "kill" in interrupted.methods
    assert interrupted.proc.returncode is not None and interrupted.proc.returncode != 0
    rec.assert_reaped()


def test_ctrl_c_while_waiting_for_input_exits_130(env):
    code, out, err = _chat(env, [KeyboardInterrupt()], popen=_never)
    assert code == 130 and out == []
    assert err == [READY, "ostack-agent: interrupted"]


def test_stdout_write_error_exit_1(env):
    def broken(text: str) -> None:
        raise BrokenPipeError()

    rec = PlanPopen()
    script = Script(["one", "never"])
    code, _out, err = _chat(env, [], popen=rec, out=broken, read_line=script)
    assert code == 1
    assert script.lines == ["never"]
    assert not any("Traceback" in line for line in err)
    rec.assert_reaped()


def test_stderr_write_error_mid_stream_reaps(env, tmp_path):
    plan = {"FAKE_MODE": "wait-signal", "FAKE_SIGNAL": str(tmp_path / "never")}

    def err(text: str) -> None:
        if text.startswith("provider: "):
            raise OSError("disk full")

    rec = PlanPopen([plan])
    script = Script(["one", "never"])
    code, out, _ = _chat(env, [], popen=rec, err=err, read_line=script)
    assert code == 1 and out == []
    assert script.lines == ["never"]
    rec.assert_reaped()


def test_input_read_error_exit_1(env):
    code, out, err = _chat(env, [OSError("io")], popen=_never)
    assert code == 1 and out == []
    assert err == [READY, "ostack-agent: cannot read input"]
