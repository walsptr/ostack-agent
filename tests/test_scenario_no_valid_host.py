"""Manual test scenario "instance ERROR / No valid host", walked end-to-end.

Runs the openstack-rca skill's command sequence through the real CLI
(``CliRunner``) against scrubbed fixtures in
tests/fixtures/rhosp/scenario_no_valid_host/: a fake cloud for API reads and
a strict fake ssh runner that only answers the node wrapper requests the
scenario needs. The request ID used for ``ostack logs`` is parsed from the
``ostack events server`` output. docs/scenarios/no-valid-host.md must hold
every command run here, and its expected output lines must match the real
output, so the document cannot drift from the code.
"""

import datetime
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import app
from ostack_agent.config import Node
from ostack_agent.platform.rhosp import (
    EXIT_NOT_AVAILABLE,
    RhospAdapter,
    RunResult,
    grep_req_command,
    ssh_argv,
)
from tests.fake_cloud import FakeCompute, FakeConnection, load_fixture
from tests.test_skills import REPORT_HEADINGS, code_errors, extract_code

ROOT = Path(__file__).resolve().parent.parent
SCENARIO = ROOT / "tests" / "fixtures" / "rhosp" / "scenario_no_valid_host"
LOGS = SCENARIO / "logs"
DOC = ROOT / "docs" / "scenarios" / "no-valid-host.md"

UTC = datetime.timezone.utc
# Fake "now" for the log window: about 48 minutes after the failed boot.
NOW = datetime.datetime(2026, 1, 20, 9, 0, tzinfo=UTC)
SINCE = "2h"
MAX_OUTPUT_LINES = 40

SSH_USER = "ostack-ro"
CONTROLLER = Node("controller-0", "controller-0.example.com", ("controller",))
COMPUTE = Node("compute-0", "compute-0.example.com", ("compute",))
# Controller services whose logs exist on controller-0 only; on compute-0 the
# wrapper answers "log not available" (exit 1), as on a real compute node.
CONTROLLER_LOGS = ("nova-api", "nova-conductor", "nova-scheduler")

CONFIG = f"""\
platform: rhosp
cloud: lab-reader
ssh_user: {SSH_USER}
nodes:
  - name: {CONTROLLER.name}
    address: {CONTROLLER.address}
    roles: [controller]
  - name: {COMPUTE.name}
    address: {COMPUTE.address}
    roles: [compute]
"""

SERVER = load_fixture("server_show.json", str(SCENARIO))
SERVER_ID = SERVER["id"]
PROJECT_ID = SERVER["tenant_id"]

runner = CliRunner()


class StrictWrapperRunner:
    """Fake ssh runner: answers only the expected wrapper requests.

    ``grep-req <service> <req-id>`` for the controller log services is
    answered like the wrapper does it (fixture lines containing the request
    ID, case-insensitive) on controller-0 and with "log not available" on
    compute-0. Any other argv (``tail``, ``check``, ``cp``, another service
    or node, different ssh options) is recorded and fails the test.
    """

    def __init__(self) -> None:
        self.calls: List[List[str]] = []
        self.unexpected: List[List[str]] = []

    def _match(self, argv: List[str]) -> Optional[Tuple[Node, str, str]]:
        for node in (CONTROLLER, COMPUTE):
            for service in CONTROLLER_LOGS:
                remote = argv[-1] if argv else ""
                words = remote.split(" ")
                if len(words) != 3 or words[:2] != ["grep-req", service]:
                    continue
                try:
                    expected = ssh_argv(node, SSH_USER, grep_req_command(service, words[2]))
                except ValueError:
                    continue
                if argv == expected:
                    return node, service, words[2]
        return None

    def __call__(self, argv: List[str]) -> RunResult:
        assert isinstance(argv, list)
        self.calls.append(list(argv))
        match = self._match(argv)
        if match is None:
            self.unexpected.append(list(argv))
            raise AssertionError(f"unexpected ssh argv: {argv!r}")
        node, service, req_id = match
        if node is COMPUTE:
            return RunResult(EXIT_NOT_AVAILABLE, b"", b"log not available\n")
        text = (LOGS / f"{service}.log").read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if req_id.lower() in line.lower()]
        return RunResult(0, "".join(line + "\n" for line in lines).encode(), b"")


def _scenario_connection() -> FakeConnection:
    def load(name: str) -> Any:
        return load_fixture(name, str(SCENARIO))

    conn = FakeConnection()
    conn.compute = FakeCompute(
        [],
        SERVER,
        load("server_actions.json"),
        load("hypervisors_list.json"),
        load("compute_services.json"),
    )
    conn.compute.quota = load("compute_quota.json")
    conn.network.quota = load("network_quota.json")
    conn.block_storage.quota = load("volume_quota.json")
    conn.current_project_id = PROJECT_ID
    return conn


class Walk:
    """Result of walking the scenario: commands in order and their output."""

    def __init__(self, conn: FakeConnection, ssh: StrictWrapperRunner) -> None:
        self.conn = conn
        self.ssh = ssh
        self.commands: List[str] = []
        self.outputs: Dict[str, str] = {}
        self.req_id = ""

    def run(self, command: str) -> str:
        words = command.split()
        assert words[0] == "ostack"
        result = runner.invoke(app, words[1:])
        assert result.exception is None or isinstance(result.exception, SystemExit), (
            command,
            result.exception,
        )
        assert result.exit_code == 0, (command, result.output)
        assert result.stderr == "", (command, result.stderr)
        self.commands.append(command)
        self.outputs[command] = result.stdout
        return result.stdout


def request_id_from_events(stdout: str, action: str) -> str:
    """The request_id of ``action`` parsed from ``ostack events server`` text."""
    lines = stdout.splitlines()
    header = lines[0].split()
    action_col, req_col = header.index("action"), header.index("request_id")
    found = [
        line.split()[req_col]
        for line in lines[1:]
        if len(line.split()) > req_col and line.split()[action_col] == action
    ]
    assert len(found) == 1, (action, stdout)
    assert re.fullmatch(r"req-[0-9a-f-]{36}", found[0]), found[0]
    return found[0]


@pytest.fixture
def walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Walk:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIG, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    conn = _scenario_connection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: conn)
    ssh = StrictWrapperRunner()
    monkeypatch.setattr(
        cli, "rhosp_adapter_factory", lambda c: RhospAdapter(c, runner=ssh, now=lambda: NOW)
    )

    state = Walk(conn, ssh)
    # 0. Platform
    state.run("ostack detect")
    # 1. Symptoms
    state.run(f"ostack info server {SERVER_ID}")
    events = state.run(f"ostack events server {SERVER_ID}")
    # 2. Timeline: the request ID comes from the events output.
    state.req_id = request_id_from_events(events, "create")
    for service in CONTROLLER_LOGS:
        state.run(f"ostack logs {service} --req-id {state.req_id} --since {SINCE}")
    # 3./4. Hypotheses and evidence
    state.run("ostack info service")
    state.run("ostack info hypervisor")
    state.run(f"ostack info quota {PROJECT_ID}")
    return state


def _logs(walk: Walk, service: str) -> str:
    return walk.outputs[f"ostack logs {service} --req-id {walk.req_id} --since {SINCE}"]


def _rows(stdout: str) -> List[Dict[str, str]]:
    lines = stdout.splitlines()
    header = lines[0].split()
    return [dict(zip(header, line.split())) for line in lines[1:]]


# --------------------------------------------------------------------------
# The evidence chain
# --------------------------------------------------------------------------


def test_walk_runs_every_command_in_order(walk: Walk) -> None:
    assert [c.split()[1:3] for c in walk.commands] == [
        ["detect"],
        ["info", "server"],
        ["events", "server"],
        ["logs", "nova-api"],
        ["logs", "nova-conductor"],
        ["logs", "nova-scheduler"],
        ["info", "service"],
        ["info", "hypervisor"],
        ["info", "quota"],
    ]
    for command, stdout in walk.outputs.items():
        assert 0 < len(stdout.splitlines()) <= MAX_OUTPUT_LINES, command
    assert "platform: rhosp" in walk.outputs["ostack detect"]


def test_symptoms_server_in_error_with_no_valid_host(walk: Walk) -> None:
    out = walk.outputs[f"ostack info server {SERVER_ID}"]
    assert "status: ERROR" in out
    assert "No valid host was found" in out
    assert "compute-0.example.com" not in out  # never scheduled to a host


def test_request_id_flows_from_events_to_logs(walk: Walk) -> None:
    actions = load_fixture("server_actions.json", str(SCENARIO))
    assert walk.req_id == actions[0]["request_id"]
    events = walk.outputs[f"ostack events server {SERVER_ID}"]
    assert walk.req_id in events
    log_calls = [argv[-1] for argv in walk.ssh.calls]
    assert log_calls == [
        f"grep-req {service} {walk.req_id}" for service in CONTROLLER_LOGS for _ in (1, 2)
    ]
    assert walk.ssh.unexpected == []
    for service in CONTROLLER_LOGS:
        out = _logs(walk, service)
        assert walk.req_id in out
        assert "skipped (no log): compute-0" in out


def test_conductor_logs_no_valid_host(walk: Walk) -> None:
    out = _logs(walk, "nova-conductor")
    assert re.search(
        r"^2026-01-20T08:12:04\.512Z \| controller-0 \| nova-conductor \| ERROR \| "
        r".*NoValidHost.*$",
        out,
        re.MULTILINE,
    ), out
    assert re.search(
        r"^\S+ \| controller-0 \| nova-conductor \| WARNING \| .*Setting instance to ERROR",
        out,
        re.MULTILINE,
    ), out
    # The unrelated line (other request) is not part of the trace.
    assert "Unrelated periodic line" not in out


def test_scheduler_logs_filters_returned_zero_hosts(walk: Walk) -> None:
    out = _logs(walk, "nova-scheduler")
    assert "| controller-0 | nova-scheduler | INFO | " in out
    assert "Filter ComputeFilter returned 0 hosts" in out
    assert "Filtering removed all hosts for the request" in out
    assert re.search(r"\| WARNING \| .*compute-0\.example\.com.* has not been heard from", out)


def test_api_accepted_the_request(walk: Walk) -> None:
    out = _logs(walk, "nova-api")
    assert '"POST /v2.1/servers HTTP/1.1" status: 202' in out


def test_compute_services_down_or_disabled(walk: Walk) -> None:
    rows = _rows(walk.outputs["ostack info service"])
    computes = {r["host"]: r for r in rows if r["binary"] == "nova-compute"}
    assert computes["compute-0.example.com"]["state"] == "down"
    assert computes["compute-0.example.com"]["status"] == "enabled"
    assert computes["compute-1.example.com"]["status"] == "disabled"
    assert computes["compute-1.example.com"]["state"] == "up"
    # No compute is both enabled and up: nothing left to schedule to.
    assert not [r for r in computes.values() if (r["status"], r["state"]) == ("enabled", "up")]
    hypervisors = walk.outputs["ostack info hypervisor"]
    assert "compute-0.example.com" in hypervisors and "compute-1.example.com" in hypervisors


def test_quota_not_exhausted(walk: Walk) -> None:
    rows = _rows(walk.outputs[f"ostack info quota {PROJECT_ID}"])
    assert len(rows) == 18
    for row in rows:
        limit, used = int(row["limit"]), int(row["in_use"]) + int(row["reserved"])
        assert limit == -1 or used < limit, row
    assert walk.conn.compute.quota_project_ids == [PROJECT_ID]


def test_no_writes_reached_the_fake_cloud(walk: Walk) -> None:
    conn = walk.conn
    assert conn.compute.write_calls == []
    assert conn.network.write_calls == []
    assert conn.block_storage.write_calls == []


def test_strict_runner_rejects_other_requests() -> None:
    ssh = StrictWrapperRunner()
    req = "req-00000000-0000-4000-8000-000000000000"
    for argv in (
        ssh_argv(CONTROLLER, SSH_USER, "tail nova-conductor 5000"),
        ssh_argv(CONTROLLER, SSH_USER, f"grep-req nova-compute {req}"),
        ssh_argv(CONTROLLER, None, f"grep-req nova-api {req}"),
        ssh_argv(Node("x", "other.example.com", ()), SSH_USER, f"grep-req nova-api {req}"),
        ["ssh", "--", CONTROLLER.address, f"grep-req nova-api {req}"],
        ssh_argv(CONTROLLER, SSH_USER, "check df"),
    ):
        with pytest.raises(AssertionError, match="unexpected ssh argv"):
            ssh(argv)
    assert len(ssh.unexpected) == 6


# --------------------------------------------------------------------------
# The scenario document
# --------------------------------------------------------------------------

FENCE_RE = re.compile(r"^```(\w*)\s*$")
REPORT_START = "# RCA: "


def _doc_text() -> str:
    return DOC.read_text(encoding="utf-8")


def _doc_blocks() -> List[Tuple[str, List[str]]]:
    """Fenced blocks of the document as (language, lines), in order."""
    blocks: List[Tuple[str, List[str]]] = []
    current: Optional[Tuple[str, List[str]]] = None
    for line in _doc_text().splitlines():
        match = FENCE_RE.match(line)
        if current is None:
            if match:
                current = (match.group(1), [])
            continue
        if match and not match.group(1):
            blocks.append(current)
            current = None
            continue
        current[1].append(line)
    assert current is None, "unterminated block"
    return blocks


def _report_lines() -> List[str]:
    reports = [lines for _, lines in _doc_blocks() if lines and lines[0].startswith(REPORT_START)]
    assert len(reports) == 1
    return reports[0]


def _report_sections() -> Dict[str, List[str]]:
    sections: Dict[str, List[str]] = {}
    current = ""
    for line in _report_lines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections[current] = []
        elif current:
            sections[current].append(line)
    return sections


def test_doc_passes_skill_lint() -> None:
    assert code_errors(_doc_text()) == []


def test_doc_has_no_real_addresses_or_secrets() -> None:
    _assert_scrubbed(_doc_text(), str(DOC))


def test_doc_contains_every_command_of_the_walk(walk: Walk) -> None:
    command_lines, _, _ = extract_code(_doc_text())
    documented = {line.strip() for line in command_lines if line.strip()}
    for command in walk.commands:
        assert command in documented, command
    # And nothing beyond the walk: every documented command is tested.
    assert documented == set(walk.commands)


def test_doc_expected_output_matches_real_output(walk: Walk) -> None:
    """Each text block after a command block quotes lines of that output."""
    blocks = _doc_blocks()
    checked = 0
    for (lang, lines), (next_lang, sample) in zip(blocks, blocks[1:]):
        if lang != "bash" or next_lang != "text":
            continue
        output = "".join(walk.outputs[line.strip()] for line in lines if line.strip())
        real = set(output.splitlines())
        for line in sample:
            if line.strip() == "...":
                continue
            assert line in real, line
            checked += 1
    assert checked >= 10


def test_doc_report_follows_template() -> None:
    headings = [line[3:].strip() for line in _report_lines() if line.startswith("## ")]
    assert tuple(headings) == REPORT_HEADINGS


def test_doc_report_conclusion_only_from_confirmed(walk: Walk) -> None:
    sections = _report_sections()
    hypotheses = [line for line in sections["Hypotheses"] if re.match(r"\d+\. ", line)]
    verdicts = [line.rsplit(" - ", 1)[-1].strip() for line in hypotheses]
    assert set(verdicts) <= {"confirmed", "ruled out", "not proven"}
    assert "confirmed" in verdicts and "ruled out" in verdicts
    quota = [line for line in hypotheses if "quota" in line.lower()]
    assert quota and quota[0].endswith(" - ruled out")
    confirmed = [
        line.split(". ", 1)[1].rsplit(" - ", 1)[0].lower()
        for line in hypotheses
        if line.endswith(" - confirmed")
    ]
    root_cause = " ".join(sections["Root cause"]).lower()
    assert "not proven" not in root_cause
    assert any(item in root_cause for item in confirmed), (confirmed, root_cause)
    # Evidence quotes real output lines.
    all_output = set("".join(walk.outputs.values()).splitlines())
    quotes = re.findall(r'-> "(.+)"$', "\n".join(sections["Evidence"]), re.MULTILINE)
    assert len(quotes) >= 4
    for quote in quotes:
        assert quote in all_output, quote
    actions = [line for line in sections["Operator actions (not performed by the agent)"] if line]
    assert actions and all(re.match(r"- \[(fix|mitigation|check)\] ", a) for a in actions)


# --------------------------------------------------------------------------
# Fixture scrubbing
# --------------------------------------------------------------------------

IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")
DOC_NETS = ("192.0.2.", "198.51.100.", "203.0.113.")
FQDN_RE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|local|localdomain|lan)\b")
SECRET_RE = re.compile(r"(password|passwd|token|secret|transport_url)\s*[=:]", re.IGNORECASE)


def _assert_scrubbed(text: str, where: str) -> None:
    for match in IPV4_RE.finditer(text):
        assert match.group(0).startswith(DOC_NETS), (where, match.group(0))
    for match in FQDN_RE.finditer(text.lower()):
        assert match.group(0).endswith("example.com"), (where, match.group(0))
    assert not SECRET_RE.search(text), where


def test_fixtures_are_scrubbed() -> None:
    files = sorted(p for p in SCENARIO.rglob("*") if p.is_file())
    assert len(files) == 10
    for path in files:
        _assert_scrubbed(path.read_text(encoding="utf-8"), str(path))
