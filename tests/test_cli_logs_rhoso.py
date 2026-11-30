"""Tests for `ostack logs` with `platform: rhoso` (pod logs via a guarded oc).

No real oc or cluster: ``cli.rhoso_adapter_factory`` is replaced by a
``RhosoAdapter`` on a strict fake runner that only answers the exact argv
built by ``oc_pods_argv``/``oc_logs_argv``; pod lists and logs are the
fictional fixtures in tests/fixtures/rhoso/ (or built here).
"""

import datetime
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import (
    DEFAULT_WINDOW_NOTE,
    ERROR_EXIT,
    LOG_MAX_LINES,
    RHOSO_LOGS_GUARD_REFUSED,
    app,
)
from ostack_agent.detect import Detection
from ostack_agent.platform import rhoso
from ostack_agent.platform.base import LogResult, RunResult
from ostack_agent.platform.rhoso import RhosoAdapter, oc_logs_argv, oc_pods_argv
from ostack_agent.platform.rhosp import SERVICES as RHOSP_SERVICES
from ostack_agent.readonly import ReadOnlyViolation
from ostack_agent.rhoso_pods import LOG_SOURCES, MAX_LOG_PODS

runner = CliRunner()

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhoso"
PODS_JSON = (FIXTURES / "pods_nova_api.json").read_bytes()
LOG0 = (FIXTURES / "logs" / "nova-api-0.log").read_bytes()
LOG1 = (FIXTURES / "logs" / "nova-api-1.log").read_bytes()
FIXTURE_SECRETS = ("FAKEpass123", "FAKE-not-a-secret")
EVIL = "evil-INPUT-zz9"

NOW = datetime.datetime(2026, 1, 15, 11, 0, 0, tzinfo=datetime.timezone.utc)
HOUR = datetime.timedelta(hours=1)
SVC = "nova-api"
CONTAINER = "nova-api-log"
REQ_A = "req-aaaaaaaa-1111-4222-8333-000000000001"
REQ_NONE = "req-99999999-9999-4999-8999-999999999999"

CONFIG_RHOSO = "platform: rhoso\n"

LOG_LINE_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z \| nova-api-[01] \| nova-api \| "
    r"(INFO|WARNING|ERROR|DEBUG) \| .+"
)


def ok(stdout: bytes) -> RunResult:
    return RunResult(0, stdout, b"")


def failed(stderr: bytes = b"boom") -> RunResult:
    return RunResult(1, b"", stderr)


class StrictOc:
    """Answers only the exact argv of ``oc_pods_argv``/``oc_logs_argv``."""

    def __init__(
        self,
        pods: Any,
        logs: Dict[str, Any],
        service: str = SVC,
        since: datetime.timedelta = HOUR,
        container: str = CONTAINER,
    ) -> None:
        self.answers: Dict[Tuple[str, ...], Any] = {tuple(oc_pods_argv(service)): pods}
        for pod, answer in logs.items():
            self.answers[tuple(oc_logs_argv(pod, container, since))] = answer
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        assert isinstance(argv, list)
        self.calls.append(list(argv))
        key = tuple(argv)
        assert key in self.answers, "unexpected oc argv"
        answer = self.answers[key]
        if isinstance(answer, BaseException):
            raise answer
        return answer  # type: ignore[no-any-return]


def pod_list(*names: str, containers: Sequence[str] = (CONTAINER,)) -> bytes:
    items = [
        {
            "kind": "Pod",
            "metadata": {"name": name},
            "spec": {"containers": [{"name": c} for c in containers]},
            "status": {"phase": "Running"},
        }
        for name in names
    ]
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": items}).encode()


def synthetic(count: int) -> bytes:
    lines = [
        f"2026-01-15 10:{i // 60:02d}:{i % 60:02d}.000 1 INFO nova.api [-] line {i:03d}"
        for i in range(count)
    ]
    return ("\n".join(lines) + "\n").encode()


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, CONFIG_RHOSO)


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(path))


def _no_rhosp(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(cfg: Any) -> Any:
        raise AssertionError("RHOSP adapter must not be built for rhoso")

    monkeypatch.setattr(cli, "rhosp_adapter_factory", refuse)


def _install(monkeypatch: pytest.MonkeyPatch, fake: StrictOc) -> List[Any]:
    """Factory on ``fake``; returns the list of configs it was called with."""
    built: List[Any] = []

    def factory(config: Any) -> RhosoAdapter:
        built.append(config)
        return RhosoAdapter(runner=fake, now=lambda: NOW)

    monkeypatch.setattr(cli, "rhoso_adapter_factory", factory)
    _no_rhosp(monkeypatch)
    return built


def _fixture_oc(
    monkeypatch: pytest.MonkeyPatch, since: datetime.timedelta = HOUR, **logs: Any
) -> StrictOc:
    answers: Dict[str, Any] = {"nova-api-0": ok(LOG0), "nova-api-1": ok(LOG1)}
    answers.update({name.replace("_", "-"): value for name, value in logs.items()})
    fake = StrictOc(ok(PODS_JSON), answers, since=since)
    _install(monkeypatch, fake)
    return fake


def _invoke(*args: str) -> Any:
    return runner.invoke(app, ["logs", *args])


def _no_secrets(text: str) -> None:
    for secret in FIXTURE_SECRETS:
        assert secret not in text


# --------------------------------------------------------------------------
# Happy path (criteria 1 and 4)
# --------------------------------------------------------------------------


def test_text_default_window_exact_argv(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fixture_oc(monkeypatch)
    result = _invoke(SVC)
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert fake.calls == [
        oc_pods_argv(SVC),
        oc_logs_argv("nova-api-0", CONTAINER, HOUR),
        oc_logs_argv("nova-api-1", CONTAINER, HOUR),
    ]
    lines = result.stdout.splitlines()
    records = [line for line in lines if LOG_LINE_RE.fullmatch(line)]
    assert len(records) == 6  # 2 traceback continuation lines follow the ERROR record
    # 09:30 is outside the default 1h window; the traceback lines follow
    # their record (continuation lines keep the record's node and time).
    assert lines[0].startswith("2026-01-15T10:05:00.100Z | nova-api-0 | nova-api | INFO |")
    assert lines[1].startswith("2026-01-15T10:05:00.500Z | nova-api-1 | nova-api | INFO |")
    assert lines[2].startswith("2026-01-15T10:05:01.000Z | nova-api-0 | nova-api | ERROR |")
    assert lines[-1].startswith("2026-01-15T10:08:00.000Z | nova-api-0 |")
    assert "older than the cutoff" not in result.stdout
    _no_secrets(result.output)
    assert "password=***" in result.stdout


def test_req_id_and_since(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    two_hours = datetime.timedelta(hours=2)
    fake = _fixture_oc(monkeypatch, since=two_hours)
    result = _invoke(SVC, "--req-id", REQ_A, "--since", "2h")
    assert result.exit_code == 0, result.output
    assert fake.calls[1:] == [
        oc_logs_argv("nova-api-0", CONTAINER, two_hours),
        oc_logs_argv("nova-api-1", CONTAINER, two_hours),
    ]
    lines = result.stdout.splitlines()
    assert [line.split(" | ")[1] for line in lines] == ["nova-api-0"] * 4 + ["nova-api-1"]
    assert lines[0].startswith("2026-01-15T10:05:00.100Z | nova-api-0 | nova-api | INFO |")
    assert lines[-1].startswith("2026-01-15T10:07:00.000Z | nova-api-1 | nova-api | WARNING |")
    assert "req-bbbbbbbb" not in result.stdout
    assert "req-cccccccc" not in result.stdout


def test_json_output(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture_oc(monkeypatch)
    result = _invoke(SVC, "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert set(data) == {"records", "skipped", "errors"}
    assert {r["node"] for r in data["records"]} == {"nova-api-0", "nova-api-1"}
    assert {r["service"] for r in data["records"]} == {SVC}
    assert data["skipped"] == [] and data["errors"] == []
    _no_secrets(result.output)


def test_no_nodes_needed_and_config_passed_to_factory(
    cfg: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = StrictOc(ok(PODS_JSON), {"nova-api-0": ok(LOG0), "nova-api-1": ok(LOG1)})
    built = _install(monkeypatch, fake)
    result = _invoke(SVC)
    assert result.exit_code == 0, result.output
    assert len(built) == 1
    assert built[0].platform == "rhoso"
    assert built[0].nodes == ()


def test_adapter_called_with_parsed_arguments(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[Dict[str, Any]] = []

    class Recorder:
        def fetch_logs(self, service: str, **kwargs: Any) -> Any:
            seen.append({"service": service, **kwargs})
            return LogResult()

    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda config: Recorder())
    _no_rhosp(monkeypatch)
    result = _invoke("keystone", "--req-id", REQ_A, "--since", "30m")
    assert result.exit_code == 0, result.output
    assert seen == [
        {
            "service": "keystone",
            "since": datetime.timedelta(minutes=30),
            "req_id": REQ_A,
            "node": None,
        }
    ]


def test_truncation_keeps_newest(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = StrictOc(ok(pod_list("nova-api-0")), {"nova-api-0": ok(synthetic(60))})
    _install(monkeypatch, fake)
    lines = _invoke(SVC).stdout.splitlines()
    assert len(lines) == LOG_MAX_LINES
    assert lines[0] == f"... {60 - (LOG_MAX_LINES - 1)} earlier lines omitted"
    assert lines[-1].endswith(" line 059")
    data = json.loads(_invoke(SVC, "--json").stdout)
    assert len(data["records"]) == 60


def test_default_window_note_text_and_json(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture_oc(monkeypatch)
    result = _invoke(SVC, "--req-id", REQ_NONE)
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [f"({DEFAULT_WINDOW_NOTE})"]
    data = json.loads(_invoke(SVC, "--req-id", REQ_NONE, "--json").stdout)
    assert data["records"] == []
    assert data["note"] == DEFAULT_WINDOW_NOTE


def test_no_note_with_explicit_since(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture_oc(monkeypatch)
    result = _invoke(SVC, "--req-id", REQ_NONE, "--since", "1h")
    assert result.stdout.splitlines() == ["(no matching log lines)"]


# --------------------------------------------------------------------------
# skipped / partial failure / omitted pods (criteria 4 and 5)
# --------------------------------------------------------------------------


def test_skipped_pod_and_partial_failure(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    pods = json.loads(pod_list("nova-api-0", "nova-api-1"))
    pods["items"].append(
        {
            "kind": "Pod",
            "metadata": {"name": "nova-api-db-sync"},
            "spec": {"containers": [{"name": "other"}]},
            "status": {"phase": "Succeeded"},
        }
    )
    fake = StrictOc(
        ok(json.dumps(pods).encode()),
        {"nova-api-0": ok(LOG0), "nova-api-1": failed(b"password=FAKEpass123 denied")},
    )
    _install(monkeypatch, fake)
    result = _invoke(SVC)
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[-2] == "skipped (no log): nova-api-db-sync"
    assert lines[-1].startswith("error: nova-api-1: oc logs failed (exit 1)")
    _no_secrets(result.output)
    data = json.loads(_invoke(SVC, "--json").stdout)
    assert data["skipped"] == ["nova-api-db-sync"]
    assert data["errors"][0]["node"] == "nova-api-1"
    _no_secrets(json.dumps(data))


def test_pods_over_limit_reported(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"nova-api-{i:02d}" for i in range(MAX_LOG_PODS + 3)]
    fake = StrictOc(ok(pod_list(*names)), {name: ok(b"") for name in names[:MAX_LOG_PODS]})
    _install(monkeypatch, fake)
    result = _invoke(SVC)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        "(no matching log lines)",
        f"error: pods: 3 more pods not read (limit {MAX_LOG_PODS})",
    ]
    assert len(fake.calls) == 1 + MAX_LOG_PODS


def test_many_failing_pods_bounded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"nova-api-{i}" for i in range(8)]
    answers: Dict[str, Any] = {name: failed() for name in names}
    answers["nova-api-0"] = ok(LOG0)
    _install(monkeypatch, StrictOc(ok(pod_list(*names)), answers))
    lines = _invoke(SVC).stdout.splitlines()
    # 7 failed pods: 4 shown, the 5th line counts the rest.
    assert lines[-1] == "error: 3 more pods failed"
    assert sum(line.startswith("error: ") for line in lines) == 5


# --------------------------------------------------------------------------
# Failures (criterion 5)
# --------------------------------------------------------------------------


def test_pod_list_failure_exit_1(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = StrictOc(failed(b"forbidden token=FAKEtoken0000"), {})
    _install(monkeypatch, fake)
    result = _invoke(SVC)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr.startswith("ostack: oc get pods failed (exit 1)")
    assert "FAKEtoken0000" not in result.stderr
    assert len(fake.calls) == 1


def test_pod_list_not_recognized(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, StrictOc(ok(b"not json"), {}))
    result = _invoke(SVC, "--json")
    assert result.exit_code == ERROR_EXIT
    assert result.stderr == "ostack: pod list not recognized\n"


def test_all_pods_failed(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fixture_oc(
        monkeypatch,
        nova_api_0=failed(b"transport_url=rabbit://u:FAKE-not-a-secret@192.0.2.10"),
        nova_api_1=TimeoutError(),
    )
    result = _invoke(SVC)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert lines[0] == "ostack: all pods failed"
    assert lines[1].startswith("error: nova-api-0: oc logs failed (exit 1)")
    assert lines[2] == f"error: nova-api-1: oc timed out after {rhoso.OC_TIMEOUT}s"
    assert "all nodes failed" not in result.stderr
    _no_secrets(result.output)


def test_all_many_pods_failed_overflow_says_pods(
    cfg: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = [f"nova-api-{i}" for i in range(7)]
    _install(monkeypatch, StrictOc(ok(pod_list(*names)), {name: failed() for name in names}))
    lines = _invoke(SVC).stderr.splitlines()
    assert lines[0] == "ostack: all pods failed"
    assert lines[-1] == "error: 3 more pods failed"


def test_guard_violation_not_echoed(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(argv: List[str], namespace: str) -> None:
        raise ReadOnlyViolation("refused " + " ".join(argv) + " EVIL-ARGV")

    fake = _fixture_oc(monkeypatch)  # builds its argv before the guard is patched
    monkeypatch.setattr(rhoso, "check_oc_argv", refuse)
    result = _invoke(SVC)
    assert result.exit_code == ERROR_EXIT
    assert result.stderr == f"ostack: {RHOSO_LOGS_GUARD_REFUSED}\n"
    assert "EVIL-ARGV" not in result.output
    assert fake.calls == []


# --------------------------------------------------------------------------
# Validation before oc (criterion 2)
# --------------------------------------------------------------------------


def _factory_must_not_run(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    called: List[Any] = []
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda config: called.append(config))
    _no_rhosp(monkeypatch)
    return called


@pytest.mark.parametrize(
    "args, message",
    [
        (["nova-compute"], "no EDPM nodes configured (role 'edpm')"),
        (["ovn-controller"], "unknown service for rhoso"),
        ([EVIL], "unknown service for rhoso"),
        ([SVC, "--req-id", EVIL], "invalid request id"),
        ([SVC, "--since", EVIL], "--since"),
        ([SVC, "--since", "31d"], "30d"),
        ([SVC, "--node", EVIL], "--node is not supported for rhoso"),
        ([SVC, "--node", "compute-0"], "--node is not supported for rhoso"),
    ],
)
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_invalid_input_rejected_before_oc(
    cfg: None,
    monkeypatch: pytest.MonkeyPatch,
    args: List[str],
    message: str,
    json_flag: List[str],
) -> None:
    called = _factory_must_not_run(monkeypatch)
    result = _invoke(*args, *json_flag)
    assert result.exit_code == ERROR_EXIT
    assert called == []
    assert result.stdout == ""
    assert result.stderr.startswith("ostack: ")
    assert message in result.stderr
    assert EVIL not in result.stderr
    assert "compute-0" not in result.stderr
    assert "Traceback" not in result.output


def test_unknown_service_lists_rhoso_services(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _factory_must_not_run(monkeypatch)
    result = _invoke("ovn-controller")
    assert result.stderr == (
        "ostack: unknown service for rhoso; expected one of: "
        + ", ".join(list(LOG_SOURCES) + ["nova-compute"])
        + "\n"
    )


def test_rhosp_service_validation_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, "platform: rhosp\nnodes:\n  - name: c0\n    address: x\n")
    result = _invoke(EVIL)
    assert result.exit_code == ERROR_EXIT
    assert result.stderr == (
        "ostack: unknown service; expected one of: " + ", ".join(RHOSP_SERVICES) + "\n"
    )


# --------------------------------------------------------------------------
# Platforms (criterion 6)
# --------------------------------------------------------------------------


# platform: auto + detector "rhoso" takes the same path as platform: rhoso.

AUTO_NO_NODES = "platform: auto\n"
AUTO_WITH_NODES = "platform: auto\nnodes:\n  - name: c0\n    address: 192.0.2.1\n"


def _detect_rhoso(monkeypatch: pytest.MonkeyPatch, version: Any = None) -> List[Any]:
    """Counting detector that reports RHOSO; returns the list of calls."""
    calls: List[Any] = []

    def detector(config: Any) -> Detection:
        calls.append(config.platform)
        return Detection(platform="rhoso", source="detected", version=version)

    monkeypatch.setattr(cli, "platform_detector", detector)
    return calls


def _run_both(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str], setup: Any
) -> Tuple[Any, Any, List[Any]]:
    """Run ``args`` with platform: rhoso, then with auto + detected RHOSO."""
    _config(tmp_path, monkeypatch, CONFIG_RHOSO)
    explicit_calls = _detect_rhoso(monkeypatch)
    setup()
    explicit = _invoke(*args)
    assert explicit_calls == []
    _config(tmp_path, monkeypatch, AUTO_NO_NODES)
    auto_calls = _detect_rhoso(monkeypatch)
    setup()
    auto = _invoke(*args)
    return explicit, auto, auto_calls


@pytest.mark.parametrize("version", [None, "18.0.3", "19.1"])
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_auto_detected_rhoso_same_as_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: Any, json_flag: List[str]
) -> None:
    _config(tmp_path, monkeypatch, CONFIG_RHOSO)
    explicit_fake = StrictOc(ok(PODS_JSON), {"nova-api-0": ok(LOG0), "nova-api-1": ok(LOG1)})
    _install(monkeypatch, explicit_fake)
    explicit = _invoke(SVC, "--since", "1h", *json_flag)

    _config(tmp_path, monkeypatch, AUTO_NO_NODES)
    calls = _detect_rhoso(monkeypatch, version)
    auto_fake = StrictOc(ok(PODS_JSON), {"nova-api-0": ok(LOG0), "nova-api-1": ok(LOG1)})
    auto_built = _install(monkeypatch, auto_fake)  # RHOSP factory refuses
    auto = _invoke(SVC, "--since", "1h", *json_flag)

    assert explicit.exit_code == 0, explicit.output
    assert auto.exit_code == 0, auto.output
    assert auto.stdout == explicit.stdout
    assert auto.stderr == explicit.stderr == ""
    assert auto_fake.calls == explicit_fake.calls
    assert calls == ["auto"]
    assert len(auto_built) == 1 and auto_built[0].nodes == ()
    _no_secrets(auto.output)


def test_auto_detected_rhoso_with_nodes_ignores_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, AUTO_WITH_NODES)
    calls = _detect_rhoso(monkeypatch)
    _fixture_oc(monkeypatch)
    result = _invoke(SVC)
    assert result.exit_code == 0, result.output
    assert calls == ["auto"]


@pytest.mark.parametrize(
    "args, expected",
    [
        (["nova-compute"], "ostack: no EDPM nodes configured (role 'edpm')"),
        (["nova-compute", "--node", "c0"], "ostack: ostack logs: node is not an EDPM node"),
        (["nova-compute", "--node", EVIL], "ostack: unknown node (not listed in config nodes)"),
        ([EVIL], "ostack: unknown service for rhoso; expected one of: "),
        ([SVC, "--node", EVIL], f"ostack: {cli.RHOSO_NODE_NOT_SUPPORTED}\n"),
        ([SVC, "--node", "c0"], f"ostack: {cli.RHOSO_NODE_NOT_SUPPORTED}\n"),
    ],
)
def test_auto_detected_rhoso_rejects_before_oc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str], expected: str
) -> None:
    _config(tmp_path, monkeypatch, AUTO_WITH_NODES)
    calls = _detect_rhoso(monkeypatch)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke(*args)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr.startswith(expected)
    assert EVIL not in result.stderr
    assert called == []
    assert calls == ["auto"]


@pytest.mark.parametrize(
    "args",
    [
        [SVC, "--req-id", EVIL],
        [SVC, "--since", EVIL],
        [SVC, "--since", "31d"],
    ],
)
def test_auto_invalid_args_rejected_before_config_and_detector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    def no_config() -> Any:
        raise AssertionError("config must not be read")

    monkeypatch.setattr(cli, "load_config", no_config)
    calls = _detect_rhoso(monkeypatch)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke(*args)
    assert result.exit_code == ERROR_EXIT
    assert EVIL not in result.stderr
    assert calls == [] and called == []


def test_auto_detected_rhoso_all_pods_failed_same_as_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def setup() -> None:
        _fixture_oc(
            monkeypatch,
            nova_api_0=failed(b"transport_url=rabbit://u:FAKE-not-a-secret@192.0.2.10"),
            nova_api_1=TimeoutError(),
        )

    explicit, auto, calls = _run_both(tmp_path, monkeypatch, [SVC], setup)
    assert auto.exit_code == explicit.exit_code == ERROR_EXIT
    assert auto.stderr == explicit.stderr
    assert auto.stderr.splitlines()[0] == "ostack: all pods failed"
    assert calls == ["auto"]
    _no_secrets(auto.output)


def test_auto_detected_rhoso_guard_violation_not_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(argv: List[str], namespace: str) -> None:
        raise ReadOnlyViolation("refused " + " ".join(argv) + " EVIL-ARGV")

    fakes: List[StrictOc] = []
    real_guard = rhoso.check_oc_argv

    def setup() -> None:
        # The argv builders are guarded too: build the fake with the real guard.
        monkeypatch.setattr(rhoso, "check_oc_argv", real_guard)
        fakes.append(_fixture_oc(monkeypatch))
        monkeypatch.setattr(rhoso, "check_oc_argv", refuse)

    explicit, auto, calls = _run_both(tmp_path, monkeypatch, [SVC], setup)
    assert auto.exit_code == ERROR_EXIT
    assert auto.stderr == explicit.stderr == f"ostack: {RHOSO_LOGS_GUARD_REFUSED}\n"
    assert "EVIL-ARGV" not in auto.output
    assert all(fake.calls == [] for fake in fakes)
    assert calls == ["auto"]


@pytest.mark.parametrize("platform", ["rhosp", "rhoso", "kolla"])
def test_explicit_platform_skips_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    _config(tmp_path, monkeypatch, f"platform: {platform}\nnodes:\n  - name: c0\n    address: x\n")
    calls = _detect_rhoso(monkeypatch)
    _factory_must_not_run(monkeypatch)
    _invoke(SVC, "--node", "c9")  # refused after the platform is known
    assert calls == []


def test_kolla_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: kolla\nnodes:\n  - name: c0\n    address: x\n")
    called = _factory_must_not_run(monkeypatch)
    result = _invoke(SVC)
    assert result.exit_code == ERROR_EXIT
    assert "platform not supported yet" in result.stderr
    assert called == []


# --------------------------------------------------------------------------
# Help and README (criteria 3 and 7)
# --------------------------------------------------------------------------


def test_help_lists_services_per_platform() -> None:
    result = runner.invoke(app, ["logs", "--help"], terminal_width=300)
    assert result.exit_code == 0
    # Help text wraps at hyphens ("nova- conductor"); undo that.
    flat = re.sub(r"(\w)- (\w)", r"\1-\2", " ".join(result.output.split()))
    assert "differs per platform" in flat
    rhosp_part, rhoso_part = flat.split("RHOSO (platform: rhoso): control plane pods:", 1)
    for service in RHOSP_SERVICES:
        assert service in rhosp_part
    pods_part, edpm_part = rhoso_part.split("; EDPM nodes (config role edpm, over ssh):", 1)
    for service in LOG_SOURCES:
        assert service in pods_part
    assert "nova-compute" not in pods_part
    assert edpm_part.split(".", 1)[0].strip() == "nova-compute"
    assert "RHOSO: only for EDPM services, on a node with role edpm" in flat


def _readme_rhoso_section() -> str:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    start = text.index("## RHOSO 18 (preview)")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def test_readme_documents_rhoso_logs() -> None:
    section = _readme_rhoso_section()
    flat = " ".join(section.split())
    assert "### `ostack logs` on RHOSO" in section
    assert re.search(r"\$ ostack logs nova-api --req-id req-[0-9a-f-]{36} --since 2h", section)
    for service in LOG_SOURCES:
        assert f"`{service}`" in section
    assert "not verified in a lab" in flat.lower()
    assert "`ostack logs` and `ostack node` are not available for RHOSO" not in flat
    assert "--node" in flat


def test_readme_rhoso_logs_example_is_scrubbed() -> None:
    section = _readme_rhoso_section()
    _no_secrets(section)
    for ip in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", section):
        assert ip.startswith(("192.0.2.", "198.51.100.", "203.0.113.")), ip
