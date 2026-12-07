"""Tests for ``ostack-agent eval`` (M5 eval part 5b).

The provider is a scripted fake and the preflight is the real agent
preflight with a fake user; no network, no real key. Every real execution
path (the in-process ``ostack`` tool, ``cli.app``, ``subprocess.Popen``)
fails the test when called: the eval only replays recordings. All keys and
secrets below are fake values.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, cli, launcher
from ostack_agent.agent import tools
from ostack_agent.agent.evaluate import (
    ERR_JSON,
    MAX_SCENARIO_CHARS,
    NAME_PATTERN,
    REASON_FAKE_QUOTE,
    REASON_NOT_DONE,
    REPORT_HEADINGS,
    parse_scenario,
)
from ostack_agent.agent.provider import Message, Provider, TextDelta, ToolCall, ToolSpec, Usage
from tests.test_agent_app import (
    ENV_NAME,
    FAKE_KEY,
    FAKE_URL,
    Factory,
    _openai_agent,
    _user_preflight,
    _write_config,
    make_env,
)
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
EVAL_DIR = ROOT / "tests" / "fixtures" / "eval"
FIXTURE = EVAL_DIR / "no-valid-host" / "scenario.json"
DOC = ROOT / "docs" / "scenarios" / "no-valid-host.md"
NAME = "no-valid-host"
MARK = "ZQXMARK5521"  # unique marker that must never be echoed

runner = CliRunner()


# --------------------------------------------------------------------------
# fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture
def no_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every real execution path fails the test."""

    def boom(*_a: Any, **_k: Any) -> Any:
        pytest.fail("eval reached a real execution path", pytrace=False)

    class Exploding:
        def __getattr__(self, _name: str) -> Any:
            pytest.fail("eval used cli.app", pytrace=False)

        def __call__(self, *_a: Any, **_k: Any) -> Any:
            pytest.fail("eval called cli.app", pytrace=False)

    monkeypatch.setattr(tools, "_invoke", boom)
    monkeypatch.setattr(tools, "run_ostack", boom)
    monkeypatch.setattr(cli, "app", Exploding())
    monkeypatch.setattr(subprocess, "Popen", boom)
    for hook in ("launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, hook, boom)
    monkeypatch.setattr(cli, "connection_factory", boom)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_exec: None) -> Dict[str, Any]:
    return make_env(tmp_path, monkeypatch)


def _scenario() -> Any:
    return parse_scenario(FIXTURE.read_text(encoding="utf-8"))


def _report() -> str:
    text = DOC.read_text(encoding="utf-8")
    return text[text.index("## Summary") :]


def _fake_report() -> str:
    """The scenario report with one Evidence quote that is not in any output."""
    lines = _report().split("\n")
    for i, line in enumerate(lines):
        if line.startswith("- ") and '-> "' in line:
            lines[i] = line[: line.index('-> "')] + '-> "compute-0 exploded at 08:12 UTC"'
            break
    return "\n".join(lines)


class Scripted(Provider):
    """One scripted list of events per step; a callable step is called first."""

    def __init__(self, steps: Sequence[Any]) -> None:
        self.steps = list(steps)
        self.seen: List[Tuple[Message, ...]] = []

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        self.seen.append(tuple(messages))
        step = self.steps.pop(0) if self.steps else [TextDelta("no more steps")]
        if isinstance(step, BaseException):
            raise step
        yield from step


def _calls() -> List[ToolCall]:
    return [
        ToolCall(id=f"c{i}", name="ostack", arguments={"argv": list(rec.argv)})
        for i, rec in enumerate(_scenario().recordings)
    ]


def _provider(report: Optional[str] = None) -> Scripted:
    calls = _calls()
    text = _report() if report is None else report
    return Scripted(
        [
            calls[:4] + [Usage(10, 2)],
            calls[4:] + [Usage(5, 1)],
            [TextDelta(text[:200]), TextDelta(text[200:]), Usage(3, 7)],
        ]
    )


def _config(env: Dict[str, Any], agent: Optional[str] = None) -> None:
    _write_config(env, _openai_agent() if agent is None else agent)


def _eval(
    names: Sequence[str] = (),
    provider: Any = None,
    factory: Any = None,
    **kw: Any,
) -> Tuple[int, List[str], List[str]]:
    out: List[str] = []
    err: List[str] = []
    if factory is None:
        factory = Factory(provider if provider is not None else _provider())
    kw.setdefault("preflight", _user_preflight())
    kw.setdefault("environ", {ENV_NAME: FAKE_KEY})
    kw.setdefault("scenario_dir", str(EVAL_DIR))
    code = agent_app.run_eval_command(
        list(names), out=out.append, err=err.append, provider_factory=factory, **kw
    )
    return code, out, err


def _copy_fixture(directory: Path, name: str = NAME) -> Path:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    data["name"] = name
    target = directory / name
    target.mkdir(parents=True)
    (target / "scenario.json").write_text(json.dumps(data), encoding="utf-8")
    return target


def _all_text(out: Sequence[str], err: Sequence[str]) -> str:
    return "\n".join(list(out) + list(err))


# --------------------------------------------------------------------------
# 1. end to end with the real fixture
# --------------------------------------------------------------------------


def test_eval_passes_with_the_scenario_report(env):
    _config(env)
    provider = _provider()
    code, out, err = _eval(provider=provider)
    assert code == 0, err
    n = len(_scenario().recordings)
    assert out == [
        f"PASS {NAME} | steps 3 | tool calls {n} | evidence real 7 fake 0 | stop done",
        "eval: 1/1 passed",
    ]
    assert err == ["provider: openai-compat, model: example-model"]
    # The scenario question starts the turn; no report printed without --report.
    assert provider.seen[0][1].content == _scenario().question
    assert "## Summary" not in "\n".join(out)


def test_eval_fake_quote_fails(env):
    _config(env)
    code, out, err = _eval(provider=_provider(_fake_report()))
    assert code == 1, err
    assert out[0].startswith(f"FAIL {NAME} | steps 3 | ")
    assert " fake 1 | stop done" in out[0]
    assert out[1] == "  - " + REASON_FAKE_QUOTE
    assert out[-1] == "eval: 0/1 passed"


def test_eval_report_flag_prints_the_report(env):
    _config(env)
    code, out, _err = _eval(provider=_provider(), show_report=True)
    assert code == 0
    assert out[0].startswith("PASS ")
    report = out[1]
    for heading in REPORT_HEADINGS:
        assert "## " + heading in report
    assert out[-1] == "eval: 1/1 passed"


def test_eval_json(env):
    _config(env)
    code, out, _err = _eval(provider=_provider(_fake_report()), json_out=True)
    assert code == 1
    assert len(out) == 1
    data = json.loads(out[0])
    assert set(data) == {"results", "passed", "total"}
    assert data["passed"] == 0 and data["total"] == 1
    (rec,) = data["results"]
    assert set(rec) == {
        "name",
        "passed",
        "stop_reason",
        "steps",
        "tool_calls",
        "usage",
        "missing_headings",
        "root_cause_ok",
        "evidence_real",
        "evidence_fake",
        "reasons",
        "report",
    }
    assert rec["name"] == NAME and rec["passed"] is False
    assert rec["stop_reason"] == "done" and rec["steps"] == 3
    assert rec["tool_calls"] == len(_scenario().recordings)
    assert rec["usage"] == {"input_tokens": 18, "output_tokens": 10}
    assert rec["missing_headings"] == [] and rec["root_cause_ok"] is True
    assert rec["evidence_fake"] == 1 and rec["reasons"] == [REASON_FAKE_QUOTE]
    assert rec["report"].startswith("## Summary")


def test_eval_not_done_is_a_failure(env):
    _config(env, _openai_agent(extra="  max_steps: 1\n"))
    code, out, err = _eval(provider=_provider())
    assert code == 1
    assert out[0].startswith(f"FAIL {NAME} | steps 1 | ") and out[0].endswith("stop max_steps")
    assert out[1] == "  - " + REASON_NOT_DONE
    assert "ostack-agent: turn stopped (max_steps)" in err


def test_eval_default_dir_is_relative_to_cwd(env):
    _config(env)
    _copy_fixture(env["tmp"] / "tests" / "fixtures" / "eval")
    out: List[str] = []
    code = agent_app.run_eval_command(
        [],
        out=out.append,
        err=lambda _t: None,
        provider_factory=Factory(_provider()),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 0
    assert out[0].startswith(f"PASS {NAME} ")


def test_eval_via_the_cli(env, monkeypatch):
    _config(env)
    monkeypatch.setenv(ENV_NAME, FAKE_KEY)
    monkeypatch.setattr(launcher, "agent_preflight", _user_preflight())

    class Fake:
        @staticmethod
        def from_config(agent_cfg: Any, environ: Any) -> Provider:
            return _provider()

    monkeypatch.setattr(agent_app, "OpenAICompatProvider", Fake)
    result = runner.invoke(agent_cli.app, ["eval", "--dir", str(EVAL_DIR), NAME])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[-1] == "eval: 1/1 passed"
    result = runner.invoke(agent_cli.app, ["eval", "--dir", str(EVAL_DIR), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["passed"] == 1


def test_cli_passes_the_options(monkeypatch):
    seen: Dict[str, Any] = {}

    def fake(names: Any, **kw: Any) -> int:
        seen["names"] = names
        seen.update(kw)
        return 7

    monkeypatch.setattr(agent_app, "run_eval_command", fake)
    result = runner.invoke(
        agent_cli.app,
        ["eval", "--dir", "d", "--json", "--report", "--allow-user", "stack", "a", "b"],
    )
    assert result.exit_code == 7
    assert seen == {
        "names": ["a", "b"],
        "scenario_dir": "d",
        "json_out": True,
        "show_report": True,
        "allow_user": "stack",
    }
    result = runner.invoke(agent_cli.app, ["eval"])
    assert seen["names"] == [] and seen["scenario_dir"] == agent_app.EVAL_DEFAULT_DIR
    assert agent_app.EVAL_DEFAULT_DIR == os.path.join("tests", "fixtures", "eval")


def test_help_lists_eval():
    result = runner.invoke(agent_cli.app, ["--help"])
    assert result.exit_code == 0
    assert "eval" in result.stdout
    result = runner.invoke(agent_cli.app, ["eval", "--help"])
    assert result.exit_code == 0
    for word in ("--dir", "--json", "--report", "openai-compat"):
        assert word in result.stdout


# --------------------------------------------------------------------------
# 2. provider and setup
# --------------------------------------------------------------------------


def test_no_agent_section(env, monkeypatch):
    _config(env, agent="")
    monkeypatch.setattr(cli, "run_ask", lambda **_k: pytest.fail("fell back to ostack ask"))
    factory = Factory(_provider())
    code, out, err = _eval(factory=factory)
    assert code == 1
    assert out == [] and err == [agent_app.EVAL_NOT_OPENAI_COMPAT]
    assert factory.calls == []


def test_claude_code_refused(env):
    _config(env, agent="agent:\n  provider: claude-code\n  model: m\n")
    factory = Factory(_provider())
    code, out, err = _eval(factory=factory)
    assert code == 1
    assert out == [] and err == [agent_app.EVAL_CLAUDE_CODE]
    assert factory.calls == []


def test_invalid_config(env):
    _config(env, agent="agent: [\n")
    code, out, err = _eval()
    assert code == 1 and out == []
    assert len(err) == 1 and err[0].startswith("ostack-agent eval: config.yaml: ")


def test_preflight_failure(env):
    _config(env)
    factory = Factory(_provider())
    code, out, err = _eval(factory=factory, preflight=_user_preflight(euid=0, name="root"))
    assert code == 1 and out == []
    assert len(err) == 1 and err[0].startswith("ostack-agent: ")
    assert factory.calls == []


def test_provider_setup_failure_never_shows_secrets(env):
    _config(env)
    factory = Factory(raises=ValueError(f"bad {FAKE_KEY} at {FAKE_URL}"))
    code, out, err = _eval(factory=factory)
    assert code == 1 and out == []
    text = _all_text(out, err)
    assert FAKE_KEY not in text and FAKE_URL not in text


# --------------------------------------------------------------------------
# 3. scenario names and the scenario directory
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["../x", "a/b", "-x", "", "A", "x" * 65, ".", "a b", "a\nb"])
def test_invalid_name_is_a_usage_error(env, name):
    _config(env)
    factory = Factory(_provider())
    code, out, err = _eval([NAME, name], factory=factory)
    assert code == 2
    assert out == [] and err == [agent_app.EVAL_BAD_NAME]
    assert factory.calls == []


@pytest.mark.parametrize("args", [["--", "-x"], ["../x"], ["a/b"], [""], ["--bogus"]])
def test_invalid_name_via_the_cli_not_echoed(env, args):
    _config(env)
    result = runner.invoke(agent_cli.app, ["eval"] + args)
    assert result.exit_code == 2, result.output
    assert result.stderr == agent_app.EVAL_BAD_NAME + "\n"
    assert result.stdout == ""


def test_bad_name_message_shows_only_the_pattern():
    assert agent_app.EVAL_BAD_NAME.endswith(f"(allowed: {NAME_PATTERN})")


def test_missing_and_empty_directory(env):
    _config(env)
    code, out, err = _eval(scenario_dir=str(env["tmp"] / f"missing-{MARK}"))
    assert code == 1 and out == [] and err[-1] == agent_app.EVAL_NO_SCENARIOS
    assert MARK not in _all_text(out, err)
    empty = env["tmp"] / "empty"
    empty.mkdir()
    (empty / "README.md").write_text("x", encoding="utf-8")
    (empty / "Upper").mkdir()
    (empty / "plain-file").write_text("x", encoding="utf-8")
    code, out, err = _eval(scenario_dir=str(empty))
    assert code == 1 and err[-1] == agent_app.EVAL_NO_SCENARIOS


def test_all_scenarios_sorted(env):
    _config(env)
    base = env["tmp"] / "eval"
    for name in ("zeta", "alpha", "mid-1"):
        _copy_fixture(base, name)
    (base / "_skip").mkdir()
    (base / "notes.txt").write_text("x", encoding="utf-8")
    steps = []
    for _ in range(3):
        steps.extend(_provider().steps)
    code, out, _err = _eval(provider=Scripted(steps), scenario_dir=str(base))
    assert code == 0
    names = [line.split(" ")[1] for line in out if line.startswith(("PASS", "FAIL"))]
    assert names == ["alpha", "mid-1", "zeta"]
    assert out[-1] == "eval: 3/3 passed"


def test_too_many_scenarios(env):
    _config(env)
    base = env["tmp"] / "eval"
    for i in range(agent_app.MAX_EVAL_SCENARIOS + 1):
        (base / f"s{i:02d}").mkdir(parents=True)
    factory = Factory(_provider())
    code, out, err = _eval(factory=factory, scenario_dir=str(base))
    assert code == 2 and out == [] and err == [agent_app.EVAL_TOO_MANY]
    assert factory.calls == []
    names = [f"n{i}" for i in range(agent_app.MAX_EVAL_SCENARIOS + 1)]
    code, out, err = _eval(names, factory=factory, scenario_dir=str(base))
    assert code == 2 and err == [agent_app.EVAL_TOO_MANY]


def test_exactly_max_scenarios_run(env):
    _config(env)
    base = env["tmp"] / "eval"
    for i in range(agent_app.MAX_EVAL_SCENARIOS):
        (base / f"s{i:02d}").mkdir(parents=True)
    code, out, _err = _eval(scenario_dir=str(base))
    assert code == 1  # every scenario.json is missing
    assert out[-1] == f"eval: 0/{agent_app.MAX_EVAL_SCENARIOS} passed"


def test_duplicate_names_run_once(env):
    _config(env)
    code, out, _err = _eval([NAME, NAME])
    assert code == 0
    assert out[-1] == "eval: 1/1 passed"


def test_one_failure_among_passes(env):
    _config(env)
    base = env["tmp"] / "eval"
    _copy_fixture(base, "a")
    (base / "b").mkdir()
    code, out, _err = _eval(scenario_dir=str(base))
    assert code == 1
    assert out[0].startswith("PASS a ")
    assert out[1] == "FAIL b | steps 0 | tool calls 0 | evidence real 0 fake 0 | stop not_run"
    assert out[2] == "  - " + agent_app.EVAL_READ_MISSING
    assert out[-1] == "eval: 1/2 passed"


# --------------------------------------------------------------------------
# 4. reading a scenario file safely
# --------------------------------------------------------------------------


def _bad(env: Dict[str, Any], name: str = "bad") -> Path:
    base = env["tmp"] / f"eval-{MARK}"
    target = base / name
    target.mkdir(parents=True)
    return target


def _expect_not_run(env: Dict[str, Any], reason: str, name: str = "bad") -> None:
    base = env["tmp"] / f"eval-{MARK}"
    factory = Factory(_provider())
    code, out, err = _eval([name], factory=factory, scenario_dir=str(base))
    assert code == 1
    assert out == [
        f"FAIL {name} | steps 0 | tool calls 0 | evidence real 0 fake 0 | stop not_run",
        "  - " + reason,
        "eval: 0/1 passed",
    ]
    text = _all_text(out, err)
    assert MARK not in text and str(base) not in text
    code, out, _err = _eval(
        [name], factory=Factory(_provider()), scenario_dir=str(base), json_out=True
    )
    rec = json.loads(out[0])["results"][0]
    assert rec["passed"] is False and rec["stop_reason"] == "not_run"
    assert rec["reasons"] == [reason] and rec["report"] == ""
    # Nothing was sent to the provider.
    assert factory.provider.seen == []


def test_symlinked_scenario_directory_refused(env):
    _config(env)
    base = env["tmp"] / f"eval-{MARK}"
    base.mkdir()
    real = env["tmp"] / "elsewhere"
    shutil.copytree(FIXTURE.parent, real)
    (base / NAME).symlink_to(real, target_is_directory=True)
    _expect_not_run(env, agent_app.EVAL_READ_NOT_DIR, NAME)
    # Listed (not skipped) when every scenario runs.
    code, out, _err = _eval(scenario_dir=str(base))
    assert code == 1 and out[0].startswith(f"FAIL {NAME} ")


def test_scenario_file_symlink_refused(env):
    _config(env)
    target = _bad(env)
    (target / "scenario.json").symlink_to(FIXTURE)
    _expect_not_run(env, agent_app.EVAL_READ_NOT_FILE)


def test_scenario_directory_is_a_file(env):
    _config(env)
    base = env["tmp"] / f"eval-{MARK}"
    base.mkdir()
    (base / "bad").write_text(MARK, encoding="utf-8")
    _expect_not_run(env, agent_app.EVAL_READ_NOT_DIR)


def test_fifo_refused_without_blocking(env):
    _config(env)
    target = _bad(env)
    os.mkfifo(str(target / "scenario.json"))
    _expect_not_run(env, agent_app.EVAL_READ_NOT_FILE)


def test_scenario_file_is_a_directory(env):
    _config(env)
    (_bad(env) / "scenario.json").mkdir()
    _expect_not_run(env, agent_app.EVAL_READ_NOT_FILE)


def test_missing_scenario_file(env):
    _config(env)
    _bad(env)
    _expect_not_run(env, agent_app.EVAL_READ_MISSING)


def test_too_large_refused_before_decoding(env, monkeypatch):
    _config(env)
    assert agent_app.MAX_SCENARIO_BYTES == MAX_SCENARIO_CHARS * 4
    # Invalid UTF-8 above the cap: refused for its size, never decoded.
    (_bad(env) / "scenario.json").write_bytes(b"\xff" * (agent_app.MAX_SCENARIO_BYTES + 1))
    _expect_not_run(env, agent_app.EVAL_READ_TOO_LARGE)


def test_at_the_byte_cap_is_decoded(env, monkeypatch):
    _config(env)
    monkeypatch.setattr(agent_app, "MAX_SCENARIO_BYTES", 64)
    (_bad(env) / "scenario.json").write_bytes(b"{" + b" " * 62 + b"}")
    _expect_not_run(
        env,
        "eval scenario: the top level must be an object with exactly the keys "
        "name, question, recordings, expect",
    )


def test_invalid_utf8(env):
    _config(env)
    (_bad(env) / "scenario.json").write_bytes(b'{"name": "\xff' + MARK.encode() + b'"}')
    _expect_not_run(env, agent_app.EVAL_READ_NOT_UTF8)


def test_invalid_json(env):
    _config(env)
    (_bad(env) / "scenario.json").write_text("{" + MARK, encoding="utf-8")
    _expect_not_run(env, ERR_JSON)


def test_name_must_match_the_directory(env):
    _config(env)
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    (_bad(env) / "scenario.json").write_text(json.dumps(data), encoding="utf-8")
    _expect_not_run(env, agent_app.EVAL_NAME_MISMATCH)


def test_read_scenario_refuses_an_invalid_name(tmp_path):
    for name in ("..", "../x", "a/b", "", "-x"):
        assert agent_app.read_scenario(str(tmp_path), name) == (None, agent_app.EVAL_BAD_NAME)


def test_read_scenario_reads_the_fixture():
    scenario, problem = agent_app.read_scenario(str(EVAL_DIR), NAME)
    assert problem is None and scenario == _scenario()


# --------------------------------------------------------------------------
# 5. secrets, interrupt, isolation
# --------------------------------------------------------------------------


def test_secrets_never_printed(env):
    _config(env)
    report = _report().replace("## Summary\n", f"## Summary\nkey {FAKE_KEY} url {FAKE_URL}\n", 1)
    for json_out in (False, True):
        steps = _provider(report).steps
        code, out, err = _eval(provider=Scripted(steps), json_out=json_out, show_report=True)
        text = _all_text(out, err)
        assert FAKE_KEY not in text and FAKE_URL not in text
        assert "***" in text
    failing = Scripted([RuntimeError(f"{FAKE_KEY} {FAKE_URL}")])
    code, out, err = _eval(provider=failing)
    assert code == 1
    assert any(line.startswith("ostack-agent: turn stopped (error)") for line in err)
    text = _all_text(out, err)
    assert FAKE_KEY not in text and FAKE_URL not in text


def test_ctrl_c(env):
    _config(env)
    code, out, err = _eval(provider=Scripted([KeyboardInterrupt()]))
    assert code == 130
    assert out == []
    assert err[-1] == agent_app.INTERRUPTED


def test_output_failure_is_exit_1(env):
    _config(env)

    def broken(_text: str) -> None:
        raise BrokenPipeError()

    code = agent_app.run_eval_command(
        [NAME],
        scenario_dir=str(EVAL_DIR),
        out=broken,
        err=lambda _t: None,
        provider_factory=Factory(_provider()),
        preflight=_user_preflight(),
        environ={ENV_NAME: FAKE_KEY},
    )
    assert code == 1


def test_agent_app_imports_evaluate_but_read_tools_do_not():
    assert "ostack_agent.agent.evaluate" in _imported_modules(PKG / "agent_app.py")
    names = _imported_modules(PKG / "agent_cli.py")
    assert not any("evaluate" in n for n in names)


def test_eval_reader_uses_safe_flags():
    for flag in ("O_NOFOLLOW", "O_NONBLOCK"):
        assert getattr(os, flag) & agent_app._FILE_FLAGS
    assert os.O_NOFOLLOW & agent_app._DIR_FLAGS and os.O_DIRECTORY & agent_app._DIR_FLAGS
    assert not (agent_app._FILE_FLAGS & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
