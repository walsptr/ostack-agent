"""Eval scenarios: a strict JSON format, a replay tool runner and a scorer.

An eval scenario is one operator question plus the recorded output of the
``ostack`` commands an agent may run to answer it, and what a good report
must conclude. :func:`parse_scenario` turns the JSON text of a scenario into
frozen dataclasses; :class:`ReplayRunner` is a tool runner for
:func:`ostack_agent.agent.loop.run_turn` that answers only from those
recordings. :func:`score_report` scores an RCA report mechanically against
the scenario expectation and the outputs actually replayed, and
:func:`run_eval` runs one scenario through ``run_turn`` and scores it.

Scenario format (every object has exactly these keys, nothing else)::

    {
      "name": "no-valid-host",
      "question": "Server app-db-01 went to ERROR ...",
      "recordings": [
        {"argv": ["detect"], "exit_code": 0, "output": "platform: rhosp | ..."},
        ...
      ],
      "expect": {"root_cause": ["compute-0", "down"], "min_evidence": 2}
    }

Security properties:

- pure module: no file, network or process access; the caller passes the
  scenario text. The text is capped at :data:`MAX_SCENARIO_CHARS` before
  ``json.loads``; duplicate keys and ``NaN``/``Infinity`` are refused.
- every :class:`ScenarioError` message is a fixed string: no value from the
  scenario text is ever echoed, and no parser exception is chained.
- recorded argv must pass :func:`ostack_agent.agent.tools.validate_argv`
  (allowlisted subcommand, no ``chat``/``ask``, no shell metacharacters).
- :class:`ReplayRunner` never runs a command: it validates argv exactly like
  :func:`ostack_agent.agent.tools.run_ostack` (same refusal), answers an
  argv that is exactly recorded with the recorded exit code and the
  redacted, capped output, and any other argv with exit code 1 and the fixed
  :data:`NO_RECORDING` message (which never echoes the argv).
"""

import json
import re
import threading
import time
import unicodedata
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ostack_agent.agent.loop import STOP_DONE, run_turn
from ostack_agent.agent.prompt import build_messages
from ostack_agent.agent.provider import Provider, Usage
from ostack_agent.agent.skills import SkillLibrary
from ostack_agent.agent.tools import (
    ERROR_EXIT,
    FORBIDDEN_CATEGORIES,
    MAX_OUTPUT_CHARS,
    USAGE_EXIT,
    ToolResult,
    cap_output,
    validate_argv,
)
from ostack_agent.redact import redact_text

MAX_SCENARIO_CHARS = 1024 * 1024
MAX_QUESTION_CHARS = 2000
MIN_RECORDINGS = 1
MAX_RECORDINGS = 64
MAX_EXIT_CODE = USAGE_EXIT
MAX_ROOT_CAUSE_PHRASES = 8
MAX_PHRASE_CHARS = 200
MAX_MIN_EVIDENCE = 20
# At most this many calls (and replayed outputs) are kept by ReplayRunner;
# later calls are still answered but not recorded (``dropped`` counts them).
MAX_RECORDED_CALLS = 256

NAME_PATTERN = r"[a-z0-9][a-z0-9-]{0,63}"

SCENARIO_KEYS = ("name", "question", "recordings", "expect")
RECORDING_KEYS = ("argv", "exit_code", "output")
EXPECT_KEYS = ("root_cause", "min_evidence")

# Fixed error messages: none of them includes any part of the scenario.
ERR_TYPE = "eval scenario: the scenario text must be a string"
ERR_SIZE = f"eval scenario: the scenario text is larger than {MAX_SCENARIO_CHARS} characters"
ERR_JSON = "eval scenario: the scenario is not valid JSON"
ERR_TOP = "eval scenario: the top level must be an object with exactly the keys " + ", ".join(
    SCENARIO_KEYS
)
ERR_NAME = "eval scenario: name must match [a-z0-9][a-z0-9-]{0,63}"
ERR_QUESTION = (
    f"eval scenario: question must be a string of 1 to {MAX_QUESTION_CHARS} characters"
    " without control characters"
)
ERR_RECORDINGS = (
    f"eval scenario: recordings must be a list of {MIN_RECORDINGS} to {MAX_RECORDINGS} objects"
)
ERR_RECORDING = "eval scenario: each recording must have exactly the keys " + ", ".join(
    RECORDING_KEYS
)
ERR_ARGV = "eval scenario: a recording argv is not an allowed ostack command"
ERR_EXIT_CODE = f"eval scenario: exit_code must be an integer from 0 to {MAX_EXIT_CODE}"
ERR_OUTPUT = f"eval scenario: output must be a string of at most {MAX_OUTPUT_CHARS} characters"
ERR_DUPLICATE = "eval scenario: two recordings have the same argv"
ERR_EXPECT = "eval scenario: expect must have exactly the keys " + ", ".join(EXPECT_KEYS)
ERR_ROOT_CAUSE = (
    f"eval scenario: expect.root_cause must be a list of 1 to {MAX_ROOT_CAUSE_PHRASES}"
    f" non-empty strings of at most {MAX_PHRASE_CHARS} characters without control characters"
)
ERR_MIN_EVIDENCE = (
    f"eval scenario: expect.min_evidence must be an integer from 1 to {MAX_MIN_EVIDENCE}"
)

# Answer of ReplayRunner for a valid argv that was not recorded.
NO_RECORDING = "ostack tool: no recorded output for this command in the eval scenario"


class ScenarioError(ValueError):
    """An invalid eval scenario; the message is always a fixed string."""


@dataclass(frozen=True)
class Recording:
    """One recorded ``ostack`` command: argv, exit code and final output."""

    argv: Tuple[str, ...]
    exit_code: int
    output: str


@dataclass(frozen=True)
class Expectation:
    """What a good report for the scenario must contain."""

    root_cause: Tuple[str, ...]
    min_evidence: int


@dataclass(frozen=True)
class Scenario:
    """One parsed eval scenario."""

    name: str
    question: str
    recordings: Tuple[Recording, ...]
    expect: Expectation


class _DuplicateKey(Exception):
    pass


def _no_duplicates(pairs: Sequence[Tuple[str, Any]]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey()
        result[key] = value
    return result


def _refuse_constant(_name: str) -> Any:
    # NaN, Infinity and -Infinity are not JSON.
    raise ValueError("constant")


def _is_int(value: Any) -> bool:
    return type(value) is int


def _has_exact_keys(value: Any, keys: Sequence[str]) -> bool:
    return isinstance(value, Mapping) and sorted(value.keys()) == sorted(keys)


def _clean_text(value: Any, max_chars: int) -> bool:
    """True for a non-blank str of at most ``max_chars`` without control chars."""
    if not isinstance(value, str) or not 1 <= len(value) <= max_chars or not value.strip():
        return False
    return not any(unicodedata.category(ch) in FORBIDDEN_CATEGORIES for ch in value)


def _load_json(text: str) -> Any:
    """``json.loads`` with a fixed error; no parser exception is chained."""
    failed = False
    data: Any = None
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_refuse_constant)
    except (ValueError, RecursionError, _DuplicateKey):
        failed = True
    if failed:
        raise ScenarioError(ERR_JSON)
    return data


def _parse_recording(value: Any) -> Recording:
    if not _has_exact_keys(value, RECORDING_KEYS):
        raise ScenarioError(ERR_RECORDING)
    argv = value["argv"]
    if not isinstance(argv, list) or validate_argv(argv) is not None:
        raise ScenarioError(ERR_ARGV)
    exit_code = value["exit_code"]
    if not _is_int(exit_code) or not 0 <= exit_code <= MAX_EXIT_CODE:
        raise ScenarioError(ERR_EXIT_CODE)
    output = value["output"]
    if not isinstance(output, str) or len(output) > MAX_OUTPUT_CHARS:
        raise ScenarioError(ERR_OUTPUT)
    return Recording(argv=tuple(argv), exit_code=exit_code, output=output)


def _parse_expect(value: Any) -> Expectation:
    if not _has_exact_keys(value, EXPECT_KEYS):
        raise ScenarioError(ERR_EXPECT)
    phrases = value["root_cause"]
    if (
        not isinstance(phrases, list)
        or not 1 <= len(phrases) <= MAX_ROOT_CAUSE_PHRASES
        or not all(_clean_text(p, MAX_PHRASE_CHARS) for p in phrases)
    ):
        raise ScenarioError(ERR_ROOT_CAUSE)
    minimum = value["min_evidence"]
    if not _is_int(minimum) or not 1 <= minimum <= MAX_MIN_EVIDENCE:
        raise ScenarioError(ERR_MIN_EVIDENCE)
    return Expectation(root_cause=tuple(phrases), min_evidence=minimum)


def parse_scenario(text: str) -> Scenario:
    """Parse and validate the JSON text of one eval scenario (pure).

    Raises :class:`ScenarioError` (fixed message) for any invalid input.
    """
    if not isinstance(text, str):
        raise ScenarioError(ERR_TYPE)
    if len(text) > MAX_SCENARIO_CHARS:
        raise ScenarioError(ERR_SIZE)
    data = _load_json(text)
    if not _has_exact_keys(data, SCENARIO_KEYS):
        raise ScenarioError(ERR_TOP)
    name = data["name"]
    if not isinstance(name, str) or re.fullmatch(NAME_PATTERN, name) is None:
        raise ScenarioError(ERR_NAME)
    question = data["question"]
    if not _clean_text(question, MAX_QUESTION_CHARS):
        raise ScenarioError(ERR_QUESTION)
    raw = data["recordings"]
    if not isinstance(raw, list) or not MIN_RECORDINGS <= len(raw) <= MAX_RECORDINGS:
        raise ScenarioError(ERR_RECORDINGS)
    recordings = tuple(_parse_recording(item) for item in raw)
    if len({rec.argv for rec in recordings}) != len(recordings):
        raise ScenarioError(ERR_DUPLICATE)
    expect = _parse_expect(data["expect"])
    return Scenario(name=name, question=question, recordings=recordings, expect=expect)


class ReplayRunner:
    """Tool runner for ``run_turn`` that replays the recordings of a scenario.

    Calling it with an argv never runs anything (see module docstring). It
    keeps, for the scorer, every call as a tuple of str (refused ones
    included; a non-list argv, or one with a non-str item, is kept as an
    empty tuple) in :attr:`calls`, and every
    replayed output (recorded commands only, never refusals or
    :data:`NO_RECORDING`) in :attr:`outputs_seen`. At most
    :data:`MAX_RECORDED_CALLS` calls are kept; :attr:`dropped` counts the
    calls that were answered but not kept.
    """

    def __init__(self, scenario: Scenario) -> None:
        if not isinstance(scenario, Scenario):
            raise TypeError("scenario must be a Scenario")
        self._recordings: Dict[Tuple[str, ...], Recording] = {
            rec.argv: rec for rec in scenario.recordings
        }
        self._lock = threading.Lock()
        self._calls: List[Tuple[str, ...]] = []
        self._outputs: List[str] = []
        self._dropped = 0

    @property
    def calls(self) -> Tuple[Tuple[str, ...], ...]:
        with self._lock:
            return tuple(self._calls)

    @property
    def outputs_seen(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(self._outputs)

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    def _note(self, args: Tuple[str, ...], output: Optional[str]) -> None:
        with self._lock:
            if len(self._calls) >= MAX_RECORDED_CALLS:
                self._dropped += 1
                return
            self._calls.append(args)
            if output is not None:
                self._outputs.append(output)

    def __call__(self, argv: Any) -> ToolResult:
        # Validate and look up one immutable copy, like run_ostack.
        args = tuple(argv) if isinstance(argv, (list, tuple)) else argv
        refused = validate_argv(args)
        if refused is not None:
            # Keep only an all-str tuple so ``calls`` stays hashable and
            # immutable (a refused argv may hold lists, dicts or ints).
            kept = args if isinstance(args, tuple) and all(isinstance(a, str) for a in args) else ()
            self._note(kept, None)
            return ToolResult(exit_code=USAGE_EXIT, output=refused)
        # validate_argv accepted ``args``: it is a tuple of str, so the dict
        # lookup below is safe (hashable, no unhashable item can raise).
        recording = self._recordings.get(args)
        if recording is None:
            self._note(args, None)
            return ToolResult(exit_code=ERROR_EXIT, output=NO_RECORDING)
        output = cap_output(redact_text(recording.output))
        self._note(args, output)
        return ToolResult(exit_code=recording.exit_code, output=output)


# --------------------------------------------------------------------------
# Scoring an RCA report (pure) and running one eval scenario
# --------------------------------------------------------------------------

# The headings of .claude/skills/openstack-rca/report-template.md, in order.
REPORT_HEADINGS = (
    "Summary",
    "Impact",
    "Timeline (UTC)",
    "Hypotheses",
    "Evidence",
    "Root cause",
    "Unknowns",
    "Operator actions (not performed by the agent)",
)
MAX_REPORT_CHARS = 64 * 1024
MIN_QUOTE_CHARS = 12
# At most this many Evidence quotes are checked; a report with more fails.
MAX_EVIDENCE_QUOTES = 256

ROOT_CAUSE_HEADING = "Root cause"
EVIDENCE_HEADING = "Evidence"
NOT_PROVEN = "not proven"
QUOTE_START = '-> "'
QUOTE_END = '"'

# Fixed failure reasons: none of them includes any part of the report.
REASON_NOT_TEXT = "report: the report is not a string"
REASON_TOO_LARGE = f"report: the report is larger than {MAX_REPORT_CHARS} characters"
REASON_MISSING_HEADING = "report: a required report heading is missing"
REASON_ROOT_CAUSE_PHRASE = "report: the Root cause section lacks an expected root cause phrase"
REASON_ROOT_CAUSE_NOT_PROVEN = "report: the Root cause section says the root cause is not proven"
REASON_SHORT_QUOTE = (
    f"report: an Evidence quote is shorter than {MIN_QUOTE_CHARS} characters (counted as fake)"
)
REASON_FAKE_QUOTE = "report: an Evidence quote is not part of one line of the replayed output"
REASON_TOO_MANY_QUOTES = f"report: the report has more than {MAX_EVIDENCE_QUOTES} Evidence quotes"
REASON_FEW_EVIDENCE = "report: fewer real Evidence quotes than expect.min_evidence"
REASON_NOT_DONE = "eval: the agent turn did not finish (stop reason is not done)"


@dataclass(frozen=True)
class Score:
    """Mechanical score of one RCA report (see :func:`score_report`)."""

    passed: bool
    missing_headings: Tuple[str, ...]
    root_cause_ok: bool
    evidence_real: int
    evidence_fake: int
    reasons: Tuple[str, ...]


@dataclass(frozen=True)
class EvalResult:
    """Outcome of :func:`run_eval`; ``report`` is the redacted answer."""

    name: str
    passed: bool
    score: Score
    stop_reason: str
    steps: int
    usage: Usage
    tool_calls: int
    error: Optional[str]
    report: str


def _sections(lines: Sequence[str], heading: str) -> List[str]:
    """Lines of every ``## <heading>`` section, up to the next ``## `` line."""
    target = "## " + heading
    found: List[str] = []
    inside = False
    for line in lines:
        if line.startswith("## "):
            inside = line.rstrip() == target
            continue
        if inside:
            found.append(line)
    return found


def _squash(text: str) -> str:
    """Lower case with every whitespace run made one space."""
    return " ".join(text.lower().split())


def _quotes(lines: Sequence[str]) -> List[Optional[str]]:
    """Evidence quotes; ``None`` for a quote line without a closing quote."""
    quotes: List[Optional[str]] = []
    for raw in lines:
        line = raw.rstrip()
        if not line.lstrip().startswith("- "):
            continue
        start = line.find(QUOTE_START)
        if start < 0:
            continue
        rest = line[start + len(QUOTE_START) :]
        quotes.append(rest[: -len(QUOTE_END)] if rest.endswith(QUOTE_END) else None)
    return quotes


def score_report(report: str, expect: Expectation, outputs_seen: Sequence[str]) -> Score:
    """Score one RCA report against a scenario expectation (pure, no I/O).

    ``outputs_seen`` are the outputs the replay actually returned during the
    run (:attr:`ReplayRunner.outputs_seen`). The report passes when every
    heading of :data:`REPORT_HEADINGS` is present as an exact ``## `` line,
    the Root cause section contains every ``expect.root_cause`` phrase
    (case-insensitive) and does not say "not proven", no Evidence quote is
    fake, and at least ``expect.min_evidence`` distinct quotes are real. A
    quote (``-> "..."`` at the end of an Evidence ``- `` line) is real when it
    has at least :data:`MIN_QUOTE_CHARS` characters and is part of one line
    of one output in ``outputs_seen``. ``reasons`` holds only fixed strings.
    """
    if not isinstance(expect, Expectation):
        raise TypeError("expect must be an Expectation")
    # A list/tuple only: a generator would be consumed by this check and then
    # silently count every real quote as fake.
    if not isinstance(outputs_seen, (list, tuple)) or not all(
        isinstance(o, str) for o in outputs_seen
    ):
        raise TypeError("outputs_seen must be a sequence of strings")
    if not isinstance(report, str) or len(report) > MAX_REPORT_CHARS:
        reason = REASON_NOT_TEXT if not isinstance(report, str) else REASON_TOO_LARGE
        return Score(False, (), False, 0, 0, (reason,))

    reasons: List[str] = []
    lines = report.split("\n")
    present = {line.rstrip() for line in lines if line.startswith("## ")}
    missing = tuple(h for h in REPORT_HEADINGS if "## " + h not in present)
    if missing:
        reasons.append(REASON_MISSING_HEADING)

    root_cause = _squash("\n".join(_sections(lines, ROOT_CAUSE_HEADING)))
    has_phrases = all(_squash(phrase) in root_cause for phrase in expect.root_cause)
    not_proven = NOT_PROVEN in root_cause
    if not has_phrases:
        reasons.append(REASON_ROOT_CAUSE_PHRASE)
    if not_proven:
        reasons.append(REASON_ROOT_CAUSE_NOT_PROVEN)
    root_cause_ok = has_phrases and not not_proven

    quotes = _quotes(_sections(lines, EVIDENCE_HEADING))
    real: Set[str] = set()
    fake = 0
    if len(quotes) > MAX_EVIDENCE_QUOTES:
        reasons.append(REASON_TOO_MANY_QUOTES)
        fake = len(quotes)
    else:
        # Quotes never contain "\n", so a substring of the joined lines is a
        # substring of exactly one line of one replayed output.
        haystack = "\n".join({line for out in set(outputs_seen) for line in out.split("\n")})
        for quote in quotes:
            if quote is not None and len(quote) < MIN_QUOTE_CHARS:
                if REASON_SHORT_QUOTE not in reasons:
                    reasons.append(REASON_SHORT_QUOTE)
                fake += 1
            elif quote is None or quote not in haystack:
                if REASON_FAKE_QUOTE not in reasons:
                    reasons.append(REASON_FAKE_QUOTE)
                fake += 1
            else:
                real.add(quote)
    if len(real) < expect.min_evidence:
        reasons.append(REASON_FEW_EVIDENCE)

    passed = not missing and root_cause_ok and fake == 0 and len(real) >= expect.min_evidence
    return Score(
        passed=passed,
        missing_headings=missing,
        root_cause_ok=root_cause_ok,
        evidence_real=len(real),
        evidence_fake=fake,
        reasons=tuple(reasons),
    )


def run_eval(
    scenario: Scenario,
    provider: Provider,
    *,
    max_steps: int,
    timeout_s: float,
    clock: Callable[[], float] = time.monotonic,
    cancel: Optional[threading.Event] = None,
    skills: Optional[SkillLibrary] = None,
) -> EvalResult:
    """Run one scenario through the in-process agent loop and score the report.

    The tool runner is a :class:`ReplayRunner`: no ``ostack`` command is ever
    run. ``max_steps``/``timeout_s`` (and the other arguments) are checked by
    :func:`ostack_agent.agent.loop.run_turn`. ``passed`` needs a ``done``
    stop and a passing score; any other stop adds :data:`REASON_NOT_DONE`.
    """
    if not isinstance(scenario, Scenario):
        raise TypeError("scenario must be a Scenario")
    runner = ReplayRunner(scenario)
    result = run_turn(
        provider,
        build_messages(scenario.question),
        max_steps=max_steps,
        timeout_s=timeout_s,
        clock=clock,
        cancel=cancel,
        tool_runner=runner,
        skills=skills,
    )
    score = score_report(result.text, scenario.expect, runner.outputs_seen)
    if result.stop_reason != STOP_DONE:
        score = replace(score, passed=False, reasons=(REASON_NOT_DONE,) + score.reasons)
    return EvalResult(
        name=scenario.name,
        passed=score.passed,
        score=score,
        stop_reason=result.stop_reason,
        steps=result.steps,
        usage=result.usage,
        tool_calls=len(runner.calls) + runner.dropped,
        error=result.error,
        report=redact_text(result.text),
    )
