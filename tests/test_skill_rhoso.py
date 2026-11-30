"""RHOSO notes in the runtime skills and references/rhoso.md.

The RHOSO reference must match the code (log services from
``rhoso_pods.LOG_SOURCES``, fixed CLI messages) and must state what cannot
be read yet, so the agent never rules out what it did not search.
"""

import re
from pathlib import Path
from typing import List, Tuple

import pytest

from ostack_agent import cli, rhoso_status
from ostack_agent.rhoso_pods import LOG_SOURCES, MAX_LOG_PODS
from tests.test_skills import H2_RE, MAX_SKILL_LINES, SKILLS_DIR, code_errors, extract_code

RCA_DIR = SKILLS_DIR / "openstack-rca"
RHOSO_REF = RCA_DIR / "references" / "rhoso.md"
TRACE = SKILLS_DIR / "trace-request-id" / "SKILL.md"
INFO = SKILLS_DIR / "openstack-info" / "SKILL.md"
SERVICE_CELL_RE = re.compile(r"^\| `([a-z0-9-]+)` \|")


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _flat(path: Path) -> str:
    """File text with whitespace collapsed, so wrapped sentences match."""
    return " ".join(_text(path).split())


def _section(text: str, heading: str) -> str:
    """Body of the ``## <heading>`` section (up to the next ``## ``)."""
    assert f"\n## {heading}\n" in text, heading
    return text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]


def test_reference_exists_short_and_linted() -> None:
    text = _text(RHOSO_REF)
    assert len(text.splitlines()) <= MAX_SKILL_LINES
    assert code_errors(text) == []


def test_reference_log_services_match_code() -> None:
    section = _section(_text(RHOSO_REF), "Log services")
    listed = [m.group(1) for m in map(SERVICE_CELL_RE.match, section.splitlines()) if m]
    assert len(listed) == len(set(listed)), listed
    assert set(listed) == set(LOG_SOURCES)


def test_reference_states_unsupported_parts() -> None:
    text = _flat(RHOSO_REF)
    section = " ".join(_section(_text(RHOSO_REF), "What cannot be read yet").split())
    assert "`nova-compute`" in section
    assert "EDPM" in section
    assert "Unknown, never ruled out" in section
    assert f"`{cli.RHOSO_NODE_NOT_SUPPORTED}`" in section
    # The skill reference still tells the agent not to run `ostack node` on
    # rhoso; EDPM node checks reach the skills in EDPM part 3.
    assert "ostack node" in section and "ostack node: not supported for rhoso" in section
    # nova-compute is never offered as an rhoso log service.
    assert "nova-compute" not in LOG_SOURCES
    assert "Unknown on rhoso: `nova-compute` logs are not available" in text


def test_reference_explains_pod_output() -> None:
    text = _flat(RHOSO_REF)
    assert "node column is the **pod name**" in text
    assert f"`ostack: {cli.RHOSO_ALL_PODS_FAILED}`" in text
    assert "`error: N more pods failed`" in text
    assert f"more pods not read (limit {MAX_LOG_PODS})" in text
    assert "skipped (no log)" in text


def test_reference_explains_cp_health() -> None:
    text = _flat(RHOSO_REF)
    section = " ".join(_section(_text(RHOSO_REF), "Control plane health").split())
    for name in rhoso_status.KINDS.values():
        assert f"`{name}`" in section, name
    for word in ("`Ready=False`", "`stale`", "`deployed: no`", "none found"):
        assert word in section, word
    for verdict in ("OK", "DEGRADED", "UNKNOWN"):
        assert f"`overall: {verdict}`" in section, verdict
    assert "An empty node set list is UNKNOWN, never OK" in text


def test_reference_not_verified_label() -> None:
    text = _flat(RHOSO_REF)
    match = re.search(r"Not verified in a lab: ([^.]*)\.", text)
    assert match, "missing 'not verified in a lab' label"
    for word in ("selectors", "container names", "failure patterns"):
        assert word in match.group(1), word


def _pattern_rows() -> List[str]:
    section = _section(_text(RHOSO_REF), "Failure patterns")
    rows: List[str] = []
    for line in section.splitlines():
        if line.startswith("| | ") and rows:
            rows[-1] += line  # continuation row of the same pattern
        elif line.startswith("| "):
            rows.append(line)
    return rows


RHOSO_FAILURE_PATTERNS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("No valid host", ("ostack info quota", "ostack info service", "placement-api")),
    ("No valid host", ("nova-scheduler", "ostack cp-health")),
    ("vif_plugging_timeout", ("ostack info agent", "ostack info port", "neutron-server")),
    ("MessagingTimeout", ("ostack cp-health",)),
    ("DBConnectionError", ("ostack cp-health",)),
    ("`deployed: no`", ("ostack cp-health", "ostack info hypervisor")),
    ("`Ready=False`", ("ostack cp-health", "ostack logs <service>")),
    ("Volume attach", ("ostack info volume", "cinder-api")),
)


@pytest.mark.parametrize(
    "pattern, commands",
    RHOSO_FAILURE_PATTERNS,
    ids=[f"rhoso-{i}" for i in range(len(RHOSO_FAILURE_PATTERNS))],
)
def test_reference_failure_patterns(pattern: str, commands: Tuple[str, ...]) -> None:
    matching = [row for row in _pattern_rows() if pattern in row]
    assert matching, pattern
    for command in commands:
        assert any(command in row for row in matching), (pattern, command)


def test_reference_never_suggests_node_selection() -> None:
    blocks, _, inline = extract_code(_text(RHOSO_REF))
    for code in blocks + inline:
        words = code.split()
        if words[:1] == ["ostack"]:
            assert "--node" not in words, code
            assert words[1:2] != ["node"], code
    for row in _pattern_rows():
        assert "--node" not in row and "ostack node" not in row, row


def test_rca_step_zero_routes_rhoso() -> None:
    text = _text(RCA_DIR / "SKILL.md")
    step = " ".join(_section(text, "0. Platform").split())
    assert "`references/rhosp.md`" in step
    assert "`platform: rhoso` read `references/rhoso.md`" in step
    assert "Other platforms are not supported yet" not in text
    sentences = [s for s in re.split(r"(?<=[.:])\s", step) if "not supported yet" in s]
    assert sentences, "step 0 must still reject other platforms"
    for sentence in sentences:
        assert "not `rhosp` or `rhoso`" in sentence, sentence
    assert "Unknown, never ruled out" in step
    assert H2_RE.findall(text)[0] == "0. Platform"


def test_trace_request_id_rhoso_note() -> None:
    assert len(_text(TRACE).splitlines()) <= MAX_SKILL_LINES
    text = _flat(TRACE)
    match = re.search(r"RHOSO \(`platform: rhoso`\): ([^\n]*?references/rhoso\.md)", text)
    assert match, "missing RHOSO note with a pointer to references/rhoso.md"
    note = match.group(1)
    assert "never pass `--node`" in note
    assert "`nova-compute`" in note and "not available" in note
    assert "Unknown" in note


def test_openstack_info_rhoso_note() -> None:
    text = _flat(INFO)
    assert "`platform: rhoso`" in text
    assert "Node checks are not supported for rhoso" in text
