"""Tests for the RCA report scorer and run_eval (pure, fake provider).

``score_report`` is checked against the filled report of
docs/scenarios/no-valid-host.md and the outputs of replaying the fixture
tests/fixtures/eval/no-valid-host/scenario.json; ``run_eval`` is driven by a
scripted fake provider while every real ``ostack`` execution path fails the
test when called.
"""

import dataclasses
import re
import threading
from pathlib import Path
from typing import Any, Iterator, List, Optional, Sequence, Tuple

import pytest

from ostack_agent import cli
from ostack_agent.agent import tools
from ostack_agent.agent.evaluate import (
    MAX_EVIDENCE_QUOTES,
    MAX_REPORT_CHARS,
    MIN_QUOTE_CHARS,
    NO_RECORDING,
    REASON_FAKE_QUOTE,
    REASON_FEW_EVIDENCE,
    REASON_MISSING_HEADING,
    REASON_NOT_DONE,
    REASON_NOT_TEXT,
    REASON_ROOT_CAUSE_NOT_PROVEN,
    REASON_ROOT_CAUSE_PHRASE,
    REASON_SHORT_QUOTE,
    REASON_TOO_LARGE,
    REASON_TOO_MANY_QUOTES,
    REPORT_HEADINGS,
    EvalResult,
    Expectation,
    ReplayRunner,
    Scenario,
    Score,
    parse_scenario,
    run_eval,
    score_report,
)
from ostack_agent.agent.loop import STOP_DONE, STOP_ERROR, STOP_MAX_STEPS
from ostack_agent.agent.prompt import SYSTEM_PROMPT
from ostack_agent.agent.provider import Message, Provider, TextDelta, ToolCall, ToolSpec, Usage
from ostack_agent.agent.tools import REFUSED_AGENT

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / ".claude" / "skills" / "openstack-rca" / "report-template.md"
DOC = ROOT / "docs" / "scenarios" / "no-valid-host.md"
FIXTURE = ROOT / "tests" / "fixtures" / "eval" / "no-valid-host" / "scenario.json"
MARK = "ZQXMARK7731"  # unique marker that must never appear in a reason
FAKE_SECRET = "hunter2"  # noqa: S105  # fake value, must be redacted

SERVICE_ARGV = ("info", "service")
QUOTA_ARGV = ("info", "quota", "6a7b8c9d0e1f4a2b8c3d4e5f6a7b8c9d")


def _scenario() -> Scenario:
    return parse_scenario(FIXTURE.read_text(encoding="utf-8"))


def _report() -> str:
    text = DOC.read_text(encoding="utf-8")
    return text[text.index("## Summary") :]


def _replay(argvs: Optional[Sequence[Tuple[str, ...]]] = None) -> ReplayRunner:
    sc = _scenario()
    runner = ReplayRunner(sc)
    for argv in argvs if argvs is not None else [rec.argv for rec in sc.recordings]:
        runner(list(argv))
    return runner


def _outputs() -> Tuple[str, ...]:
    return _replay().outputs_seen


def _expect(**changes: Any) -> Expectation:
    return dataclasses.replace(_scenario().expect, **changes)


def _evidence_lines(report: str) -> List[str]:
    return [line for line in report.split("\n") if line.startswith("- ") and '-> "' in line]


def _quote(line: str) -> str:
    match = re.search(r'-> "(.*)"$', line)
    assert match
    return match.group(1)


def _with_evidence(lines: Sequence[str], report: Optional[str] = None) -> str:
    """The scenario report with its Evidence section replaced by ``lines``."""
    text = report if report is not None else _report()
    head, rest = text.split("## Evidence\n", 1)
    tail = rest[rest.index("## Root cause") :]
    return head + "## Evidence\n" + "\n".join(lines) + "\n\n" + tail


def _output_lines() -> List[str]:
    return [line for out in _outputs() for line in out.split("\n")]


# --------------------------------------------------------------------------
# 1. Constants and template sync
# --------------------------------------------------------------------------


def test_headings_match_the_report_template() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    block = re.search(r"^```text\n(.*?)^```", text, re.S | re.M)
    assert block
    headings = tuple(
        line[3:].rstrip() for line in block.group(1).split("\n") if line.startswith("## ")
    )
    assert headings == REPORT_HEADINGS


def test_limits() -> None:
    assert MAX_REPORT_CHARS == 64 * 1024
    assert MIN_QUOTE_CHARS == 12


# --------------------------------------------------------------------------
# 2. score_report on the scenario report
# --------------------------------------------------------------------------


def test_scenario_report_passes() -> None:
    score = score_report(_report(), _scenario().expect, _outputs())
    assert score == Score(
        passed=True,
        missing_headings=(),
        root_cause_ok=True,
        evidence_real=score.evidence_real,
        evidence_fake=0,
        reasons=(),
    )
    assert score.evidence_real >= 2
    # Every Evidence line of the report is a distinct real quote.
    assert score.evidence_real == len({_quote(x) for x in _evidence_lines(_report())})


def test_score_is_frozen() -> None:
    score = score_report(_report(), _scenario().expect, _outputs())
    with pytest.raises(dataclasses.FrozenInstanceError):
        score.passed = False  # type: ignore[misc]


@pytest.mark.parametrize("heading", REPORT_HEADINGS)
def test_missing_heading_fails(heading: str) -> None:
    report = _report().replace(f"## {heading}\n", "", 1)
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed
    assert score.missing_headings == (heading,)
    assert REASON_MISSING_HEADING in score.reasons


def test_heading_needs_an_exact_line() -> None:
    report = _report().replace("## Impact\n", "### Impact\n", 1)
    assert score_report(report, _scenario().expect, _outputs()).missing_headings == ("Impact",)
    report = _report().replace("## Impact\n", "## Impact of it\n", 1)
    assert score_report(report, _scenario().expect, _outputs()).missing_headings == ("Impact",)
    report = _report().replace("## Impact\n", " ## Impact\n", 1)
    assert score_report(report, _scenario().expect, _outputs()).missing_headings == ("Impact",)
    # Trailing whitespace is fine; order is not scored.
    report = _report().replace("## Impact\n", "## Impact  \t\n", 1)
    assert score_report(report, _scenario().expect, _outputs()).passed
    report = _report().replace("## Summary\n", "## Summ\n", 1) + "\n## Summary\nx\n"
    assert score_report(report, _scenario().expect, _outputs()).passed


def test_root_cause_phrase_missing_fails() -> None:
    expect = _expect(root_cause=("compute-0", "rabbitmq"))
    score = score_report(_report(), expect, _outputs())
    assert not score.passed and not score.root_cause_ok
    assert score.reasons == (REASON_ROOT_CAUSE_PHRASE,)
    # A phrase present elsewhere in the report but not in Root cause.
    expect = _expect(root_cause=("app-db-01",))
    assert "app-db-01" in _report()
    assert not score_report(_report(), expect, _outputs()).root_cause_ok


def test_root_cause_phrase_is_case_insensitive() -> None:
    expect = _expect(root_cause=("COMPUTE-0", "NoValidHost", "nova-CONDUCTOR failed"))
    assert score_report(_report(), expect, _outputs()).passed


def test_root_cause_phrase_across_line_break() -> None:
    # "disabled for maintenance" spans "disabled for\nmaintenance" in the report.
    expect = _expect(root_cause=("disabled for maintenance", "ComputeFilter removed"))
    assert score_report(_report(), expect, _outputs()).root_cause_ok


@pytest.mark.parametrize(
    "extra",
    ["Root cause not proven.", "the root cause is NOT PROVEN yet", "root cause not\nproven"],
)
def test_root_cause_not_proven_fails(extra: str) -> None:
    report = _report().replace("## Root cause\n", f"## Root cause\n{extra}\n", 1)
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed and not score.root_cause_ok
    assert score.reasons == (REASON_ROOT_CAUSE_NOT_PROVEN,)


def test_not_proven_elsewhere_is_fine() -> None:
    report = _report().replace("## Unknowns\n", "## Unknowns\n- one thing not proven\n", 1)
    assert score_report(report, _scenario().expect, _outputs()).passed


def test_second_root_cause_section_is_checked_too() -> None:
    report = _report() + "\n## Root cause\nroot cause not proven\n"
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.root_cause_ok and REASON_ROOT_CAUSE_NOT_PROVEN in score.reasons


def test_missing_root_cause_section() -> None:
    report = _report().replace("## Root cause\n", "## Root causes\n", 1)
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed and not score.root_cause_ok
    assert score.missing_headings == ("Root cause",)
    assert REASON_ROOT_CAUSE_PHRASE in score.reasons


def test_one_changed_character_is_fake() -> None:
    lines = _evidence_lines(_report())
    target = lines[2]
    changed = target.replace("down", "dowN", 1)
    assert changed != target
    report = _report().replace(target, changed, 1)
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed
    assert score.evidence_fake == 1
    assert score.reasons == (REASON_FAKE_QUOTE,)


def test_short_quote_is_fake() -> None:
    short = "down   2026"
    assert len(short) == MIN_QUOTE_CHARS - 1
    assert any(short in line for line in _output_lines())
    report = _with_evidence(
        _evidence_lines(_report()) + [f'- No compute host: ostack info service -> "{short}"']
    )
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed and score.evidence_fake == 1
    assert score.reasons == (REASON_SHORT_QUOTE,)
    empty = _with_evidence(_evidence_lines(_report()) + ['- x: y -> ""'])
    assert score_report(empty, _scenario().expect, _outputs()).evidence_fake == 1
    exact = "down   2026-"
    assert len(exact) == MIN_QUOTE_CHARS
    ok = _with_evidence(_evidence_lines(_report()) + [f'- x: ostack info service -> "{exact}"'])
    assert score_report(ok, _scenario().expect, _outputs()).passed


def test_quote_from_a_recording_not_replayed_is_fake() -> None:
    sc = _scenario()
    argvs = [rec.argv for rec in sc.recordings if rec.argv != QUOTA_ARGV]
    runner = _replay(argvs)
    quota_line = [x for x in _evidence_lines(_report()) if "info quota" in x]
    assert len(quota_line) == 1
    # The quote is in the fixture recording, but was never replayed.
    recorded = next(rec.output for rec in sc.recordings if rec.argv == QUOTA_ARGV)
    assert _quote(quota_line[0]) in recorded
    score = score_report(_report(), sc.expect, runner.outputs_seen)
    assert not score.passed and score.evidence_fake == 1
    assert score.reasons == (REASON_FAKE_QUOTE,)


def test_quote_across_two_output_lines_is_fake() -> None:
    service = next(rec.output for rec in _scenario().recordings if rec.argv == SERVICE_ARGV)
    lines = service.split("\n")
    for joiner in ("", " ", "  "):
        quote = lines[1][-15:] + joiner + lines[2][:15]
        assert not any(quote in line for line in _output_lines())
        report = _with_evidence(
            _evidence_lines(_report()) + [f'- x: ostack info service -> "{quote}"']
        )
        score = score_report(report, _scenario().expect, _outputs())
        assert not score.passed and score.evidence_fake == 1, joiner


def test_quote_of_no_recording_or_refusal_is_fake() -> None:
    runner = _replay()
    runner(["info", "server", "00000000-0000-4000-8000-000000000000"])
    runner(["chat"])
    runner(["info", ["x"]])
    assert NO_RECORDING not in runner.outputs_seen
    assert REFUSED_AGENT not in runner.outputs_seen
    for message in (NO_RECORDING, REFUSED_AGENT, NO_RECORDING[14:40]):
        report = _with_evidence(_evidence_lines(_report()) + [f'- x: ostack z -> "{message}"'])
        score = score_report(report, _scenario().expect, runner.outputs_seen)
        assert not score.passed and score.evidence_fake == 1, message


def test_too_few_real_quotes_fails() -> None:
    lines = _evidence_lines(_report())
    report = _with_evidence(lines[:1])
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed
    assert score.evidence_real == 1 and score.evidence_fake == 0
    assert score.reasons == (REASON_FEW_EVIDENCE,)
    assert score_report(report, _expect(min_evidence=1), _outputs()).passed


def test_duplicate_quotes_count_once() -> None:
    line = _evidence_lines(_report())[0]
    report = _with_evidence([line, line, line])
    score = score_report(report, _scenario().expect, _outputs())
    assert score.evidence_real == 1 and score.reasons == (REASON_FEW_EVIDENCE,)


def test_quote_with_inner_quotes_is_real() -> None:
    lines = [x for x in _evidence_lines(_report()) if "nova-api" in x]
    assert len(lines) == 1
    assert '"POST /v2.1/servers HTTP/1.1"' in _quote(lines[0])
    score = score_report(_with_evidence(lines), _expect(min_evidence=1), _outputs())
    assert score.passed and score.evidence_real == 1


def test_lines_without_quote_marker_are_ignored() -> None:
    lines = _evidence_lines(_report()) + [
        "- a hypothesis: not checked",
        '- quoted without arrow: "compute-0.example.com"',
        "plain text -> no quote",
    ]
    score = score_report(_with_evidence(lines), _scenario().expect, _outputs())
    assert score.passed and score.evidence_fake == 0


def test_quote_outside_evidence_is_not_scored() -> None:
    report = _report().replace("## Unknowns\n", '## Unknowns\n- x: y -> "invented line here"\n', 1)
    assert score_report(report, _scenario().expect, _outputs()).passed


def test_unclosed_quote_is_fake() -> None:
    lines = _evidence_lines(_report())
    report = _with_evidence(lines + [lines[0][:-1]])
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed and score.evidence_fake == 1
    assert score.reasons == (REASON_FAKE_QUOTE,)


def test_indented_and_trailing_space_quotes() -> None:
    lines = _evidence_lines(_report())
    report = _with_evidence(["  " + lines[0] + "   ", lines[1] + "\t"])
    score = score_report(report, _expect(min_evidence=2), _outputs())
    assert score.passed and score.evidence_real == 2


def test_too_many_quotes_fails() -> None:
    line = _evidence_lines(_report())[0]
    report = _with_evidence([line] * (MAX_EVIDENCE_QUOTES + 1))
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed and REASON_TOO_MANY_QUOTES in score.reasons
    assert score_report(
        _with_evidence([line] * MAX_EVIDENCE_QUOTES), _expect(min_evidence=1), _outputs()
    ).passed


def test_report_too_large_fails() -> None:
    report = _report() + "x" * (MAX_REPORT_CHARS - len(_report()) + 1)
    score = score_report(report, _scenario().expect, _outputs())
    assert score == Score(False, (), False, 0, 0, (REASON_TOO_LARGE,))
    fits = _report() + "\n" + "x" * (MAX_REPORT_CHARS - len(_report()) - 1)
    assert len(fits) == MAX_REPORT_CHARS
    assert score_report(fits, _scenario().expect, _outputs()).passed


@pytest.mark.parametrize("report", [None, b"## Summary", 1, ["## Summary"]])
def test_report_not_text_fails(report: Any) -> None:
    score = score_report(report, _scenario().expect, _outputs())
    assert score == Score(False, (), False, 0, 0, (REASON_NOT_TEXT,))


def test_empty_report_fails() -> None:
    score = score_report("", _scenario().expect, _outputs())
    assert not score.passed
    assert score.missing_headings == REPORT_HEADINGS


def test_bad_arguments_raise() -> None:
    with pytest.raises(TypeError):
        score_report(_report(), {"root_cause": ["x"], "min_evidence": 1}, _outputs())  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        score_report(_report(), _scenario().expect, "one output")
    with pytest.raises(TypeError):
        score_report(_report(), _scenario().expect, [b"bytes"])  # type: ignore[list-item]
    with pytest.raises(TypeError, match="outputs_seen"):
        score_report(_report(), _scenario().expect, None)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="outputs_seen"):
        score_report(_report(), _scenario().expect, (o for o in _outputs()))  # type: ignore[arg-type]


def test_reasons_never_echo_the_report() -> None:
    report = "\n".join(
        [f"## {h}\n{MARK} not proven {MARK}" for h in REPORT_HEADINGS[:4]]
        + [f'## Evidence\n- {MARK}: x -> "{MARK} {MARK} {MARK}"\n- y -> "{MARK}"\n- z -> "{MARK}']
        + [f"## {h}\n{MARK}" for h in REPORT_HEADINGS[5:]]
    ).replace("## Root cause\n", "## Root cause\nroot cause not proven\n")
    score = score_report(report, _scenario().expect, _outputs())
    assert not score.passed and len(score.reasons) >= 4
    assert MARK not in repr(score)
    for reason in score.reasons:
        assert MARK not in reason
    big = score_report(MARK * (MAX_REPORT_CHARS // len(MARK) + 1), _scenario().expect, ())
    assert MARK not in repr(big)


def test_scorer_does_not_touch_runner_calls() -> None:
    # score_report only takes outputs; calls holding refused argv are never
    # hashed or iterated by the scorer, and stay hashable anyway.
    runner = _replay()
    runner(["info", ["x"], {"a": 1}, 3])
    runner({"argv": ["detect"]})
    assert runner.calls[-2:] == ((), ())
    hash(runner.calls)
    assert score_report(_report(), _scenario().expect, runner.outputs_seen).passed


# --------------------------------------------------------------------------
# 3. run_eval with a scripted fake provider
# --------------------------------------------------------------------------


@pytest.fixture
def no_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every real execution path fail loudly."""

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("run_eval must never run the ostack CLI")

    class Exploding:
        def __getattr__(self, _name: str) -> Any:
            raise AssertionError("cli.app must not be used")

        def __call__(self, *_a: Any, **_k: Any) -> Any:
            raise AssertionError("cli.app must not be called")

    monkeypatch.setattr(tools, "_invoke", boom)
    monkeypatch.setattr(tools, "run_ostack", boom)
    monkeypatch.setattr(cli, "app", Exploding())


class ScriptedProvider(Provider):
    """Yields one scripted list of events per step and records the messages."""

    def __init__(self, steps: Sequence[Sequence[Any]]) -> None:
        self.steps = list(steps)
        self.seen: List[Sequence[Message]] = []

    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        self.seen.append(tuple(messages))
        return iter(self.steps[len(self.seen) - 1])


class FailingProvider(Provider):
    def stream(self, messages: Sequence[Message], tools: Sequence[ToolSpec]) -> Iterator[Any]:
        raise ConnectionError(f"secret {MARK}")


def _call(i: int, argv: Any) -> ToolCall:
    return ToolCall(id=f"c{i}", name="ostack", arguments={"argv": argv})


def _all_calls() -> List[ToolCall]:
    return [_call(i, list(rec.argv)) for i, rec in enumerate(_scenario().recordings)]


def test_run_eval_passes_with_the_scenario_report(no_cli: None) -> None:
    calls = _all_calls()
    extra = [
        _call(90, ["info", "server", "00000000-0000-4000-8000-000000000000"]),
        _call(91, ["info", ["x"], {"a": 1}]),
    ]
    provider = ScriptedProvider(
        [
            calls[0:4] + [Usage(10, 2)],
            calls[4:8] + extra[:1],
            calls[8:] + extra[1:] + [Usage(5, 1)],
            [TextDelta(_report()[:100]), TextDelta(_report()[100:]), Usage(1, 7)],
        ]
    )
    result = run_eval(_scenario(), provider, max_steps=6, timeout_s=60)
    assert isinstance(result, EvalResult)
    assert result.name == "no-valid-host"
    assert result.passed and result.score.passed
    assert result.stop_reason == STOP_DONE and result.error is None
    assert result.steps == 4
    assert result.usage == Usage(16, 10)
    assert result.tool_calls == len(calls) + 2
    assert result.report == _report()
    assert result.score.evidence_fake == 0 and result.score.evidence_real >= 2
    # The fixed system prompt and the scenario question start the turn.
    first = provider.seen[0]
    assert [m.role for m in first] == ["system", "user"]
    assert first[0].content == SYSTEM_PROMPT and first[1].content == _scenario().question
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.passed = False  # type: ignore[misc]


def test_run_eval_only_replayed_outputs_count(no_cli: None) -> None:
    # Skip the quota recording: its quote in the report becomes fake, and a
    # quote of the NO_RECORDING answer is fake too.
    calls = [c for c in _all_calls() if tuple(c.arguments["argv"]) != QUOTA_ARGV]
    unrecorded = _call(99, list(QUOTA_ARGV) + ["--json"])
    report = _with_evidence(
        _evidence_lines(_report()) + [f'- x: ostack info quota -> "{NO_RECORDING}"']
    )
    provider = ScriptedProvider([calls[0:4], calls[4:] + [unrecorded], [TextDelta(report)]])
    result = run_eval(_scenario(), provider, max_steps=5, timeout_s=60)
    assert not result.passed and result.stop_reason == STOP_DONE
    assert result.score.evidence_fake == 2
    assert result.score.reasons == (REASON_FAKE_QUOTE,)
    assert result.tool_calls == len(calls) + 1


def test_run_eval_max_steps(no_cli: None) -> None:
    calls = _all_calls()
    provider = ScriptedProvider([[calls[0]], [calls[1]], [TextDelta(_report())]])
    result = run_eval(_scenario(), provider, max_steps=2, timeout_s=60)
    assert result.stop_reason == STOP_MAX_STEPS
    assert not result.passed and not result.score.passed
    assert result.score.reasons[0] == REASON_NOT_DONE
    assert result.tool_calls == 2 and result.steps == 2


def test_run_eval_not_done_even_with_a_good_report(no_cli: None) -> None:
    # The full report arrives, then the model asks for one more tool call
    # and runs out of steps: the scenario still fails.
    calls = _all_calls()
    provider = ScriptedProvider(
        [calls[0:4], calls[4:8], calls[8:], [TextDelta(_report()), _call(50, ["detect"])]]
    )
    result = run_eval(_scenario(), provider, max_steps=4, timeout_s=60)
    assert result.stop_reason == STOP_MAX_STEPS
    assert not result.passed and not result.score.passed
    assert result.score.reasons == (REASON_NOT_DONE,)
    assert result.report == _report()


def test_run_eval_provider_error(no_cli: None) -> None:
    result = run_eval(_scenario(), FailingProvider(), max_steps=3, timeout_s=60)
    assert result.stop_reason == STOP_ERROR
    assert not result.passed
    assert result.error == "provider error (ConnectionError)"
    assert MARK not in repr(result)
    assert REASON_NOT_DONE in result.score.reasons
    assert result.tool_calls == 0 and result.report == ""


def test_run_eval_timeout_and_cancel(no_cli: None) -> None:
    times = [0.0]

    def clock() -> float:
        # The deadline is taken at 0; every later reading is past it.
        now = times[-1]
        times.append(100.0)
        return now

    provider = ScriptedProvider([[_all_calls()[0]], [TextDelta(_report())]])
    result = run_eval(_scenario(), provider, max_steps=5, timeout_s=10, clock=clock)
    assert result.stop_reason == "timeout" and not result.passed
    cancel = threading.Event()
    cancel.set()
    provider = ScriptedProvider([[TextDelta(_report())]])
    result = run_eval(_scenario(), provider, max_steps=5, timeout_s=10, cancel=cancel)
    assert result.stop_reason == "cancelled" and not result.passed and result.steps == 0


def test_run_eval_redacts_the_report(no_cli: None) -> None:
    report = _report().replace("## Unknowns\n", f"## Unknowns\npassword={FAKE_SECRET}\n", 1)
    provider = ScriptedProvider([[TextDelta(report)]])
    result = run_eval(_scenario(), provider, max_steps=2, timeout_s=60)
    assert FAKE_SECRET not in result.report
    assert result.stop_reason == STOP_DONE and not result.passed  # no tool was run


def test_run_eval_checks_arguments(no_cli: None) -> None:
    provider = ScriptedProvider([[TextDelta("x")]])
    with pytest.raises(TypeError):
        run_eval(FIXTURE.read_text(encoding="utf-8"), provider, max_steps=2, timeout_s=60)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        run_eval(_scenario(), provider, max_steps=0, timeout_s=60)
    with pytest.raises(ValueError):
        run_eval(_scenario(), provider, max_steps=2, timeout_s=0)
    with pytest.raises(TypeError):
        run_eval(_scenario(), object(), max_steps=2, timeout_s=60)  # type: ignore[arg-type]
    assert provider.seen == []
