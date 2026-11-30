"""Tests for `ostack cp-health` with `platform: rhoso` (CR status via oc).

No real oc or cluster: ``cli.rhoso_adapter_factory`` is replaced by a
``RhosoAdapter`` on a fake runner answering from the fictional fixtures in
tests/fixtures/rhoso/ (or from JSON built in the test).
"""

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import CP_MAX_LINES, ERROR_EXIT, app
from ostack_agent.detect import Detection
from ostack_agent.platform import rhoso
from ostack_agent.platform.base import RunResult
from ostack_agent.platform.rhoso import RhosoAdapter
from ostack_agent.readonly import ReadOnlyViolation
from ostack_agent.rhoso_status import CONTROLPLANE_KIND, NODESET_KIND

runner = CliRunner()

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhoso"
CP_READY = (FIXTURES / "controlplane_ready.json").read_bytes()
CP_NOT_READY = (FIXTURES / "controlplane_not_ready.json").read_bytes()
NS_MIXED = (FIXTURES / "nodesets_mixed.json").read_bytes()
MARKERS = ("SPEC-MARKER", "ANNOTATION-MARKER", "MANAGED-MARKER", "192.0.2.100")
SECRET = "zz9q-hunter"  # noqa: S105 - fake value, must never be printed

CONFIG_RHOSO = "platform: rhoso\n"


def _ready_cond(status: str = "True", **extra: str) -> Dict[str, str]:
    cond = {"type": "Ready", "status": status, "reason": "Ready", "message": "ok"}
    cond.update(extra)
    return cond


def _nodeset(name: str, ready: str = "True", deployed: bool = True, **extra: Any) -> Dict:
    status: Dict[str, Any] = {
        "conditions": [_ready_cond(ready)] + extra.get("conditions", []),
        "observedGeneration": 1,
        "deployed": deployed,
        "deployedVersion": "18.0.0-fictional.1",
    }
    return {
        "kind": "OpenStackDataPlaneNodeSet",
        "metadata": {"name": name, "generation": 1},
        "status": status,
    }


def _list(items: List[Dict]) -> bytes:
    return json.dumps({"kind": "List", "items": items}).encode()


NS_READY = _list([_nodeset("edpm-compute-0"), _nodeset("edpm-compute-1")])
CP_EMPTY = _list([])


class FakeOc:
    """Answers per kind (argv[2]) with a RunResult or raises."""

    def __init__(self, answers: Dict[str, Any]) -> None:
        self.answers = answers
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        self.calls.append(list(argv))
        answer = self.answers[argv[2]]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def ok(stdout: bytes) -> RunResult:
    return RunResult(0, stdout, b"")


def failed(stderr: bytes = b"Forbidden") -> RunResult:
    return RunResult(1, b"", stderr)


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, CONFIG_RHOSO)


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(path))


def _oc(monkeypatch: pytest.MonkeyPatch, cp: Any, ns: Any) -> FakeOc:
    fake = FakeOc({CONTROLPLANE_KIND: cp, NODESET_KIND: ns})
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda cfg: RhosoAdapter(runner=fake))
    return fake


def _no_rhosp(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(cfg: Any) -> None:
        raise AssertionError("RHOSP adapter must not be used for rhoso")

    monkeypatch.setattr(cli, "rhosp_adapter_factory", boom)


def _invoke(*args: str) -> Any:
    return runner.invoke(app, ["cp-health", *args])


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def test_rhoso_uses_cr_status_without_nodes(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _no_rhosp(monkeypatch)
    fake = _oc(monkeypatch, ok(CP_READY), ok(NS_READY))
    result = _invoke()
    assert result.exit_code == 0, result.output
    assert [argv[2] for argv in fake.calls] == [CONTROLPLANE_KIND, NODESET_KIND]
    assert all(argv[0] == "oc" and "--namespace=openstack" in argv for argv in fake.calls)
    lines = result.output.splitlines()
    assert lines[0] == "overall: OK"
    assert lines[1] == (
        "controlplane openstack | ready: yes | version: 18.0.0-fictional.1 | deployed: -"
    )
    assert lines[2] == (
        "nodeset edpm-compute-0 | ready: yes | version: 18.0.0-fictional.1 | deployed: yes"
    )
    assert len(lines) == 4


def test_default_factory_builds_rhoso_adapter() -> None:
    adapter = cli._default_rhoso_adapter(cli.Config(platform="rhoso"))
    assert isinstance(adapter, RhosoAdapter)


def test_node_option_rejected_before_runner(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _oc(monkeypatch, ok(CP_READY), ok(NS_READY))
    result = _invoke("--node", "controller-0")
    assert result.exit_code == ERROR_EXIT
    assert "--node is not supported for rhoso" in result.output
    assert "controller-0" not in result.output
    assert fake.calls == []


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


def _explicit_then_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cp: Any, ns: Any, *args: str
) -> Any:
    """Run with platform: rhoso, then auto + detected RHOSO; return both results."""
    _config(tmp_path, monkeypatch, CONFIG_RHOSO)
    explicit_calls = _detect_rhoso(monkeypatch)
    _no_rhosp(monkeypatch)
    explicit_fake = _oc(monkeypatch, cp, ns)
    explicit = _invoke(*args)
    assert explicit_calls == []
    _config(tmp_path, monkeypatch, AUTO_NO_NODES)
    auto_calls = _detect_rhoso(monkeypatch)
    auto_fake = _oc(monkeypatch, cp, ns)
    auto = _invoke(*args)
    assert auto_calls == ["auto"]
    assert auto_fake.calls == explicit_fake.calls
    return explicit, auto


@pytest.mark.parametrize("version", [None, "18.0.3"])
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
@pytest.mark.parametrize(
    "cp, ns",
    [
        (ok(CP_READY), ok(NS_READY)),
        (ok(CP_NOT_READY), ok(NS_MIXED)),
        (ok(CP_READY), failed(b"password=" + SECRET.encode())),
    ],
)
def test_auto_detected_rhoso_same_as_explicit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: Any,
    json_flag: List[str],
    cp: Any,
    ns: Any,
) -> None:
    explicit, auto = _explicit_then_auto(tmp_path, monkeypatch, cp, ns, *json_flag)
    assert auto.exit_code == explicit.exit_code
    assert auto.stdout == explicit.stdout
    assert auto.stderr == explicit.stderr
    assert auto.stdout != ""
    assert SECRET not in auto.output


def test_auto_detected_rhoso_with_nodes_ignores_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, AUTO_WITH_NODES)
    calls = _detect_rhoso(monkeypatch)
    _no_rhosp(monkeypatch)
    _oc(monkeypatch, ok(CP_READY), ok(NS_READY))
    result = _invoke()
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "overall: OK"
    assert calls == ["auto"]


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_auto_detected_rhoso_node_option_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_flag: List[str]
) -> None:
    _config(tmp_path, monkeypatch, AUTO_WITH_NODES)
    calls = _detect_rhoso(monkeypatch)
    built: List[Any] = []
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda config: built.append(config))
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda config: built.append(config))
    result = _invoke("--node", "ctl-EVIL-9", *json_flag)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {cli.RHOSO_NODE_NOT_SUPPORTED}\n"
    assert "ctl-EVIL-9" not in result.output
    assert built == []
    assert calls == ["auto"]


def test_auto_detected_rhoso_both_kinds_failed_same_as_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit, auto = _explicit_then_auto(
        tmp_path, monkeypatch, failed(b"password=" + SECRET.encode()), TimeoutError()
    )
    assert auto.exit_code == explicit.exit_code == ERROR_EXIT
    assert auto.stderr == explicit.stderr
    assert auto.stderr.splitlines()[0] == "ostack: all nodes failed"
    assert SECRET not in auto.output


def test_auto_detected_rhoso_guard_violation_not_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(argv: List[str], namespace: str) -> None:
        raise ReadOnlyViolation("refused " + " ".join(argv) + " EVIL-ARGV")

    monkeypatch.setattr(rhoso, "check_oc_argv", refuse)
    explicit, auto = _explicit_then_auto(tmp_path, monkeypatch, ok(CP_READY), ok(NS_READY))
    assert auto.exit_code == ERROR_EXIT
    assert auto.stderr == explicit.stderr == f"ostack: {cli.RHOSO_GUARD_REFUSED}\n"
    assert "EVIL-ARGV" not in auto.output


@pytest.mark.parametrize("platform", ["rhosp", "rhoso", "kolla"])
def test_explicit_platform_skips_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    _config(tmp_path, monkeypatch, f"platform: {platform}\n")
    calls = _detect_rhoso(monkeypatch)
    _oc(monkeypatch, ok(CP_READY), ok(NS_READY))
    _invoke()
    assert calls == []


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def test_controlplane_not_ready_degraded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(CP_NOT_READY), ok(NS_READY))
    result = _invoke()
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert lines[1].startswith("controlplane openstack | ready: no |")
    assert lines[2] == (
        "condition: Ready=False Error: "
        "OpenStackControlPlane Nova error occurred NovaAPI deployment not ready"
    )
    assert lines[3].startswith("condition: OpenStackControlPlaneNovaReady=False Error: ")
    assert lines[4].startswith("condition: OpenStackControlPlaneTelemetryReady=Unknown Init: ")


def test_nodesets_mixed_degraded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(CP_READY), ok(NS_MIXED))
    result = _invoke()
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "nodeset edpm-compute-1 | ready: no | version: - | deployed: no" in lines
    assert any(line.startswith("condition: DeploymentReady=False Error: ") for line in lines)


def test_one_kind_failed_not_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(CP_READY), failed(b"Forbidden: token=" + SECRET.encode()))
    result = _invoke()
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0] == "overall: UNKNOWN"
    assert lines[-1].startswith(f"error: {NODESET_KIND}: oc failed (exit 1)")
    assert SECRET not in result.output


def test_one_kind_failed_with_degraded_other(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(CP_NOT_READY), failed())
    result = _invoke()
    assert result.output.splitlines()[0] == "overall: DEGRADED"


@pytest.mark.parametrize(
    "cp, ns",
    [(CP_EMPTY, NS_READY), (CP_READY, CP_EMPTY)],
)
def test_empty_cr_list_not_ok(
    cfg: None, monkeypatch: pytest.MonkeyPatch, cp: bytes, ns: bytes
) -> None:
    _oc(monkeypatch, ok(cp), ok(ns))
    result = _invoke()
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0] == "overall: UNKNOWN"
    assert any(line.endswith(": none found") for line in lines)


def test_not_parsed_is_error_line(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(CP_READY), ok(b"this is not json"))
    result = _invoke()
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert lines[0] == "overall: UNKNOWN"
    assert f"error: {NODESET_KIND}: output not recognized" in lines
    assert "this is not json" not in result.output


def test_nothing_parsed_exits_1(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(b"[]"), ok(b"{}"))
    result = _invoke()
    assert result.exit_code == ERROR_EXIT
    lines = result.output.splitlines()
    assert lines[0] == "overall: UNKNOWN"
    assert f"error: {CONTROLPLANE_KIND}: output not recognized" in lines
    assert f"error: {NODESET_KIND}: output not recognized" in lines


def test_stale_cr_unknown(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    stale = _nodeset("edpm-compute-0")
    stale["metadata"]["generation"] = 2
    _oc(monkeypatch, ok(CP_READY), ok(_list([stale])))
    result = _invoke()
    lines = result.output.splitlines()
    assert lines[0] == "overall: UNKNOWN"
    assert lines[2].endswith("| stale")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_both_kinds_failed(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, failed(b"password=" + SECRET.encode()), TimeoutError())
    result = _invoke()
    assert result.exit_code == ERROR_EXIT
    lines = result.output.splitlines()
    assert lines[0] == "ostack: all nodes failed"
    assert lines[1].startswith(f"error: {CONTROLPLANE_KIND}: oc failed (exit 1)")
    assert lines[2] == f"error: {NODESET_KIND}: oc timed out after {rhoso.OC_TIMEOUT}s"
    assert "overall:" not in result.output
    assert SECRET not in result.output


def test_guard_violation_not_echoed(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(argv: List[str], namespace: str) -> None:
        raise ReadOnlyViolation("refused " + " ".join(argv) + " EVIL-ARGV")

    monkeypatch.setattr(rhoso, "check_oc_argv", refuse)
    fake = _oc(monkeypatch, ok(CP_READY), ok(NS_READY))
    result = _invoke()
    assert result.exit_code == ERROR_EXIT
    assert "refused by the read-only guard" in result.output
    assert "EVIL-ARGV" not in result.output
    assert "--namespace" not in result.output
    assert fake.calls == []


# ---------------------------------------------------------------------------
# Limits and redaction
# ---------------------------------------------------------------------------


def _many_conditions(n: int) -> List[Dict[str, str]]:
    return [
        {"type": f"Cond{i}Ready", "status": "False", "reason": "Error", "message": f"m{i}"}
        for i in range(n)
    ]


def test_many_crs_and_conditions_bounded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    items = [
        _nodeset(f"edpm-node-{i}", ready="False", deployed=False, conditions=_many_conditions(25))
        for i in range(40)
    ]
    _oc(monkeypatch, ok(CP_NOT_READY), ok(_list(items)))
    result = _invoke()
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert len(lines) <= CP_MAX_LINES
    assert lines[-1].startswith("... ") and lines[-1].endswith(" more")


def test_condition_and_item_markers(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    items = [_nodeset("edpm-node-0", ready="False", conditions=_many_conditions(25))]
    items += [_nodeset(f"edpm-node-{i}") for i in range(1, 34)]
    _oc(monkeypatch, ok(CP_READY), ok(_list(items)))
    result = _invoke("--json")
    data = json.loads(result.output)
    assert data["nodesets"]["items_omitted"] == 2
    assert data["nodesets"]["items"][0]["conditions_omitted"] == 6
    # Text: condition marker counts the shown-but-cut and omitted conditions.
    items = [_nodeset("edpm-node-0", ready="False", conditions=_many_conditions(25))]
    items += [_nodeset(f"edpm-node-{i}") for i in range(1, 3)]
    _oc(monkeypatch, ok(CP_READY), ok(_list(items)))
    lines = _invoke().output.splitlines()
    assert "condition: ... 24 more" in lines
    # Items marker with a short CR list beyond MAX_ITEMS.
    items = [_nodeset(f"edpm-node-{i}") for i in range(34)]
    _oc(monkeypatch, ok(CP_READY), ok(_list(items)))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: UNKNOWN"
    assert len(lines) <= CP_MAX_LINES


def test_errors_kept_when_cut(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    items = [_nodeset(f"edpm-node-{i}", ready="False") for i in range(32)]
    _oc(monkeypatch, failed(), ok(_list(items)))
    lines = _invoke().output.splitlines()
    assert len(lines) <= CP_MAX_LINES
    assert lines[-1].startswith(f"error: {CONTROLPLANE_KIND}: ")
    assert lines[-2].startswith("... ")


def test_redacted_text_and_json(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_msg = f"connect failed transport_url=rabbit://u:{SECRET}@rabbit password={SECRET}"
    ns = _nodeset("edpm-compute-0", ready="False")
    ns["status"]["conditions"][0]["message"] = secret_msg
    for args in ((), ("--json",)):
        _oc(monkeypatch, ok(CP_NOT_READY), ok(_list([ns])))
        result = _invoke(*args)
        assert SECRET not in result.output
        for marker in MARKERS:
            assert marker not in result.output


def test_json_shape(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(CP_NOT_READY), ok(NS_MIXED))
    result = _invoke("--json")
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert list(data) == ["overall", "platform", "controlplane", "nodesets", "errors"]
    assert data["overall"] == "DEGRADED"
    assert data["platform"] == "rhoso"
    assert data["errors"] == []
    cp = data["controlplane"]
    assert cp["verdict"] == "DEGRADED" and cp["parsed"] is True
    item = cp["items"][0]
    assert set(item) == {
        "name",
        "ready",
        "stale",
        "deployed_version",
        "deployed",
        "conditions_not_true",
        "conditions_omitted",
    }
    assert item["name"] == "openstack" and item["ready"] is False
    assert item["conditions_not_true"][0] == {
        "type": "Ready",
        "status": "False",
        "reason": "Error",
        "message": "OpenStackControlPlane Nova error occurred NovaAPI deployment not ready",
        "severity": "Warning",
    }
    assert [i["deployed"] for i in data["nodesets"]["items"]] == [True, False]
    for marker in MARKERS + ("spec", "annotations"):
        assert marker not in result.output


def test_json_errors(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _oc(monkeypatch, ok(CP_READY), ok(b"{}"))
    data = json.loads(_invoke("--json").output)
    assert data["overall"] == "UNKNOWN"
    assert data["nodesets"]["parsed"] is False
    assert data["errors"] == [{"kind": NODESET_KIND, "message": "output not recognized"}]
    _oc(monkeypatch, ok(CP_READY), failed())
    data = json.loads(_invoke("--json").output)
    assert data["nodesets"] is None
    assert data["errors"][0]["kind"] == NODESET_KIND
