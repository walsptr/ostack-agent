"""Tests for ``ostack-agent chat`` through the ``claude-code`` session (wiring part 3b).

No real ``claude`` and no network: the full launcher preflight runs on a
deploy root with the shipped profile, ``which`` resolves to a fake
``claude`` script in ``tmp_path`` (``FAKE_CLAUDE`` of
``tests/test_claude_runner.py`` plus a ``replay-hang`` mode) that replays
``tests/fixtures/claude_code/*.jsonl``. ``popen`` starts only that script;
the environment of each process can be changed per call (the session copies
its environment once). All secrets below are fake values.
"""

import dataclasses
import functools
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import __version__, agent_app, agent_cli, claude_runner, cli, export, launcher
from ostack_agent.config import load_config
from ostack_agent.exit_signals import SignalInterrupt
from ostack_agent.launcher import PROFILE_REL, SECRET_ENV_VARS
from ostack_agent.providers.claude_code import ToolUseView, stream_argv
from ostack_agent.tui.banner import ASCII_ART, banner_lines
from tests.test_banner import CHAT_COLUMNS, strip_banner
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
MODEL = "model: claude-model-fixture"

FAKE = (
    FAKE_CLAUDE
    + 'elif mode == "replay-hang":\n    replay()\n    time.sleep(60)\n'
    + 'elif mode == "replay-stderr":\n'
    + '    sys.stderr.write("STDERR-MARKER password=hunter2\\n")\n'
    + "    sys.stderr.flush()\n"
    + "    replay()\n"
)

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
    now: Any = None,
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
        now=now,
        columns=lambda: CHAT_COLUMNS,
    )
    if err is None:
        # The banner is checked and removed (tests below check it as written).
        stderr[:] = strip_banner(stderr, agent_app.LINE_TIPS)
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
    assert HEADER in result.stderr
    # The tips once (the banner line), never a second ready line (M5.5 R4-d).
    assert result.stderr.count(agent_app.LINE_TIPS) == 1
    assert "type /help" not in result.stderr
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
    assert agent_app.LINE_TIPS not in err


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
    # MODEL once, after the first turn: the same model again writes nothing.
    assert err == [HEADER] + turn + [MODEL] + turn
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


@pytest.mark.parametrize("char", ["|", "<", ">", "!", "&", "*", "@", "+", " ", "(", "="])
def test_path_alias_after_shell_and_punctuation(char):
    aliases = agent_app.path_aliases("/srv/deploy", "/home/op")
    text = f"x{char}/srv/deploy/a y{char}/home/op/b"
    assert agent_app.alias_paths(text, aliases) == f"x{char}./a y{char}~/b"


@pytest.mark.parametrize("before", ["a", "_", ".", "/", "-", "9"])
def test_path_alias_not_inside_a_word_or_path(before):
    aliases = agent_app.path_aliases("/srv/deploy", "/home/op")
    text = f"{before}/srv/deploy/a {before}/home/op/b"
    assert agent_app.alias_paths(text, aliases) == text


# --------------------------------------------------------------------------
# 7. commands and invalid input
# --------------------------------------------------------------------------


def test_help_lists_claude_commands(env):
    code, out, err = _chat(env, ["/help"], popen=_never)
    assert code == 0 and out == []
    assert err == list(agent_app.CLAUDE_CHAT_HELP)
    assert any(line.lstrip().startswith("/export [FILE.md]") for line in err)


@pytest.mark.parametrize("lines", [["/exit"], ["/quit"], [], ["  /exit  "]])
def test_exit_commands_and_eof(env, lines):
    script = Script(lines + ["never read"])
    if not lines:
        script = Script([])
    code, out, err = _chat(env, [], popen=_never, read_line=script)
    assert code == 0 and out == [] and err == []
    assert script.prompts == ["> "]


def test_unknown_command_not_echoed(env):
    code, out, err = _chat(env, ["/secret password=hunter2", "/HELP"], popen=_never)
    assert code == 0 and out == []
    assert err == [agent_app.UNKNOWN_COMMAND, agent_app.UNKNOWN_COMMAND]


@pytest.mark.parametrize("question", ["x" * (cli.MAX_QUESTION_LEN + 1), "a\udcff"])
def test_invalid_question_not_echoed_no_process(env, question):
    code, out, err = _chat(env, [question, "/help"], popen=_never)
    assert code == 0 and out == []
    assert err[0].startswith("ostack-agent chat: question is")
    assert question not in err[0]
    assert err[1:] == list(agent_app.CLAUDE_CHAT_HELP)


@pytest.mark.parametrize(
    "error", [ValueError(claude_runner.INVALID_QUESTION), RuntimeError(claude_runner.TURN_ACTIVE)]
)
def test_session_turn_not_started_is_static(env, monkeypatch, error):
    real_turn = claude_runner.ClaudeCodeSession.turn
    calls: List[str] = []

    def turn(self: Any, question: str, **kwargs: Any) -> Any:
        calls.append(question)
        if len(calls) == 1:
            raise error
        return real_turn(self, question, **kwargs)

    monkeypatch.setattr(claude_runner.ClaudeCodeSession, "turn", turn)
    rec = PlanPopen()
    code, out, err = _chat(env, ["first password=hunter2", "second"], popen=rec)
    assert code == 0
    name = type(error).__name__
    assert err[0] == f"ostack-agent: cannot start the turn ({name})"
    assert len(rec.calls) == 1 and rec.argv(0) == _base_argv(env)
    assert out == [BASIC_ANSWER]
    assert all(FAKE_SECRET not in line for line in err)


# --------------------------------------------------------------------------
# 8. Ctrl-C and output errors
# --------------------------------------------------------------------------


def test_ctrl_c_during_turn_reaps_and_keeps_session(env, tmp_path, monkeypatch):
    groups: List[Tuple[int, int]] = []

    def killpg(pgid: int, sig: int) -> None:
        groups.append((pgid, sig))
        os.killpg(pgid, sig)

    monkeypatch.setattr(claude_runner, "killpg", killpg)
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
    # claude leads its own process group: Ctrl-C ends the whole group.
    assert groups and {pgid for pgid, _ in groups} == {interrupted.proc.pid}
    assert interrupted.proc.returncode is not None and interrupted.proc.returncode != 0
    rec.assert_reaped()


def test_ctrl_c_while_waiting_for_input_exits_130(env):
    code, out, err = _chat(env, [KeyboardInterrupt()], popen=_never)
    assert code == 130 and out == []
    assert err == ["ostack-agent: interrupted"]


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
    assert err == ["ostack-agent: cannot read input"]


# --------------------------------------------------------------------------
# 9. /export (wiring part 3c)
# --------------------------------------------------------------------------


FIXED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
DEFAULT_NAME = "ostack-agent-20260102T030405Z.md"


def _export(env: Dict[str, Any], lines: Sequence[Any], plan: Sequence[Dict[str, str]] = (), **kw):
    rec = PlanPopen(plan)
    code, out, err = _chat(env, lines, popen=rec, now=lambda: FIXED, **kw)
    return code, out, err, rec


def _work_files(env: Dict[str, Any]) -> List[str]:
    return sorted(p.name for p in env["work"].iterdir())


def _read(env: Dict[str, Any], name: str = DEFAULT_NAME) -> str:
    return (env["work"] / name).read_text(encoding="utf-8")


def test_export_default_name_mode_and_content(env):
    old = os.umask(0)
    try:
        code, out, err, rec = _export(env, [QUESTION, "/export"])
    finally:
        os.umask(old)
    assert code == 0 and out == [BASIC_ANSWER]
    assert err[-1] == agent_app.EXPORTED.format(count=4)
    assert _work_files(env) == [DEFAULT_NAME]
    assert stat.S_IMODE((env["work"] / DEFAULT_NAME).stat().st_mode) == 0o600
    assert len(rec.calls) == 1  # /export starts no process
    text = _read(env)
    assert text.startswith("# OStack Agent transcript\n")
    assert "- platform: rhosp" in text
    assert "- provider: claude-code" in text
    assert "- model: claude-model-fixture" in text
    assert "- exported_at: 2026-01-02T03:04:05Z" in text
    order = [
        "### User",
        QUESTION,
        "### Tool call",
        "Bash\n"
        + json.dumps(
            {"input": "ostack info server 11111111-2222-4333-8444-555555555555"}, sort_keys=True
        ),
        "### Tool output",
        "status: ok\nid: 11111111-2222-4333-8444-555555555555",
        "### Assistant",
        BASIC_ANSWER,
    ]
    positions = [text.index(part) for part in order]
    assert positions == sorted(positions)
    # Never: the fake secret, the session id, the init cwd/tool list/apiKeySource.
    for absent in (FAKE_SECRET, SID_BASIC, "/home/agent", "apiKeySource", "mcp_servers"):
        assert absent not in text, absent
    assert '"Read"' not in text and "Glob" not in text


def test_export_explicit_and_home_paths_not_echoed(env):
    (env["work"] / "sub").mkdir()
    code, _out, err, _rec = _export(
        env, [QUESTION, "  /export   sub/my notes.md  ", "/export ~/x.md", "/export $HOME/y.md"]
    )
    assert code == 0
    assert (env["work"] / "sub" / "my notes.md").is_file()
    assert sorted(p.name for p in env["home"].iterdir()) == ["x.md"]
    assert err[-3:-1] == [agent_app.EXPORTED.format(count=4)] * 2
    assert err[-1] == "ostack-agent: " + export.ERR_DIRECTORY
    assert not any("my notes" in line or "x.md" in line for line in err)


@pytest.mark.parametrize("path", ["bad\x1bname.md", "a" * 4094 + ".md", "bad‮name.md"])
def test_export_bad_path_refused(env, path):
    code, _out, err, _rec = _export(env, [QUESTION, "/export " + path])
    assert code == 0 and err[-1] == agent_app.EXPORT_BAD_PATH
    assert _work_files(env) == []


def test_export_never_overwrites_and_chat_goes_on(env, tmp_path):
    (env["work"] / "t.md").write_bytes(b"old\n")
    victim = tmp_path / "victim.md"
    victim.write_bytes(b"keep\n")
    (env["work"] / "link.md").symlink_to(victim)
    code, out, err, rec = _export(env, [QUESTION, "/export t.md", "/export link.md", "again"])
    assert code == 0 and out == [BASIC_ANSWER, BASIC_ANSWER]
    assert err.count("ostack-agent: " + export.ERR_EXISTS) == 2
    assert (env["work"] / "t.md").read_bytes() == b"old\n"
    assert victim.read_bytes() == b"keep\n"
    assert len(rec.calls) == 2


@pytest.mark.parametrize("lines", [["/export"], [QUESTION, "/clear", "/export"]])
def test_export_nothing_to_export(env, lines):
    code, _out, err, _rec = _export(env, lines)
    assert code == 0 and err[-1] == agent_app.NOTHING_TO_EXPORT
    assert _work_files(env) == []


def test_export_after_clear_has_only_new_turns(env):
    code, _out, _err, _rec = _export(env, ["first one", "/clear", "second one", "/export"])
    assert code == 0
    text = _read(env)
    assert "second one" in text and "first one" not in text


def test_export_redacts_tool_output_and_answer(env):
    plan = {"FAKE_MODE": "replay-stderr", "FAKE_FIXTURE": str(FIXTURES / "session_escape.jsonl")}
    code, _out, err, _rec = _export(env, ["one", "/export"], [plan])
    assert code == 0 and err[-1] == agent_app.EXPORTED.format(count=6)
    text = _read(env)
    assert "connection password=" in text and "shows password=" in text
    assert FAKE_SECRET not in text
    assert "STDERR-MARKER" not in text
    assert "\x1b" not in text and "\x07" not in text and "example.invalid" not in text
    assert "5a6b7c8d-9e0f-4a1b-8c2d-3e4f5a6b7c8d" not in text


def test_export_aliases_deploy_root_and_home(env):
    code, _out, _err, _rec = _export(
        env, [f"read {env['root']}/x and {env['home']}/y", "/export"], [_paths_plan(env)]
    )
    assert code == 0
    text = _read(env)
    for absent in (str(env["root"]), str(env["home"]), str(env["tmp"]), SID_PATHS):
        assert absent not in text
    assert "read ./x and ~/y" in text
    assert "./.claude/skills/openstack-rca/SKILL.md" in text
    assert "status: ok\n~/notes/a.md" in text
    assert "The skill was read." in text


def test_export_skips_interrupted_turn(env, tmp_path):
    partial = tmp_path / "partial.jsonl"
    lines = (FIXTURES / "session_basic.jsonl").read_text(encoding="utf-8").splitlines(True)
    partial.write_text("".join(lines[:2]), encoding="utf-8")
    hang = {"FAKE_MODE": "replay-hang", "FAKE_FIXTURE": str(partial)}

    def err(text: str) -> None:
        if text.startswith("> ostack info server"):
            raise KeyboardInterrupt

    code, _out, _ = _chat(
        env,
        ["first one", "second one", "/export"],
        popen=PlanPopen([_paths_plan(env), hang]),
        err=err,
        now=lambda: FIXED,
    )
    assert code == 0
    text = _read(env)
    assert "first one" in text and "second one" not in text
    assert "11111111-2222-4333-8444-555555555555" not in text


@pytest.mark.parametrize(
    "plan, kept",
    [
        ({"FAKE_FIXTURE": str(FIXTURES / "session_error.jsonl")}, "status: error\nostack: error"),
        ({"FAKE_MODE": "exit", "FAKE_STATUS": "4"}, BASIC_ANSWER),
    ],
)
def test_export_keeps_stopped_turn_with_static_note(env, plan, kept):
    code, out, err, _rec = _export(env, ["first one", "/export"], [plan])
    assert code == 0
    text = _read(env)
    assert "first one" in text and kept in text
    assert "turn stopped (error)" in text
    assert "claude-code:" not in text and "exited with status" not in text
    assert SID_ERROR not in text and SID_BASIC not in text


def test_export_runtime_error_turn_not_recorded(env, monkeypatch):
    real_turn = claude_runner.ClaudeCodeSession.turn
    calls: List[str] = []

    def turn(self: Any, question: str, **kwargs: Any) -> Any:
        calls.append(question)
        if len(calls) == 1:
            raise RuntimeError(claude_runner.TURN_ACTIVE)
        return real_turn(self, question, **kwargs)

    monkeypatch.setattr(claude_runner.ClaudeCodeSession, "turn", turn)
    code, _out, err, _rec = _export(env, ["first one", "second one", "/export"])
    assert code == 0
    assert "ostack-agent: cannot start the turn (RuntimeError)" in err
    text = _read(env)
    assert "second one" in text and "first one" not in text


@pytest.mark.parametrize("limit", ["messages", "chars"])
def test_export_drops_oldest_whole_turns(env, monkeypatch, limit):
    if limit == "messages":
        monkeypatch.setattr(agent_app, "MAX_CHAT_MESSAGES", 5)
    else:
        monkeypatch.setattr(agent_app, "MAX_CHAT_CHARS", 400)
    code, out, err, rec = _export(env, ["turn one", "turn two", "turn three", "/export", "four"])
    assert code == 0 and len(out) == 4 and len(rec.calls) == 4
    assert agent_app.EXPORTED.format(count=4) in err
    text = _read(env)
    assert "... 8 earlier messages omitted" in text
    assert "turn three" in text
    assert "turn one" not in text and "turn two" not in text
    # The Claude context is not affected: every later turn still resumes.
    assert rec.argv(3) == _base_argv(env) + ["--resume", SID_BASIC]


def test_export_model_dash_without_init(env, tmp_path):
    fixture = tmp_path / "no_init.jsonl"
    lines = (FIXTURES / "session_basic.jsonl").read_text(encoding="utf-8").splitlines(True)
    fixture.write_text("".join(lines[1:]), encoding="utf-8")
    code, _out, _err, _rec = _export(env, ["one", "/export"], [{"FAKE_FIXTURE": str(fixture)}])
    assert code == 0
    text = _read(env)
    assert "- model: -" in text
    assert "- model: m\n" not in text  # never the configured model


# --------------------------------------------------------------------------
# /model (static: the Claude CLI chooses the model)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("line", ["/model", "  /model  ", "/model opus", "/model sk-not-echoed"])
def test_model_before_first_turn_static_no_process(env, line):
    code, out, err = _chat(env, [line], popen=_never)
    assert code == 0 and out == []
    assert err == ["model: -", agent_app.CLAUDE_MODEL_FIXED]
    assert "not-echoed" not in "\n".join(err)


def test_model_after_turn_shows_init_model_and_changes_nothing(env, tmp_path):
    records = [tmp_path / "r0.json", tmp_path / "r1.json"]
    rec = PlanPopen([{"FAKE_RECORD": str(path)} for path in records])
    code, out, err = _chat(
        env, ["one", "/model", "/model other-model", "two", "/export"], popen=rec, now=lambda: FIXED
    )
    assert code == 0 and out == [BASIC_ANSWER, BASIC_ANSWER]
    shown = [MODEL, agent_app.CLAUDE_MODEL_FIXED]
    start = err.index(agent_app.CLAUDE_MODEL_FIXED) - 1
    assert err[start : start + 4] == shown + shown
    # The model update line once, after the first turn only.
    assert err[start - 1] == MODEL and err.count(MODEL) == 3
    # No process for /model: the second turn still resumes the first session.
    assert len(rec.calls) == 2
    base = _base_argv(env)
    assert rec.argv(0) == base
    assert rec.argv(1) == base + ["--resume", SID_BASIC]
    for path in records:
        assert "other-model" not in json.loads(path.read_text(encoding="utf-8"))["argv"]
    assert err[-1] == agent_app.EXPORTED.format(count=8)
    text = _read(env)
    assert "- model: claude-model-fixture" in text
    assert "other-model" not in text and "/model" not in text


def test_help_lists_model_line_claude(env):
    _code, _out, err = _chat(env, ["/help"], popen=_never)
    assert any(line.lstrip().startswith("/model") for line in err)
    assert any("cannot be changed here" in line for line in err)


def test_readme_documents_claude_code_export():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    start = text.index("### `ostack-agent chat` with `claude-code`")
    section = text[start : text.index("\n### ", start + 1)]
    flat = " ".join(section.split())
    assert "not available" not in flat
    assert "`/model` (with or without a name) shows the model reported by `claude`" in flat
    for phrase in (
        "`/export [FILE.md]`",
        "`ostack-agent-YYYYMMDDTHHMMSSZ.md`",
        "mode `0600`",
        "never overwritten",
        "input summary",
        "redacted",
        "answer as printed",
    ):
        assert phrase in flat, phrase


# --------------------------------------------------------------------------
# launch banner (M5.2 item 1)
# --------------------------------------------------------------------------


def _raw_chat(
    env: Dict[str, Any], lines: Sequence[Any], columns: Any
) -> Tuple[int, List[str], List[str]]:
    stdout: List[str] = []
    stderr: List[str] = []
    code = agent_app.run_chat_claude_code(
        load_config(),
        read_line=Script(lines),
        out=stdout.append,
        err=stderr.append,
        preflight=_preflight(env),
        popen=PlanPopen(),
        columns=columns,
    )
    return code, stdout, stderr


def test_chat_banner_on_stderr_tips_once(env):
    code, out, err = _raw_chat(env, ["/exit"], lambda: 80)
    assert code == 0 and out == []
    status = "platform: rhosp | cloud: - | provider: claude-code | model: m"
    expected = banner_lines(
        __version__, status, 80, agent_app.LINE_TIPS, agent_app.CREDENTIAL_UNREADABLE
    )
    assert err == expected  # the tips line of the banner only (M5.5 R4-d)


def test_chat_banner_compact(env):
    code, out, err = _raw_chat(env, [], lambda: 79)
    assert code == 0 and out == []
    assert err[:4] == [
        f"ostack-agent {__version__}",
        err[1],
        agent_app.CREDENTIAL_UNREADABLE[:79],
        agent_app.LINE_TIPS,
    ]
    assert len(err) == 4
    assert not any(art in err for art in ASCII_ART)
    assert all(len(line) <= 79 for line in err[:4])


def test_chat_banner_secrets_and_paths_hidden(env):
    cfg = load_config()
    cfg = dataclasses.replace(
        cfg,
        cloud="lab password=hunter2",
        agent=dataclasses.replace(cfg.agent, model=f"{env['root']}/token=abc123def456"),
    )
    err: List[str] = []
    console = agent_app.Console(lambda t: None, err.append, ())
    aliases = agent_app.path_aliases(str(env["root"]), str(env["home"]))
    agent_app.chat_banner(console, lambda: 200, cfg, "claude-code", cfg.agent.model, (), aliases)
    text = "\n".join(err)
    assert "hunter2" not in text and "abc123def456" not in text
    assert str(env["root"]) not in text
    assert "model: ./" in text


def test_ask_prints_no_banner(env, monkeypatch):
    def never(*a: Any, **kw: Any) -> None:
        raise AssertionError("ask must not print the banner")

    monkeypatch.setattr(agent_app, "chat_banner", never)
    out: List[str] = []
    err: List[str] = []
    code = agent_app.run_ask_claude_code(
        load_config(), QUESTION, out=out.append, err=err.append,
        preflight=_preflight(env), popen=PlanPopen(),
    )  # fmt: skip
    assert code == 0 and out
    assert f"ostack-agent {__version__}" not in err + out
    assert not any(art in err + out for art in ASCII_ART)


# --------------------------------------------------------------------------
# line-mode spinner (stderr TTY only)
# --------------------------------------------------------------------------


def _spin_chat(env: Dict[str, Any], lines: Sequence[Any], probe: Any, **kw: Any) -> int:
    script = Script(lines)

    def read_line(prompt: str) -> str:
        probe.log.append(("read", probe.active()))
        return script(prompt)

    return agent_app.run_chat_claude_code(
        load_config(),
        read_line=read_line,
        out=probe.out,
        err=kw.pop("err", probe.err),
        preflight=_preflight(env),
        popen=kw.pop("popen", PlanPopen()),
        columns=lambda: CHAT_COLUMNS,
        spinner_factory=probe,
        **kw,
    )


def test_spinner_runs_during_each_claude_turn_only(env):
    from tests.test_agent_app_chat import assert_screen_clean
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()
    rec = PlanPopen()
    code = _spin_chat(env, [QUESTION, QUESTION], probe, popen=rec)
    assert code == 0
    assert len(probe.spinners) == 2
    probe.assert_all_stopped()
    assert [item for item in probe.log if item[0] == "read"] == [("read", False)] * 3
    assert_screen_clean(probe.log)
    assert [text for kind, text in probe.log if kind == "out"] == [BASIC_ANSWER] * 2
    rec.assert_reaped()


def test_claude_chat_injected_err_uses_no_default_spinner(env, monkeypatch):
    monkeypatch.setattr(agent_app, "default_line_spinner", lambda: pytest.fail("no spinner"))
    code, out, _err = _chat(env, [QUESTION])
    assert code == 0 and out == [BASIC_ANSWER]


@pytest.mark.parametrize(
    "error, expected_code, expected_err",
    [
        (None, 0, "ostack-agent: turn stopped (error)"),
        (KeyboardInterrupt(), 0, "ostack-agent: interrupted"),
        (SignalInterrupt(signal.SIGTERM), 128 + signal.SIGTERM, "ostack-agent: interrupted"),
        (ValueError("v"), 0, "ostack-agent: cannot start the turn (ValueError)"),
        (RuntimeError("r"), 0, "ostack-agent: cannot start the turn (RuntimeError)"),
        (agent_app.OutputFailed(), 1, None),
    ],
)
def test_spinner_stopped_on_every_claude_turn_end(
    env, monkeypatch, error, expected_code, expected_err
):
    from tests.test_agent_app_chat import assert_screen_clean
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()

    def turn(session: Any, renderer: Any, question: str, recorder: Any = None) -> List[Any]:
        assert probe.active()
        renderer.console.err("> ostack info server")
        if error is not None:
            raise error
        renderer.console.err("ostack-agent: turn stopped (error)")
        return []

    monkeypatch.setattr(agent_app, "_claude_chat_turn", turn)
    code = _spin_chat(env, [QUESTION], probe, popen=_never)
    assert code == expected_code
    probe.assert_all_stopped()
    assert_screen_clean(probe.log)
    errs = [text for kind, text in probe.log if kind == "err"]
    if expected_err is not None:
        assert expected_err in errs


# --------------------------------------------------------------------------
# banner credential line (M5.5 R4-e5b)
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "role, line",
    [
        ("admin", "credential: admin (read-only enforced by ostack-agent)"),
        ("reader", "credential: reader"),
        ("member", "credential: member"),
        ("unknown", "credential: unknown"),
        (None, "credential: unknown (run 'ostack-agent doctor')"),
        (ValueError("probe broke"), "credential: unknown (run 'ostack-agent doctor')"),
    ],
)
def test_chat_banner_credential_line(env, monkeypatch, role, line):
    calls: List[Any] = []

    def probe() -> Any:
        calls.append(())
        if isinstance(role, BaseException):
            raise role
        return role

    monkeypatch.setattr(agent_app, "credential_probe", probe)
    code, out, err = _raw_chat(env, [QUESTION, QUESTION, "/exit"], lambda: 120)
    assert code == 0
    assert calls == [()]  # once per chat
    status = "platform: rhosp | cloud: - | provider: claude-code | model: m"
    expected = banner_lines(__version__, status, 120, agent_app.LINE_TIPS, line)
    assert err[: len(expected)] == expected
    assert err.count(agent_app.LINE_TIPS) == 1
    assert err.count(line) == 1
    assert not any(text.startswith("credential:") for text in out)


def test_chat_not_ready_does_not_probe(env, monkeypatch):
    calls: List[Any] = []
    monkeypatch.setattr(agent_app, "credential_probe", lambda: calls.append(()) or "admin")

    def refuse(*a: Any, **kw: Any) -> Any:
        raise launcher.LaunchError("refused")

    stderr: List[str] = []
    code = agent_app.run_chat_claude_code(
        load_config(), read_line=Script([]), out=lambda t: None, err=stderr.append,
        preflight=refuse, popen=PlanPopen(), columns=lambda: 120,
    )  # fmt: skip
    assert code == 1 and calls == []
    assert not any(text.startswith("credential:") for text in stderr)


def test_ask_does_not_probe(env, monkeypatch):
    calls: List[Any] = []
    monkeypatch.setattr(agent_app, "credential_probe", lambda: calls.append(()) or "admin")
    out: List[str] = []
    err: List[str] = []
    code = agent_app.run_ask_claude_code(
        load_config(), QUESTION, out=out.append, err=err.append,
        preflight=_preflight(env), popen=PlanPopen(),
    )  # fmt: skip
    assert code == 0 and calls == []
    assert not any(text.startswith("credential:") for text in out + err)


def test_chat_probe_interrupt_ends_the_chat(env, monkeypatch):
    """Ctrl-C while the credential probe runs (follow-up M5.5 R4-e5b)."""
    calls: List[Any] = []

    def probe() -> Any:
        calls.append(())
        raise KeyboardInterrupt

    monkeypatch.setattr(agent_app, "credential_probe", probe)
    popen = PlanPopen()
    stdout: List[str] = []
    stderr: List[str] = []
    code = agent_app.run_chat_claude_code(
        load_config(), read_line=Script([QUESTION]), out=stdout.append, err=stderr.append,
        preflight=_preflight(env), popen=popen, columns=lambda: 120,
    )  # fmt: skip
    assert code == agent_app.INTERRUPTED_EXIT and calls == [()]
    assert stderr == [agent_app.INTERRUPTED] and stdout == []
    assert popen.calls == []  # no question was ever sent
    assert agent_app.LINE_TIPS not in stderr


# --------------------------------------------------------------------------
# M5.5 R4-d: tips once, banner model, model update line, spinner
# --------------------------------------------------------------------------


def _fixture_with_model(tmp: Path, model: str) -> str:
    """session_basic.jsonl with the init model replaced."""
    text = (FIXTURES / "session_basic.jsonl").read_text(encoding="utf-8")
    path = tmp / ("model_" + str(abs(hash(model))) + ".jsonl")
    path.write_text(text.replace("claude-model-fixture", model), encoding="utf-8")
    return str(path)


def test_chat_tips_once_before_first_prompt_stdout_empty(env):
    events: List[Tuple[str, str]] = []
    script = Script([QUESTION])

    def read_line(prompt: str) -> str:
        events.append(("read", prompt))
        return script(prompt)

    code = agent_app.run_chat_claude_code(
        load_config(),
        read_line=read_line,
        out=lambda text: events.append(("out", text)),
        err=lambda text: events.append(("err", text)),
        preflight=_preflight(env),
        popen=PlanPopen(),
        columns=lambda: 120,
    )
    assert code == 0
    before = events[: events.index(("read", "> "))]
    errs = [text for kind, text in events if kind == "err"]
    assert sum("/help" in t and "/exit" in t for t in errs) == 1
    assert ("err", agent_app.LINE_TIPS) in before
    assert not any(kind == "out" for kind, _ in before)
    assert [text for kind, text in events if kind == "out"] == [BASIC_ANSWER]


@pytest.mark.parametrize(
    "agent, shown",
    [
        ("agent:\n  provider: claude-code\n", "chosen by the Claude CLI"),
        ("agent:\n  provider: claude-code\n  model: m\n", "m"),
    ],
)
def test_chat_banner_model_from_the_start(env, agent, shown):
    _write_config(env, agent)
    code, out, err = _raw_chat(env, [], lambda: 120)
    assert code == 0 and out == []
    status = f"platform: rhosp | cloud: - | provider: claude-code | model: {shown}"
    assert status in err
    assert not any(line.endswith("| model: -") for line in err)
    assert agent_cli.STATUS_MODEL_CLAUDE == agent_app.MODEL_LINE.format(
        model=agent_app.CLAUDE_MODEL_CHOSEN
    )


def test_chat_banner_model_text_width_capped(env):
    _write_config(env, "agent:\n  provider: claude-code\n")
    code, _out, err = _raw_chat(env, [], lambda: 30)
    assert code == 0
    assert all(len(line) <= 30 for line in err)


def test_model_line_when_first_known_then_on_change_only(env, tmp_path):
    other = _fixture_with_model(tmp_path, "claude-model-other")
    rec = PlanPopen([{}, {}, {"FAKE_FIXTURE": other}, {"FAKE_FIXTURE": other}])
    code, out, err = _chat(env, ["one", "two", "three", "four"], popen=rec)
    assert code == 0 and out == [BASIC_ANSWER] * 4
    models = [line for line in err if line.startswith("model: ")]
    assert models == [MODEL, "model: claude-model-other"]
    # Written after the answer of the turn that reported it, never on stdout.
    assert not any(text.startswith("model: ") for text in out)
    rec.assert_reaped()


def test_model_line_redacted_and_path_aliased(env, tmp_path):
    model = str(env["home"]) + "/models/x password=" + FAKE_SECRET
    rec = PlanPopen([{"FAKE_FIXTURE": _fixture_with_model(tmp_path, model)}])
    code, _out, err = _chat(env, ["one"], popen=rec)
    assert code == 0
    models = [line for line in err if line.startswith("model: ")]
    assert len(models) == 1
    assert models[0].startswith("model: ~/models/x")
    assert FAKE_SECRET not in "\n".join(err)
    assert str(env["home"]) not in models[0]


def test_no_model_line_while_unknown(env, tmp_path):
    fixture = tmp_path / "no_init.jsonl"
    lines = (FIXTURES / "session_basic.jsonl").read_text(encoding="utf-8").splitlines(True)
    fixture.write_text("".join(lines[1:]), encoding="utf-8")
    rec = PlanPopen([{"FAKE_FIXTURE": str(fixture)}])
    code, _out, err = _chat(env, ["one"], popen=rec)
    assert code == 0
    assert not any(line.startswith("model: ") for line in err)


def test_claude_spinner_stops_before_the_answer(env):
    from tests.test_agent_app_chat import assert_screen_clean
    from tests.test_line_spinner import SpinnerProbe

    probe = SpinnerProbe()
    states: List[Tuple[str, bool]] = []

    def out(text: str) -> None:
        states.append((text, probe.active()))
        probe.out(text)

    def err(text: str) -> None:
        if text.startswith("> "):
            states.append((text, probe.active()))
        probe.err(text)

    code = agent_app.run_chat_claude_code(
        load_config(),
        read_line=Script([QUESTION]),
        out=out,
        err=err,
        preflight=_preflight(env),
        popen=PlanPopen(),
        columns=lambda: CHAT_COLUMNS,
        spinner_factory=probe,
    )
    assert code == 0
    probe.assert_all_stopped()
    assert states == [
        ("> ostack info server 11111111-2222-4333-8444-555555555555", True),
        (BASIC_ANSWER, False),
    ]
    assert_screen_clean(probe.log)


@pytest.mark.parametrize("tty", [True, False])
def test_claude_default_spinner_bytes_only_on_stderr(env, monkeypatch, capsys, tty):
    monkeypatch.setattr(agent_app, "_stderr_isatty", lambda: tty)
    monkeypatch.setenv("TERM", "xterm")
    rec = PlanPopen()
    code = agent_app.run_chat_claude_code(
        load_config(),
        read_line=Script([QUESTION]),
        preflight=_preflight(env),
        popen=rec,
        columns=lambda: CHAT_COLUMNS,
    )
    assert code == 0
    captured = capsys.readouterr()
    assert captured.out == BASIC_ANSWER + "\n"
    assert "\r" not in captured.out and "working" not in captured.out
    if tty:
        assert "\r" in captured.err and "working" in captured.err
    else:
        assert "\r" not in captured.err and "working" not in captured.err
    rec.assert_reaped()
