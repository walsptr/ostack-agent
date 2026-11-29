"""Tests for `ostack logs` with a fake ssh runner and fixture logs.

No real ssh: ``cli.rhosp_adapter_factory`` is replaced by an adapter whose
runner returns bytes from tests/fixtures/rhosp/logs/ and records every argv.
"""

import datetime
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import ERROR_EXIT, LOG_MAX_LINES, app
from ostack_agent.detect import Detection
from ostack_agent.normalize import CLIP_MARKER, MAX_LOG_MESSAGE_LEN, LogRecord
from ostack_agent.output import MAX_VALUE_LEN
from ostack_agent.platform.base import LogResult, NodeError
from ostack_agent.platform.rhosp import SERVICES, RhospAdapter, RunResult
from tests.test_scenario_no_valid_host import _assert_scrubbed

runner = CliRunner()

LOGS = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "logs"
LOG0 = (LOGS / "nova-compute.log").read_bytes()
LOG1 = (LOGS / "nova-compute-1.log").read_bytes()
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 1, 15, 10, 30, tzinfo=UTC)

REQ3 = "req-33333333-cccc-4ddd-8eee-000000000003"
SVC = "nova-compute"
ADDR0 = "compute-0.example.test"
ADDR1 = "192.0.2.21"
FIXTURE_SECRETS = ("FAKEpass123", "FAKE-not-a-secret", "FAKEtoken0000")
EVIL = "evil-INPUT-zz9"

CONFIG = f"""\
platform: rhosp
ssh_user: ostack-ro
nodes:
  - name: compute-0
    address: {ADDR0}
  - name: compute-1
    address: {ADDR1}
"""

LOG_LINE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z \| compute-[01] \| nova-compute \| "
    r"(INFO|WARNING|ERROR|DEBUG) \| .+"
)


class FakeRunner:
    def __init__(self, responses: Dict[str, Any]) -> None:
        self.responses = responses
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        assert isinstance(argv, list)
        self.calls.append(argv)
        response = self.responses[argv[-2]]
        if isinstance(response, BaseException):
            raise response
        return response


def ok(data: bytes) -> RunResult:
    return RunResult(0, data, b"")


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = CONFIG) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))


def _fake(monkeypatch: pytest.MonkeyPatch, responses: Dict[str, Any]) -> FakeRunner:
    fake = FakeRunner(responses)
    monkeypatch.setattr(
        cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake, now=lambda: NOW)
    )
    return fake


@pytest.fixture
def two_nodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    _config(tmp_path, monkeypatch)
    return _fake(monkeypatch, {ADDR0: ok(LOG0), ADDR1: ok(LOG1)})


def _invoke(args: List[str]) -> Any:
    return runner.invoke(app, ["logs", *args])


def _no_secrets(text: str, extra: tuple = ()) -> None:
    for secret in FIXTURE_SECRETS + extra:
        assert secret not in text


def _synthetic(count: int) -> bytes:
    lines = [
        f"2026-01-15 10:{i // 60:02d}:{i % 60:02d}.000 7 INFO nova.x [-] line {i:03d}"
        for i in range(count)
    ]
    return ("\n".join(lines) + "\n").encode()


# --------------------------------------------------------------------------
# Text output
# --------------------------------------------------------------------------


def test_two_nodes_merged_by_timestamp(two_nodes: FakeRunner) -> None:
    result = _invoke([SVC])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    assert len(two_nodes.calls) == 2
    assert [c[-1] for c in two_nodes.calls] == ["tail nova-compute 5000"] * 2
    stamps = [line.split(" | ")[0] for line in lines if not line.startswith("- |")]
    assert stamps == sorted(stamps)
    nodes = {line.split(" | ")[1] for line in lines}
    assert nodes == {"compute-0", "compute-1"}
    for line in lines:
        if not line.startswith("- |"):
            assert LOG_LINE_RE.fullmatch(line), line
    assert "Starting instance" in result.stdout
    # The +02:00 line is 08:00:11 UTC, outside the default 1h window.
    assert "explicit UTC offset" not in result.stdout
    _no_secrets(result.output)
    assert "password=***" in result.stdout and "auth_token=***" in result.stdout


def test_continuation_lines_follow_their_record(two_nodes: FakeRunner) -> None:
    lines = _invoke([SVC]).stdout.splitlines()
    idx = next(i for i, line in enumerate(lines) if "second-node error" in line)
    assert lines[idx + 1] == (
        "- | compute-1 | nova-compute | - | continuation of the second-node error"
    )


def test_req_id_filter(two_nodes: FakeRunner) -> None:
    result = _invoke([SVC, "--req-id", REQ3.upper().replace("REQ-", "req-")])
    assert result.exit_code == 0, result.output
    assert [c[-1] for c in two_nodes.calls] == [f"grep-req nova-compute {REQ3}"] * 2
    lines = result.stdout.splitlines()
    timestamped = [line for line in lines if not line.startswith("- |")]
    assert len(timestamped) == 4
    assert all("Starting instance" not in line for line in lines)
    assert "Instance failed to spawn" in result.stdout
    assert "second-node error" in result.stdout


def test_since_filter(two_nodes: FakeRunner) -> None:
    narrow = _invoke([SVC, "--since", "29m"])
    assert narrow.exit_code == 0
    assert narrow.stdout.strip() == "(no matching log lines)"
    wide = _invoke([SVC, "--since", "3h"])
    assert wide.exit_code == 0
    assert "explicit UTC offset" in wide.stdout
    assert wide.stdout.splitlines()[0].startswith("2026-01-15T08:00:11.000Z | compute-0")


def test_node_filter(two_nodes: FakeRunner) -> None:
    result = _invoke([SVC, "--node", "compute-1"])
    assert result.exit_code == 0, result.output
    assert len(two_nodes.calls) == 1
    assert two_nodes.calls[0][-2] == ADDR1
    assert {line.split(" | ")[1] for line in result.stdout.splitlines()} == {"compute-1"}


def test_truncation_keeps_newest_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, {ADDR0: ok(_synthetic(60)), ADDR1: RunResult(1, b"", b"")})
    result = _invoke([SVC])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    keep = LOG_MAX_LINES - 1
    assert lines[0] == f"... {60 - keep} earlier lines omitted"
    assert lines[1].endswith("line 021")
    assert lines[LOG_MAX_LINES - 1].endswith("line 059")
    assert lines[LOG_MAX_LINES] == "skipped (no log): compute-1"
    assert len(lines) == LOG_MAX_LINES + 1


def test_exactly_max_lines_not_truncated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, {ADDR0: ok(_synthetic(LOG_MAX_LINES)), ADDR1: RunResult(1, b"", b"")})
    lines = _invoke([SVC]).stdout.splitlines()
    assert len(lines) == LOG_MAX_LINES + 1
    assert "omitted" not in lines[0]


def _records(count: int) -> Tuple[LogRecord, ...]:
    base = datetime.datetime(2026, 1, 15, tzinfo=datetime.timezone.utc)
    return tuple(
        LogRecord(base + datetime.timedelta(seconds=i), "compute-0", SVC, "INFO", f"line {i:04d}")
        for i in range(count)
    )


def test_logs_text_formats_only_kept_records(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[LogRecord] = []
    real = cli.format_record

    def counting(record: LogRecord) -> str:
        calls.append(record)
        return real(record)

    monkeypatch.setattr(cli, "format_record", counting)
    records = _records(5000)
    text = cli._logs_text(LogResult(records=records))
    lines = text.splitlines()
    keep = LOG_MAX_LINES - 1
    assert len(calls) <= LOG_MAX_LINES
    assert calls == list(records[-keep:])
    assert lines[0] == f"... {5000 - keep} earlier lines omitted"
    assert lines[1].endswith("line 4961")
    assert lines[-1].endswith("line 4999")
    assert len(lines) == LOG_MAX_LINES


@pytest.mark.parametrize("count", [0, 1, LOG_MAX_LINES - 1, LOG_MAX_LINES, LOG_MAX_LINES + 1])
def test_logs_text_line_counts(count: int) -> None:
    lines = cli._logs_text(LogResult(records=_records(count))).splitlines()
    if count == 0:
        assert lines == ["(no matching log lines)"]
    elif count <= LOG_MAX_LINES:
        assert len(lines) == count and "omitted" not in lines[0]
    else:
        assert lines[0] == "... 2 earlier lines omitted"
        assert len(lines) == LOG_MAX_LINES
    if count:
        assert lines[-1].endswith(f"line {count - 1:04d}")


def test_log_limits_at_least_two() -> None:
    assert LOG_MAX_LINES >= 2
    assert cli.LOG_MAX_NODE_LINES >= 2
    cli._check_log_limits(2, 2)
    for bad in ((1, 5), (40, 1), (0, 0), (40, -3)):
        with pytest.raises(ValueError):
            cli._check_log_limits(*bad)


def test_logs_text_rejects_too_small_node_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "LOG_MAX_NODE_LINES", 1)
    with pytest.raises(ValueError):
        cli._logs_text(LogResult(records=_records(1)))


def test_node_lines_bounded_with_skipped_and_errors() -> None:
    errors = tuple(NodeError(f"node-{i}", "ssh failed") for i in range(10))
    lines = cli._node_lines(("node-x",), errors)
    assert len(lines) == cli.LOG_MAX_NODE_LINES
    assert lines[0] == "skipped (no log): node-x"
    assert lines[-1] == f"error: {10 - (cli.LOG_MAX_NODE_LINES - 2)} more nodes failed"


def test_skipped_and_error_nodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    bad = RunResult(255, b"", b"Permission denied password=hunter2 for user")
    _fake(monkeypatch, {ADDR0: ok(LOG0), ADDR1: bad})
    result = _invoke([SVC])
    assert result.exit_code == 0, result.output
    last = result.stdout.splitlines()[-1]
    assert last.startswith("error: compute-1: ssh failed: Permission denied")
    assert "hunter2" not in result.output


def test_all_skipped_is_empty_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, {ADDR0: RunResult(1, b"", b""), ADDR1: RunResult(1, b"", b"")})
    result = _invoke([SVC])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "(no matching log lines)",
        "skipped (no log): compute-0, compute-1",
    ]


def test_many_failing_nodes_output_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"node-{i}" for i in range(12)]
    text = "platform: rhosp\nnodes:\n" + "".join(
        f"  - name: {n}\n    address: 192.0.2.{i + 1}\n" for i, n in enumerate(names)
    )
    _config(tmp_path, monkeypatch, text)
    responses: Dict[str, Any] = {
        "192.0.2.1": ok(_synthetic(80)),
        "192.0.2.2": RunResult(1, b"", b""),
    }
    for i in range(2, 12):
        responses[f"192.0.2.{i + 1}"] = RunResult(255, b"", b"timeout " + b"x" * 500)
    _fake(monkeypatch, responses)
    result = _invoke([SVC])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert len(lines) <= 45
    assert "skipped (no log): node-1" in lines
    assert lines[-1] == "error: 7 more nodes failed"
    assert all(len(line) <= 400 for line in lines)


def test_all_nodes_failed_exit_1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    bad = RunResult(255, b"", b"Host key verification failed. token=hunter2 " + b"y" * 400)
    _fake(monkeypatch, {ADDR0: bad, ADDR1: RunResult(2, b"", b"")})
    result = _invoke([SVC])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert lines[0] == "ostack: all nodes failed"
    assert lines[1].startswith("error: compute-0: ssh failed: Host key verification failed")
    assert lines[2] == "error: compute-1: request rejected by node wrapper"
    assert all(len(line) <= 220 for line in lines)
    assert "hunter2" not in result.output
    assert "Traceback" not in result.output


def test_ssh_timeout_all_nodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess  # nosec B404 - only for TimeoutExpired

    _config(tmp_path, monkeypatch)
    exc = subprocess.TimeoutExpired(["ssh"], 60)
    _fake(monkeypatch, {ADDR0: exc, ADDR1: exc})
    result = _invoke([SVC, "--json"])
    assert result.exit_code == ERROR_EXIT
    assert "ssh timed out" in result.stderr
    assert result.stdout == ""


# --------------------------------------------------------------------------
# JSON output
# --------------------------------------------------------------------------


def test_json_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    bad = RunResult(255, b"", b"refused password=hunter2")
    _fake(monkeypatch, {ADDR0: ok(LOG0), ADDR1: bad})
    result = _invoke([SVC, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert set(data) == {"records", "skipped", "errors"}
    assert data["skipped"] == []
    assert data["errors"] == [{"node": "compute-1", "message": "ssh failed: refused password=***"}]
    records = data["records"]
    assert records
    for rec in records:
        assert set(rec) == {"timestamp", "node", "service", "level", "message", "request_ids"}
        assert rec["timestamp"] is None or re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", rec["timestamp"]
        )
        assert isinstance(rec["request_ids"], list)
    assert records[0]["timestamp"] == "2026-01-15T10:00:01.101Z"
    assert any(rec["timestamp"] is None for rec in records)
    assert REQ3 in records[4]["request_ids"]
    _no_secrets(result.output, ("hunter2",))


def test_json_not_cut_to_text_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, {ADDR0: ok(_synthetic(120)), ADDR1: RunResult(1, b"", b"")})
    data = json.loads(_invoke([SVC, "--json"]).stdout)
    assert len(data["records"]) == 120
    assert data["skipped"] == ["compute-1"]


def test_json_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, {ADDR0: RunResult(1, b"", b""), ADDR1: ok(b"")})
    result = _invoke([SVC, "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"records": [], "skipped": ["compute-0"], "errors": []}


# --------------------------------------------------------------------------
# Secrets in log lines (including control-character variants)
# --------------------------------------------------------------------------

SECRET_LINES = [
    ("a\x0bpassword=zzSECRET1", "zzSECRET1"),
    ("x\x00token: abcSECRET2", "abcSECRET2"),
    ("x secret=abcSECRET3", "abcSECRET3"),
    ("x\x85password=zzSECRET4", "zzSECRET4"),
    ("password=ab\x0bcdSECRET5", "cdSECRET5"),
    ("pass\x0bword=abcdSECRET6", "abcdSECRET6"),
    ("x\x1b[0mpassword=zzSECRET7", "zzSECRET7"),
    ("transport_url=rabbit://u:Pw1\x0bSECRET8@h:5672/", "SECRET8"),
    ("Authorization: Bearer \x0bSECRET9", "SECRET9"),
    ("Authorization: Be\x0barer SECRET10", "SECRET10"),
    ("Proxy-Authorization: Basic \x0bSECRET11", "SECRET11"),
    ("Authorization: Token\x00 SECRET12", "SECRET12"),
    ("Authorization: Bearer \u2028SECRET13", "SECRET13"),
    ("Authorization: Bearer \x1b[0mSECRET14", "SECRET14"),
    ("Authorization: Bearer \xa0SECRET15", "SECRET15"),
    ("Authorization: Bearer \u200bSECRET16", "SECRET16"),
]


@pytest.mark.parametrize("text, secret", SECRET_LINES)
def test_secrets_in_log_lines_never_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, secret: str
) -> None:
    _config(tmp_path, monkeypatch)
    log = (
        f"2026-01-15 10:00:01.000 7 INFO nova.x [-] {text} done\n"
        f"    continuation {text} done\n"
        f"garbage line {text}\n"
    ).encode()
    _fake(monkeypatch, {ADDR0: ok(log), ADDR1: ok(LOG1)})
    text_out = _invoke([SVC])
    assert text_out.exit_code == 0, text_out.output
    assert secret not in text_out.output
    assert "done" in text_out.stdout or "[withheld: " in text_out.stdout
    json_out = _invoke([SVC, "--json"])
    assert json_out.exit_code == 0
    assert secret not in json_out.output
    assert json.loads(json_out.stdout)["records"]


# --------------------------------------------------------------------------
# Validation before any ssh/adapter work
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [EVIL],
        ["nova_compute"],
        ["nova-compute;id"],
        [SVC, "--req-id", EVIL],
        [SVC, "--req-id", "req-*"],
        [SVC, "--since", EVIL],
        [SVC, "--since", "31d"],
        [SVC, "--since", "0h"],
        [SVC, "--node", EVIL],
        [SVC, "--node", "-oProxyCommand=x"],
    ],
)
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_invalid_input_rejected_before_runner(
    two_nodes: FakeRunner, args: List[str], json_flag: List[str]
) -> None:
    result = _invoke(args + json_flag)
    assert result.exit_code == ERROR_EXIT
    assert two_nodes.calls == []
    assert result.stdout == ""
    assert result.stderr.startswith("ostack: ")
    assert EVIL not in result.stderr
    assert "ProxyCommand" not in result.stderr
    assert "Traceback" not in result.output


def test_unknown_service_lists_supported(two_nodes: FakeRunner) -> None:
    result = _invoke([EVIL])
    for service in SERVICES:
        assert service in result.stderr


def test_validation_happens_before_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    result = _invoke([SVC, "--since", EVIL])
    assert result.exit_code == ERROR_EXIT
    assert "--since" in result.stderr
    assert "missing.yaml" not in result.stderr


def _factory_must_not_run(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    called: List[Any] = []
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: called.append(cfg))
    return called


@pytest.mark.parametrize(
    "text, message",
    [
        (
            "platform: auto\nnodes:\n  - name: c0\n    address: 192.0.2.1\n",
            "set 'platform: rhosp'",
        ),
        ("nodes:\n  - name: c0\n    address: 192.0.2.1\n", "could not be detected"),
        ("platform: rhoso\nnodes:\n  - name: c0\n    address: 192.0.2.1\n", "not supported yet"),
        ("platform: kolla\nnodes:\n  - name: c0\n    address: 192.0.2.1\n", "not supported yet"),
        ("platform: rhosp\n", "no nodes configured"),
        ("platform: rhosp\nnodes: []\n", "no nodes configured"),
        ("platform: [x\n", "invalid YAML"),
        ("platform: rhosp\npassword: x\n", "must not contain secrets"),
    ],
)
def test_platform_and_config_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, message: str
) -> None:
    _config(tmp_path, monkeypatch, text)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke([SVC])
    assert result.exit_code == ERROR_EXIT
    assert message in result.stderr
    assert called == []
    assert "Traceback" not in result.output


def test_no_config_file_is_auto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OSTACK_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    called = _factory_must_not_run(monkeypatch)
    result = _invoke([SVC])
    assert result.exit_code == ERROR_EXIT
    assert "platform: rhosp" in result.stderr
    assert called == []


def test_unknown_node_rejected_before_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke([SVC, "--node", "compute-9"])
    assert result.exit_code == ERROR_EXIT
    assert "unknown node" in result.stderr
    assert "compute-9" not in result.stderr
    assert called == []


def test_default_factory_is_rhosp_adapter() -> None:
    assert cli.rhosp_adapter_factory is RhospAdapter


# --------------------------------------------------------------------------
# Help
# --------------------------------------------------------------------------


def test_help_mentions_services_and_since_format() -> None:
    result = runner.invoke(app, ["logs", "--help"], terminal_width=200)
    assert result.exit_code == 0
    flat = " ".join(result.output.split())
    for service in SERVICES:
        assert service in flat
    assert "<n>(s|m|h|d)" in flat
    assert "30d" in flat
    assert "req-<uuid>" in flat


# ---------------------------------------------------------------------------
# platform: auto resolved by detection (cli.platform_detector is injected)
# ---------------------------------------------------------------------------


def _detected(monkeypatch: pytest.MonkeyPatch, platform: str, version: Any) -> List[Any]:
    seen: List[Any] = []

    def detector(cfg: Any) -> Detection:
        seen.append(cfg.platform)
        if platform == "unknown":
            return Detection(platform="unknown", source="none")
        return Detection(
            platform=platform, source="detected", version=version, evidence=("/etc/x",)
        )

    monkeypatch.setattr(cli, "platform_detector", detector)
    return seen


def test_auto_detected_rhosp_17_runs_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, CONFIG.replace("platform: rhosp", "platform: auto"))
    seen = _detected(monkeypatch, "rhosp", "17.1")
    fake = _fake(monkeypatch, {ADDR0: ok(LOG0), ADDR1: ok(LOG1)})
    result = _invoke([SVC])
    assert result.exit_code == 0
    assert seen == ["auto"]
    assert len(fake.calls) == 2


@pytest.mark.parametrize(
    "platform, version, message",
    [
        ("unknown", None, "platform could not be detected; set 'platform: rhosp' in config.yaml"),
        ("rhosp", "16.2", "ostack logs: detected RHOSP release is not supported"),
        ("rhosp", "18.0", "not supported"),
        ("rhosp", None, "not supported"),
        ("rhoso", None, "ostack logs: platform not supported yet"),
    ],
)
def test_auto_rejected_without_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, version: Any, message: str
) -> None:
    _config(tmp_path, monkeypatch, CONFIG.replace("platform: rhosp", "platform: auto"))
    _detected(monkeypatch, platform, version)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke([SVC])
    assert result.exit_code == ERROR_EXIT
    assert message in result.stderr
    assert called == []


def test_explicit_rhosp_skips_detection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    seen = _detected(monkeypatch, "rhosp", "16.2")
    _fake(monkeypatch, {ADDR0: ok(LOG0), ADDR1: ok(LOG1)})
    result = _invoke([SVC])
    assert result.exit_code == 0
    assert seen == []


# --------------------------------------------------------------------------
# log_timezone
# --------------------------------------------------------------------------

LOG_TZ = (LOGS / "nova-compute-local-tz.log").read_bytes()
TZ_NOW = datetime.datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
TZ_CONFIG = f"""\
platform: rhosp
ssh_user: ostack-ro
nodes:
  - name: compute-0
    address: {ADDR0}
    log_timezone: "+07:00"
  - name: compute-1
    address: {ADDR1}
"""


def _tz_fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    _config(tmp_path, monkeypatch, TZ_CONFIG)
    fake = FakeRunner({ADDR0: ok(LOG_TZ), ADDR1: ok(b"")})
    monkeypatch.setattr(
        cli,
        "rhosp_adapter_factory",
        lambda cfg: RhospAdapter(cfg, runner=fake, now=lambda: TZ_NOW),
    )
    return fake


def test_log_timezone_text_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tz_fake(tmp_path, monkeypatch)
    result = _invoke([SVC])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("2026-11-29T02:44:05.325Z | compute-0 | nova-compute | ERROR | ")
    assert "one hour too old" not in result.stdout


def test_log_timezone_json_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _tz_fake(tmp_path, monkeypatch)
    result = _invoke([SVC, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert [r["timestamp"] for r in data["records"]] == ["2026-11-29T02:44:05.325Z"]
    assert data["records"][0]["request_ids"] == ["req-44444444-dddd-4eee-8fff-000000000004"]


def test_invalid_log_timezone_config_exits_without_echo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, TZ_CONFIG.replace('"+07:00"', EVIL))
    fake = _fake(monkeypatch, {})
    result = _invoke([SVC])
    assert result.exit_code == ERROR_EXIT
    assert "log_timezone" in result.output
    assert EVIL not in result.output
    assert fake.calls == []


# --------------------------------------------------------------------------
# placement-api (fixture tests/fixtures/rhosp/logs/placement.log)
# --------------------------------------------------------------------------

PLACEMENT_LOG = (LOGS / "placement.log").read_bytes()
PLACEMENT_REQ = "req-66666666-ffff-4aaa-8bbb-000000000006"
PLACEMENT_CONFIG = f"""\
platform: rhosp
ssh_user: ostack-ro
nodes:
  - name: controller-0
    address: {ADDR0}
"""


def _placement_fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> List[List[str]]:
    _config(tmp_path, monkeypatch, PLACEMENT_CONFIG)
    calls: List[List[str]] = []
    remote = f"grep-req placement-api {PLACEMENT_REQ}"

    def fake(argv: List[str]) -> RunResult:
        assert isinstance(argv, list)
        calls.append(argv)
        assert argv[-2:] == [ADDR0, remote]
        matching = [ln for ln in PLACEMENT_LOG.splitlines(True) if PLACEMENT_REQ.encode() in ln]
        return ok(b"".join(matching))

    monkeypatch.setattr(
        cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake, now=lambda: NOW)
    )
    return calls


def test_placement_req_id_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _placement_fake(tmp_path, monkeypatch)
    result = _invoke(["placement-api", "--req-id", PLACEMENT_REQ])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    lines = result.stdout.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("2026-01-15T10:10:40.517Z | controller-0 | placement-api | INFO | ")
    assert "GET /placement/allocation_candidates" in lines[0]
    assert "status: 400" in lines[0]


def test_placement_req_id_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _placement_fake(tmp_path, monkeypatch)
    result = _invoke(["placement-api", "--req-id", PLACEMENT_REQ, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["skipped"] == [] and data["errors"] == []
    [rec] = data["records"]
    assert rec["timestamp"] == "2026-01-15T10:10:40.517Z"
    assert (rec["node"], rec["service"], rec["level"]) == ("controller-0", "placement-api", "INFO")
    assert "status: 400" in rec["message"]
    assert "GET /placement/allocation_candidates" in rec["message"]
    assert rec["request_ids"] == [PLACEMENT_REQ]


def test_placement_fixture_is_scrubbed() -> None:
    text = PLACEMENT_LOG.decode("utf-8")
    assert len(text.splitlines()) >= 3
    assert "placement.requestlog" in text
    _assert_scrubbed(text, "placement.log")


# --------------------------------------------------------------------------
# --req-id without --since names the implicit 1h window (N-1)
# --------------------------------------------------------------------------

REQ_NONE = "req-99999999-ffff-4fff-8fff-000000000009"
NOTE = "no matching log lines in the last 1h; use --since to search older logs"


def test_default_window_note_constant() -> None:
    assert cli.DEFAULT_SINCE == "1h"
    assert cli.DEFAULT_WINDOW_NOTE == NOTE


def test_req_id_default_window_note_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    bad = RunResult(255, b"", b"refused token=hunter2")
    _fake(monkeypatch, {ADDR0: RunResult(1, b"", b""), ADDR1: bad})
    result = _invoke([SVC, "--req-id", REQ_NONE])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == f"({NOTE})"
    assert lines[1] == "skipped (no log): compute-0"
    assert lines[2].startswith("error: compute-1: ssh failed: refused")
    assert "(no matching log lines)" not in result.stdout
    assert "hunter2" not in result.output


def test_req_id_default_window_note_all_failed_exit_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch)
    bad = RunResult(255, b"", b"refused")
    _fake(monkeypatch, {ADDR0: bad, ADDR1: bad})
    result = _invoke([SVC, "--req-id", REQ_NONE])
    assert result.exit_code == ERROR_EXIT
    assert NOTE not in result.output


def test_req_id_default_window_note_absent_records(two_nodes: FakeRunner) -> None:
    result = _invoke([SVC, "--req-id", REQ_NONE])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [f"({NOTE})"]


def test_req_id_default_window_note_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, {ADDR0: RunResult(1, b"", b""), ADDR1: ok(b"")})
    result = _invoke([SVC, "--req-id", REQ_NONE, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "records": [],
        "skipped": ["compute-0"],
        "errors": [],
        "note": NOTE,
    }


@pytest.mark.parametrize(
    "args",
    [
        [SVC, "--req-id", REQ_NONE, "--since", "1h"],
        [SVC, "--req-id", REQ_NONE, "--since", "2d"],
        [SVC, "--since", "1h"],
        [SVC],
    ],
)
def test_no_note_with_explicit_since_or_without_req_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, {ADDR0: ok(b""), ADDR1: ok(b"")})
    text = _invoke(args)
    assert text.exit_code == 0, text.output
    assert text.stdout.splitlines() == ["(no matching log lines)"]
    assert "--since to search" not in text.stdout
    data = json.loads(_invoke([*args, "--json"]).stdout)
    assert set(data) == {"records", "skipped", "errors"}


def test_no_note_when_records_match(two_nodes: FakeRunner) -> None:
    text = _invoke([SVC, "--req-id", REQ3])
    assert text.exit_code == 0, text.output
    assert "Instance failed to spawn" in text.stdout
    assert "last 1h" not in text.stdout
    assert "no matching" not in text.stdout
    data = json.loads(_invoke([SVC, "--req-id", REQ3, "--json"]).stdout)
    assert data["records"]
    assert "note" not in data


def test_logs_text_and_json_note_helpers() -> None:
    empty = LogResult(records=[])
    assert cli._logs_text(empty, NOTE).splitlines() == [f"({NOTE})"]
    assert cli._logs_text(empty).splitlines() == ["(no matching log lines)"]
    assert cli._logs_json(empty, NOTE)["note"] == NOTE
    assert "note" not in cli._logs_json(empty)


class _RecordingAdapter:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def fetch_logs(self, service: str, **kwargs: Any) -> LogResult:
        self.calls.append({"service": service, **kwargs})
        return LogResult(records=[])


@pytest.mark.parametrize(
    "extra, expected",
    [
        ([], datetime.timedelta(hours=1)),
        (["--req-id", REQ_NONE], datetime.timedelta(hours=1)),
        (["--since", "2d"], datetime.timedelta(days=2)),
    ],
)
def test_adapter_receives_default_1h_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra: List[str],
    expected: datetime.timedelta,
) -> None:
    _config(tmp_path, monkeypatch)
    adapter = _RecordingAdapter()
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: adapter)
    result = _invoke([SVC, *extra])
    assert result.exit_code == 0, result.output
    assert len(adapter.calls) == 1
    assert adapter.calls[0]["since"] == expected


def test_req_id_validated_before_config_without_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    called = _factory_must_not_run(monkeypatch)
    result = _invoke([SVC, "--req-id", EVIL])
    assert result.exit_code == ERROR_EXIT
    assert "missing.yaml" not in result.stderr
    assert EVIL not in result.stderr
    assert called == []


def test_help_mentions_default_since() -> None:
    result = runner.invoke(app, ["logs", "--help"], terminal_width=200)
    assert result.exit_code == 0
    assert "Default: 1h." in " ".join(result.output.split())


# --------------------------------------------------------------------------
# Long log messages: MAX_LOG_MESSAGE_LEN, head and tail kept (N-5)
# --------------------------------------------------------------------------

SCHED_LONG_LOG = (LOGS / "nova-scheduler-long.log").read_bytes()
PLACEMENT_LONG_LOG = (LOGS / "placement-long.log").read_bytes()
LONG_TAIL = "status: 400 len: 123"


def _long_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: str, data: bytes
) -> List[List[str]]:
    _config(tmp_path, monkeypatch, PLACEMENT_CONFIG)
    calls: List[List[str]] = []

    def fake(argv: List[str]) -> RunResult:
        assert isinstance(argv, list)
        calls.append(argv)
        assert argv[-2:] == [ADDR0, f"grep-req {service} {PLACEMENT_REQ}"]
        return ok(data)

    monkeypatch.setattr(
        cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake, now=lambda: NOW)
    )
    return calls


@pytest.mark.parametrize(
    ("service", "data", "needles"),
    [
        (
            "nova-scheduler",
            SCHED_LONG_LOG,
            (
                "required_traits=set(['CUSTOM_FAKE_GPU_CLASS_A','HW_CPU_X86_AVX2'])",
                'Got 400: {"errors": [{"status": 400,',
                '"code": "placement.undefined_code"}]}.',
            ),
        ),
        (
            "placement-api",
            PLACEMENT_LONG_LOG,
            (
                "required=CUSTOM_FAKE_GPU_CLASS_A%2CHW_CPU_X86_AVX2",
                "root_required=%21COMPUTE_STATUS_DISABLED",
                '" status: 400 len: 233 microversion: 1.36',
            ),
        ),
    ],
)
def test_long_fixture_line_shown_whole(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    service: str,
    data: bytes,
    needles: Tuple[str, ...],
) -> None:
    _long_fake(tmp_path, monkeypatch, service, data)
    args = [service, "--req-id", PLACEMENT_REQ, "--since", "1h"]
    text = _invoke(args)
    assert text.exit_code == 0, text.output
    lines = text.stdout.splitlines()
    assert len(lines) == len(data.splitlines())
    long_line = max(lines, key=len)
    assert len(long_line.split(" | ", 4)[4]) > MAX_VALUE_LEN
    as_json = _invoke([*args, "--json"])
    assert as_json.exit_code == 0, as_json.output
    messages = [rec["message"] for rec in json.loads(as_json.stdout)["records"]]
    long_message = max(messages, key=len)
    assert long_line.endswith(" | " + long_message)
    for message in (long_line, long_message):
        assert "..." not in message
        for needle in needles:
            assert needle in message


def test_long_fixtures_are_scrubbed() -> None:
    for name, data in (
        ("nova-scheduler-long.log", SCHED_LONG_LOG),
        ("placement-long.log", PLACEMENT_LONG_LOG),
    ):
        text = data.decode("utf-8")
        assert max(len(line) for line in text.splitlines()) > 500
        _assert_scrubbed(text, name)


def test_very_long_message_keeps_head_and_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = f"2026-01-15 10:10:40.517 22 INFO placement.requestlog [{PLACEMENT_REQ}] "
    filler = "q" * (3000 - len(head) - len(LONG_TAIL) - 1)
    line = f"{head}HEADMARK {filler[9:]} {LONG_TAIL}\n".encode()
    _long_fake(tmp_path, monkeypatch, "placement-api", line)
    args = ["placement-api", "--req-id", PLACEMENT_REQ, "--since", "1h"]
    text = _invoke(args)
    assert text.exit_code == 0, text.output
    [out] = text.stdout.splitlines()
    message = out.split(" | ", 4)[4]
    as_json = _invoke([*args, "--json"])
    [rec] = json.loads(as_json.stdout)["records"]
    assert rec["message"] == message
    assert len(message) == MAX_LOG_MESSAGE_LEN
    assert message.startswith("placement.requestlog [")
    assert "HEADMARK" in message
    assert message.count(CLIP_MARKER) == 1
    assert message.endswith(" " + LONG_TAIL)
