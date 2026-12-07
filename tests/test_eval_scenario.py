"""Tests for the eval scenario format and the replay tool runner.

``agent/evaluate.py`` is pure: the scenario text is passed in, and the
replay runner answers only from the recordings (the real ``ostack`` CLI is
replaced by fakes that fail the test when called). The fixture
tests/fixtures/eval/no-valid-host/scenario.json is checked against the real
walk of tests/test_scenario_no_valid_host.py so it cannot go stale.
"""

import dataclasses
import json
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Sequence

import pytest

from ostack_agent import cli
from ostack_agent.agent import evaluate, tools
from ostack_agent.agent.evaluate import (
    ERR_ARGV,
    ERR_DUPLICATE,
    ERR_EXIT_CODE,
    ERR_EXPECT,
    ERR_JSON,
    ERR_MIN_EVIDENCE,
    ERR_NAME,
    ERR_OUTPUT,
    ERR_QUESTION,
    ERR_RECORDING,
    ERR_RECORDINGS,
    ERR_ROOT_CAUSE,
    ERR_SIZE,
    ERR_TOP,
    ERR_TYPE,
    MAX_SCENARIO_CHARS,
    NO_RECORDING,
    Expectation,
    Recording,
    ReplayRunner,
    Scenario,
    ScenarioError,
    parse_scenario,
)
from ostack_agent.agent.loop import ToolOutput, run_turn
from ostack_agent.agent.provider import Message, Provider, TextDelta, ToolCall, ToolSpec
from ostack_agent.agent.tools import (
    MAX_OUTPUT_CHARS,
    MAX_OUTPUT_LINES,
    REFUSED_AGENT,
    REFUSED_METACHAR,
    TRUNCATED_MARKER,
    ToolResult,
    cap_output,
    run_ostack,
)
from ostack_agent.redact import redact_text
from tests import test_scenario_no_valid_host as nvh
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
EVALUATE = PKG / "agent" / "evaluate.py"
FIXTURE = ROOT / "tests" / "fixtures" / "eval" / "no-valid-host" / "scenario.json"
MARK = "ZQXMARK7731"  # unique marker that must never appear in an error
FAKE_SECRET = "hunter2"  # noqa: S105  # fake value, must be redacted

# The scenario walk fixture (real CLI, fake cloud, strict fake ssh).
walk = nvh.walk


def _base() -> Dict[str, Any]:
    return {
        "name": "sample-1",
        "question": "Why is server x in ERROR?",
        "recordings": [
            {"argv": ["detect"], "exit_code": 0, "output": "platform: rhosp | source: config"},
            {"argv": ["info", "service"], "exit_code": 0, "output": "id  binary  state\n1 a down"},
        ],
        "expect": {"root_cause": ["down"], "min_evidence": 1},
    }


def _text(data: Any) -> str:
    return json.dumps(data)


def _error(text: Any) -> ScenarioError:
    with pytest.raises(ScenarioError) as info:
        parse_scenario(text)
    exc = info.value
    # Fixed messages: never chained to a parser error, never echo input.
    assert exc.__cause__ is None and exc.__context__ is None
    return exc


# --------------------------------------------------------------------------
# 1. parse_scenario
# --------------------------------------------------------------------------


def test_parse_valid_scenario() -> None:
    sc = parse_scenario(_text(_base()))
    assert sc == Scenario(
        name="sample-1",
        question="Why is server x in ERROR?",
        recordings=(
            Recording(("detect",), 0, "platform: rhosp | source: config"),
            Recording(("info", "service"), 0, "id  binary  state\n1 a down"),
        ),
        expect=Expectation(root_cause=("down",), min_evidence=1),
    )
    assert isinstance(sc.recordings, tuple) and isinstance(sc.recordings[0].argv, tuple)
    assert isinstance(sc.expect.root_cause, tuple)
    for obj, field in ((sc, "name"), (sc.recordings[0], "output"), (sc.expect, "min_evidence")):
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, field, "x")


def test_parse_limits_accepted_at_bounds() -> None:
    data = _base()
    data["name"] = "a" + "-" * 63
    data["question"] = "q" * 2000
    data["recordings"] = [
        {"argv": ["info", "server", f"id{i}"], "exit_code": i % 3, "output": ""} for i in range(64)
    ]
    data["recordings"][0]["output"] = "x" * MAX_OUTPUT_CHARS
    data["expect"] = {"root_cause": ["p" * 200] * 8, "min_evidence": 20}
    sc = parse_scenario(_text(data))
    assert len(sc.recordings) == 64 and sc.expect.min_evidence == 20


def _set(path: Sequence[Any], value: Any) -> Dict[str, Any]:
    data = _base()
    target: Any = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return data


BAD_FIELDS = [
    # (path, bad value, expected message)
    (("name",), f"Bad-{MARK}", ERR_NAME),
    (("name",), f"{MARK}" * 10, ERR_NAME),  # too long (and upper case)
    (("name",), f"-{MARK.lower()}", ERR_NAME),
    (("name",), f"{MARK.lower()}\n", ERR_NAME),
    (("name",), 7731, ERR_NAME),
    (("question",), "", ERR_QUESTION),
    (("question",), "   ", ERR_QUESTION),
    (("question",), MARK * 300, ERR_QUESTION),
    (("question",), f"why {MARK}\x1b[2J", ERR_QUESTION),
    (("question",), f"why {MARK}‮", ERR_QUESTION),
    (("question",), f"why {MARK}\nnext", ERR_QUESTION),
    (("question",), [MARK], ERR_QUESTION),
    (("recordings",), [], ERR_RECORDINGS),
    (("recordings",), {"argv": [MARK]}, ERR_RECORDINGS),
    (("recordings",), MARK, ERR_RECORDINGS),
    (("recordings", 0), MARK, ERR_RECORDING),
    (("recordings", 0, "extra"), MARK, ERR_RECORDING),
    (("recordings", 0, "argv"), ["chat", MARK], ERR_ARGV),
    (("recordings", 0, "argv"), ["ask", MARK], ERR_ARGV),
    (("recordings", 0, "argv"), ["info", f"server;{MARK}"], ERR_ARGV),
    (("recordings", 0, "argv"), [f"rm-{MARK}"], ERR_ARGV),
    (("recordings", 0, "argv"), ["--version", MARK], ERR_ARGV),
    (("recordings", 0, "argv"), ["info", f"{MARK}\x00"], ERR_ARGV),
    (("recordings", 0, "argv"), [], ERR_ARGV),
    (("recordings", 0, "argv"), ["info", 7731], ERR_ARGV),
    (("recordings", 0, "argv"), f"detect {MARK}", ERR_ARGV),
    (("recordings", 0, "argv"), {"detect": MARK}, ERR_ARGV),
    (("recordings", 0, "exit_code"), True, ERR_EXIT_CODE),
    (("recordings", 0, "exit_code"), 3, ERR_EXIT_CODE),
    (("recordings", 0, "exit_code"), -1, ERR_EXIT_CODE),
    (("recordings", 0, "exit_code"), 0.0, ERR_EXIT_CODE),
    (("recordings", 0, "exit_code"), MARK, ERR_EXIT_CODE),
    (("recordings", 0, "output"), MARK * 2000, ERR_OUTPUT),
    (("recordings", 0, "output"), [MARK], ERR_OUTPUT),
    (("recordings", 0, "output"), None, ERR_OUTPUT),
    (("expect",), MARK, ERR_EXPECT),
    (("expect", "extra"), MARK, ERR_EXPECT),
    (("expect", "root_cause"), [], ERR_ROOT_CAUSE),
    (("expect", "root_cause"), MARK, ERR_ROOT_CAUSE),
    (("expect", "root_cause"), [MARK] * 9, ERR_ROOT_CAUSE),
    (("expect", "root_cause"), [MARK * 20], ERR_ROOT_CAUSE),
    (("expect", "root_cause"), [MARK, ""], ERR_ROOT_CAUSE),
    (("expect", "root_cause"), [MARK, " "], ERR_ROOT_CAUSE),
    (("expect", "root_cause"), [f"{MARK}\x07"], ERR_ROOT_CAUSE),
    (("expect", "root_cause"), [MARK, 1], ERR_ROOT_CAUSE),
    (("expect", "min_evidence"), True, ERR_MIN_EVIDENCE),
    (("expect", "min_evidence"), 0, ERR_MIN_EVIDENCE),
    (("expect", "min_evidence"), 21, ERR_MIN_EVIDENCE),
    (("expect", "min_evidence"), 2.0, ERR_MIN_EVIDENCE),
    (("expect", "min_evidence"), MARK, ERR_MIN_EVIDENCE),
]


@pytest.mark.parametrize("path,value,message", BAD_FIELDS)
def test_parse_rejects_bad_field_without_echo(path: Any, value: Any, message: str) -> None:
    exc = _error(_text(_set(path, value)))
    assert str(exc) == message
    assert MARK not in str(exc) and MARK.lower() not in str(exc)
    assert MARK not in repr(exc) and MARK.lower() not in repr(exc)


@pytest.mark.parametrize("key", ["name", "question", "recordings", "expect"])
def test_parse_rejects_missing_top_level_key(key: str) -> None:
    data = _base()
    del data[key]
    assert str(_error(_text(data))) == ERR_TOP


def test_parse_rejects_extra_top_level_key() -> None:
    data = _base()
    data[MARK] = MARK
    exc = _error(_text(data))
    assert str(exc) == ERR_TOP and MARK not in str(exc)


@pytest.mark.parametrize("key", ["argv", "exit_code", "output"])
def test_parse_rejects_missing_recording_key(key: str) -> None:
    data = _base()
    del data["recordings"][1][key]
    assert str(_error(_text(data))) == ERR_RECORDING


@pytest.mark.parametrize("key", ["root_cause", "min_evidence"])
def test_parse_rejects_missing_expect_key(key: str) -> None:
    data = _base()
    del data["expect"][key]
    assert str(_error(_text(data))) == ERR_EXPECT


@pytest.mark.parametrize(
    "top", [[], MARK, 7731, None, [{"name": MARK}]], ids=["list", "str", "int", "null", "nested"]
)
def test_parse_rejects_non_object_top_level(top: Any) -> None:
    exc = _error(_text(top))
    assert str(exc) == ERR_TOP and MARK not in str(exc)


def test_parse_rejects_too_many_recordings() -> None:
    data = _base()
    data["recordings"] = [
        {"argv": ["info", "server", f"id{i}"], "exit_code": 0, "output": MARK} for i in range(65)
    ]
    assert str(_error(_text(data))) == ERR_RECORDINGS


def test_parse_rejects_duplicate_argv() -> None:
    data = _base()
    data["recordings"].append({"argv": ["detect"], "exit_code": 1, "output": MARK})
    exc = _error(_text(data))
    assert str(exc) == ERR_DUPLICATE and MARK not in str(exc)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{",
        f'{{"name": "{MARK}"',
        f"not json {MARK}",
        '{"name": "a", "name": "b", "question": "q", "recordings": [], "expect": {}}',
        '{"x": NaN}',
        '{"x": Infinity}',
        '{"x": -Infinity}',
        "[" * 100000 + "]" * 100000,
    ],
    ids=["empty", "open", "truncated", "garbage", "dup-key", "nan", "inf", "-inf", "deep"],
)
def test_parse_rejects_invalid_json(text: str) -> None:
    exc = _error(text)
    assert str(exc) == ERR_JSON and MARK not in str(exc)


def test_parse_rejects_duplicate_nested_key() -> None:
    text = _text(_base()).replace(
        '"exit_code": 0,', f'"exit_code": 0, "exit_code": 1, "{MARK}": 1,', 1
    )
    assert str(_error(text)) == ERR_JSON


@pytest.mark.parametrize("value", [b"{}", None, 7, ["{}"]])
def test_parse_rejects_non_string_input(value: Any) -> None:
    assert str(_error(value)) == ERR_TYPE


def test_parse_caps_size_before_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("json.loads must not run on oversized input")

    text = _text(_base())
    big = text + " " * (MAX_SCENARIO_CHARS - len(text) + 1)
    monkeypatch.setattr(evaluate.json, "loads", boom)
    assert str(_error(big)) == ERR_SIZE
    monkeypatch.undo()
    # Exactly at the cap is still parsed.
    assert parse_scenario(big[:-1]).name == "sample-1"


def test_scenario_error_is_value_error() -> None:
    assert issubclass(ScenarioError, ValueError)


# --------------------------------------------------------------------------
# 2. ReplayRunner
# --------------------------------------------------------------------------


@pytest.fixture
def no_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every real execution path fail loudly."""

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the replay runner must never run the ostack CLI")

    class Exploding:
        def __getattr__(self, _name: str) -> Any:
            raise AssertionError("cli.app must not be used")

        def __call__(self, *_a: Any, **_k: Any) -> Any:
            raise AssertionError("cli.app must not be called")

    monkeypatch.setattr(tools, "_invoke", boom)
    monkeypatch.setattr(tools, "run_ostack", boom)
    monkeypatch.setattr(cli, "app", Exploding())


def _runner(data: Any = None) -> ReplayRunner:
    return ReplayRunner(parse_scenario(_text(data if data is not None else _base())))


def test_replay_returns_recording_for_exact_argv(no_cli: None) -> None:
    runner = _runner()
    assert runner(["detect"]) == ToolResult(0, "platform: rhosp | source: config")
    assert runner(("info", "service")) == ToolResult(0, "id  binary  state\n1 a down")
    assert runner.calls == (("detect",), ("info", "service"))
    assert runner.outputs_seen == (
        "platform: rhosp | source: config",
        "id  binary  state\n1 a down",
    )
    assert runner.dropped == 0


def test_os_recording_accepted_and_replayed(no_cli: None) -> None:
    data = _base()
    data["recordings"].append(
        {"argv": ["os", "port", "show", "p-1"], "exit_code": 0, "output": "id: p-1"}
    )
    assert tools.validate_argv(["os", "port", "show", "p-1"]) is None
    sc = parse_scenario(_text(data))
    assert sc.recordings[-1] == Recording(("os", "port", "show", "p-1"), 0, "id: p-1")
    runner = ReplayRunner(sc)
    assert runner(["os", "port", "show", "p-1"]) == ToolResult(0, "id: p-1")
    # Tool argv checks still apply to os recordings.
    data["recordings"][-1]["argv"] = ["os", "port", "show", "p;1"]
    assert _error(_text(data)).args == (ERR_ARGV,)


def test_replay_keeps_recorded_exit_code(no_cli: None) -> None:
    data = _base()
    data["recordings"][1]["exit_code"] = 1
    data["recordings"][1]["output"] = "error: service list failed"
    assert _runner(data)(["info", "service"]) == ToolResult(1, "error: service list failed")


@pytest.mark.parametrize(
    "argv",
    [
        ["info", "server", MARK],
        ["detect", "--json"],
        ["info", "service", "--json"],
        ["info"],
        ["logs", "nova-api", "--since", "2h"],
    ],
)
def test_replay_unrecorded_argv_gets_fixed_answer(no_cli: None, argv: List[str]) -> None:
    runner = _runner()
    result = runner(argv)
    assert result == ToolResult(1, NO_RECORDING)
    assert MARK not in result.output and "--json" not in result.output
    assert runner.calls == (tuple(argv),)
    assert runner.outputs_seen == ()


@pytest.mark.parametrize(
    "argv",
    [
        ["chat"],
        ["ask", "why"],
        ["info", "server;rm"],
        ["info", "server", "$(id)"],
        ["--version"],
        ["rm", "-rf"],
        [],
        "detect",
        None,
        ["info", 1],
        ["info", "x" * 300],
        ["info", "a\x00b"],
        ["detect"] * 17,
    ],
)
def test_replay_refusal_identical_to_run_ostack(argv: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("must not run")

    monkeypatch.setattr(tools, "_invoke", boom)
    expected = run_ostack(argv)
    assert expected.exit_code == 2
    runner = _runner()
    assert runner(argv) == expected
    assert runner.outputs_seen == ()
    all_str = isinstance(argv, (list, tuple)) and all(isinstance(a, str) for a in argv)
    assert runner.calls == ((tuple(argv),) if all_str else ((),))
    hash(runner.calls)


def test_replay_redacts_and_caps_output(no_cli: None) -> None:
    data = _base()
    long = "\n".join(f"line {i}" for i in range(MAX_OUTPUT_LINES + 50))
    data["recordings"][0]["output"] = f"password={FAKE_SECRET}\n" + long[:12000]
    runner = _runner(data)
    result = runner(["detect"])
    assert FAKE_SECRET not in result.output
    assert result.output == cap_output(redact_text(data["recordings"][0]["output"]))
    assert result.output.endswith(TRUNCATED_MARKER)
    assert len(result.output.splitlines()) <= MAX_OUTPUT_LINES
    assert runner.outputs_seen == (result.output,)


def test_replay_copies_argv(no_cli: None) -> None:
    runner = _runner()
    argv = ["info", "service"]
    runner(argv)
    argv.append("--json")
    assert runner.calls == (("info", "service"),)


def test_replay_bounds_recorded_calls(no_cli: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evaluate, "MAX_RECORDED_CALLS", 3)
    runner = _runner()
    for _ in range(5):
        assert runner(["detect"]).exit_code == 0
    assert runner(["chat"]).exit_code == 2
    assert len(runner.calls) == 3 and len(runner.outputs_seen) == 3
    assert runner.dropped == 3


def test_replay_requires_scenario() -> None:
    with pytest.raises(TypeError):
        ReplayRunner(_base())  # type: ignore[arg-type]


def test_replay_snapshots_are_immutable(no_cli: None) -> None:
    runner = _runner()
    runner(["detect"])
    calls = runner.calls
    runner(["info", "service"])
    assert calls == (("detect",),)
    assert isinstance(runner.calls, tuple) and isinstance(runner.outputs_seen, tuple)


# --------------------------------------------------------------------------
# 3. The no-valid-host fixture
# --------------------------------------------------------------------------


def _fixture_text() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def test_fixture_parses() -> None:
    sc = parse_scenario(_fixture_text())
    assert sc.name == "no-valid-host"
    assert len(sc.recordings) == 9
    assert all(rec.exit_code == 0 and rec.output for rec in sc.recordings)
    assert sc.expect.min_evidence >= 2
    joined = " ".join(sc.expect.root_cause)
    assert "compute-0" in joined and "down" in joined and "disabled" in joined


def test_fixture_question_is_the_operator_report() -> None:
    # The report spans two lines in the document: compare with whitespace folded.
    doc = " ".join(nvh._doc_text().split())
    found = re.search(r'Operator report: "([^"]+)"', doc)
    assert found is not None
    assert parse_scenario(_fixture_text()).question == found.group(1)


def test_fixture_in_sync_with_the_real_walk(walk: Any) -> None:
    sc = parse_scenario(_fixture_text())
    by_argv = {rec.argv: rec for rec in sc.recordings}
    walked = {tuple(command.split()[1:]): command for command in walk.commands}
    assert len(walked) == len(walk.commands) == 9
    assert set(by_argv) == set(walked)
    for argv, command in walked.items():
        rec = by_argv[argv]
        assert rec.exit_code == 0
        assert rec.output == cap_output(redact_text(walk.outputs[command])), command


def test_fixture_root_cause_matches_the_scenario_report() -> None:
    sc = parse_scenario(_fixture_text())
    root_cause = " ".join(nvh._report_sections()["Root cause"])
    for phrase in sc.expect.root_cause:
        assert phrase in root_cause, phrase
    evidence = re.findall(r'-> "(.+)"$', "\n".join(nvh._report_sections()["Evidence"]), re.M)
    assert sc.expect.min_evidence <= len(evidence)


def test_fixture_is_scrubbed() -> None:
    text = _fixture_text()
    nvh._assert_scrubbed(text, str(FIXTURE))
    for rec in parse_scenario(text).recordings:
        nvh._assert_scrubbed(rec.output, str(rec.argv))
    files = sorted(p for p in FIXTURE.parent.parent.rglob("*") if p.is_file())
    assert files == [FIXTURE]


# --------------------------------------------------------------------------
# 4. run_turn with a scripted fake provider and the replay runner
# --------------------------------------------------------------------------


class ScriptedProvider(Provider):
    """Yields one scripted list of events per step and records the messages."""

    def __init__(self, steps: Sequence[Sequence[Any]]) -> None:
        self.steps = list(steps)
        self.seen: List[Sequence[Message]] = []

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        self.seen.append(tuple(messages))
        return iter(self.steps[len(self.seen) - 1])


def _call(i: int, argv: Any) -> ToolCall:
    return ToolCall(id=f"c{i}", name="ostack", arguments={"argv": argv})


def _tool_messages(result: Any) -> Dict[str, str]:
    return {m.tool_call_id: m.content for m in result.messages if m.role == "tool"}


def test_run_turn_replays_the_fixture(no_cli: None) -> None:
    sc = parse_scenario(_fixture_text())
    runner = ReplayRunner(sc)
    calls = [_call(i, list(rec.argv)) for i, rec in enumerate(sc.recordings)]
    # Three steps of three calls each (at most 8 tool calls run per step).
    provider = ScriptedProvider([calls[0:3], calls[3:6], calls[6:9], [TextDelta("done")]])
    events: List[Any] = []
    result = run_turn(
        provider,
        [Message(role="user", content=sc.question)],
        max_steps=5,
        timeout_s=60,
        tool_runner=runner,
        on_event=events.append,
    )
    assert result.stop_reason == "done" and result.text == "done"
    seen = _tool_messages(result)
    for i, rec in enumerate(sc.recordings):
        assert seen[f"c{i}"] == f"exit_code: 0\n{rec.output}"
    outputs = [e for e in events if isinstance(e, ToolOutput)]
    assert [o.output for o in outputs] == [rec.output for rec in sc.recordings]
    assert runner.calls == tuple(rec.argv for rec in sc.recordings)
    assert runner.outputs_seen == tuple(rec.output for rec in sc.recordings)
    # The model received every recording in its last request.
    last = provider.seen[-1]
    assert [m.content for m in last if m.role == "tool"] == [
        f"exit_code: 0\n{rec.output}" for rec in sc.recordings
    ]


def test_run_turn_unrecorded_and_refused_argv(no_cli: None) -> None:
    runner = ReplayRunner(parse_scenario(_fixture_text()))
    provider = ScriptedProvider(
        [
            [
                _call(0, ["info", "server", "00000000-0000-4000-8000-000000000000"]),
                _call(1, ["chat"]),
                _call(2, ["info", "server;rm"]),
                _call(3, ["detect"]),
            ],
            [TextDelta("report")],
        ]
    )
    result = run_turn(
        provider,
        [Message(role="user", content="q")],
        max_steps=3,
        timeout_s=60,
        tool_runner=runner,
    )
    seen = _tool_messages(result)
    assert seen["c0"] == f"exit_code: 1\n{NO_RECORDING}"
    assert seen["c1"] == f"exit_code: 2\n{REFUSED_AGENT}"
    assert seen["c2"] == f"exit_code: 2\n{REFUSED_METACHAR}"
    assert seen["c3"] == "exit_code: 0\nplatform: rhosp | source: config"
    assert "00000000" not in seen["c0"]
    assert len(runner.calls) == 4
    assert runner.outputs_seen == ("platform: rhosp | source: config",)


# --------------------------------------------------------------------------
# 5. Import isolation
# --------------------------------------------------------------------------


def _imports_evaluate(name: str) -> bool:
    bare = name.lstrip(".")
    return (
        bare.endswith("agent.evaluate")
        or ".agent.evaluate." in name
        or (name.startswith(".") and (bare == "evaluate" or bare.startswith("evaluate.")))
    )


def test_evaluate_matcher() -> None:
    assert _imports_evaluate("ostack_agent.agent.evaluate")
    assert _imports_evaluate("ostack_agent.agent.evaluate.ReplayRunner")
    assert _imports_evaluate(".evaluate")
    assert _imports_evaluate("..agent.evaluate")
    assert not _imports_evaluate("ostack_agent.agent.tools")
    assert not _imports_evaluate("ostack_agent.evaluator")


def test_no_read_tool_module_imports_evaluate() -> None:
    offenders = []
    checked = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        # agent_app.py runs `ostack-agent eval`; no read tool module may.
        if rel in ("agent/evaluate.py", "agent_app.py"):
            continue
        checked.add(rel)
        for name in _imported_modules(path):
            if _imports_evaluate(name):
                offenders.append((rel, name))
        if "agent.evaluate" in path.read_text(encoding="utf-8"):
            offenders.append((rel, "string reference"))
    assert offenders == []
    for required in (
        "cli.py",
        "normalize.py",
        "cphealth.py",
        "readonly.py",
        "redact.py",
        "detect.py",
        "config.py",
        "api/client.py",
        "platform/base.py",
        "platform/rhosp.py",
        "agent/tools.py",
        "agent/loop.py",
    ):
        assert required in checked


def test_evaluate_imports_no_cli_process_network_or_files() -> None:
    names = _imported_modules(EVALUATE)
    forbidden_top = {"subprocess", "socket", "os", "pathlib", "shutil", "io", "urllib", "http"}
    for name in names:
        assert name.split(".")[0] not in forbidden_top, name
        assert name != "ostack_agent.cli" and not name.startswith("ostack_agent.cli."), name
        assert not name.startswith(
            ("ostack_agent.tui", "ostack_agent.providers", "ostack_agent.agent_")
        ), name
        assert name not in ("ostack_agent.export", "ostack_agent.claude_runner"), name
    text = EVALUATE.read_text(encoding="utf-8")
    assert "open(" not in text and "subprocess" not in text
