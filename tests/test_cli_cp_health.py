"""Tests for `ostack cp-health` (RHOSP).

No real ssh: ``cli.rhosp_adapter_factory`` is replaced either by a fake
adapter that returns a prepared ``CpHealthResult`` or by a ``RhospAdapter``
on a fake runner answering from tests/fixtures/rhosp/cp/.
"""

import dataclasses
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import CP_MAX_LINES, ERROR_EXIT, app
from ostack_agent.cphealth import (
    KEY_BUNDLES,
    BundleSummary,
    Capped,
    ContainerStatus,
    PacemakerStatus,
)
from ostack_agent.detect import Detection
from ostack_agent.output import MAX_VALUE_LEN
from ostack_agent.platform import rhosp
from ostack_agent.platform.base import CpHealthResult, NodeError, PlatformError
from ostack_agent.platform.rhosp import RhospAdapter, RunResult

runner = CliRunner()

CP = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "cp"
SECRET = "zz9q"  # noqa: S105 - fake value, must never be printed
EVIL = "evil-INPUT-zz9"

CONFIG = """\
platform: rhosp
ssh_user: ostack-ro
nodes:
  - name: controller-0
    address: 192.0.2.10
    roles: [controller]
  - name: controller-1
    address: 192.0.2.11
    roles: [controller]
  - name: compute-0
    address: 192.0.2.20
    roles: [compute]
"""
NO_CONTROLLERS = """\
platform: rhosp
nodes:
  - name: compute-0
    address: 192.0.2.20
    roles: [compute]
"""
CONTROLLERS = ("controller-0", "controller-1")


def _healthy_pacemaker() -> PacemakerStatus:
    return PacemakerStatus(
        parsed=True,
        quorum=True,
        dc="controller-1",
        online=Capped(CONTROLLERS),
        bundles=tuple(BundleSummary(name=b, total=2, healthy=2) for b in KEY_BUNDLES),
    )


def _healthy_containers() -> ContainerStatus:
    return ContainerStatus(total=10, running=10)


def _ok_result(**changes: Any) -> CpHealthResult:
    base = CpHealthResult(
        pacemaker=_healthy_pacemaker(),
        pacemaker_node="controller-0",
        containers_by_node=tuple((n, _healthy_containers()) for n in CONTROLLERS),
    )
    return dataclasses.replace(base, **changes)


def _pcmk(**changes: Any) -> CpHealthResult:
    return _ok_result(pacemaker=dataclasses.replace(_healthy_pacemaker(), **changes))


def _ctr(**changes: Any) -> CpHealthResult:
    bad = dataclasses.replace(_healthy_containers(), **changes)
    return _ok_result(
        containers_by_node=(("controller-0", _healthy_containers()), ("controller-1", bad))
    )


class FakeAdapter:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: List[Optional[str]] = []

    def cp_health(self, node: Optional[str] = None) -> CpHealthResult:
        self.calls.append(node)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = CONFIG) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)


def _fake(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> FakeAdapter:
    fake = FakeAdapter(outcome)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: fake)
    return fake


def _invoke(*args: str) -> Any:
    return runner.invoke(app, ["cp-health", *args])


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


def test_all_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch, _ok_result())
    result = _invoke()
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: OK"
    assert (
        lines[1] == "pacemaker (from controller-0): quorum yes | dc controller-1 | maintenance no"
    )
    assert lines[2] == "nodes: online controller-0,controller-1 | offline - | standby - | other -"
    assert lines[3] == "galera-bundle: 2/2 healthy"
    assert lines[-2:] == [
        "containers controller-0: running 10/10",
        "containers controller-1: running 10/10",
    ]
    assert fake.calls == [None]


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param(_pcmk(quorum=False), id="no-quorum"),
        pytest.param(_pcmk(quorum=None), id="quorum-unknown"),
        pytest.param(_pcmk(maintenance_mode=True), id="maintenance"),
        pytest.param(_pcmk(offline=Capped(("controller-1",))), id="offline"),
        pytest.param(_pcmk(standby=Capped(("controller-1",))), id="standby"),
        pytest.param(_pcmk(other=Capped(("controller-1 pending",))), id="other-node"),
        pytest.param(_pcmk(missing_bundles=("galera-bundle",)), id="missing-bundle"),
        pytest.param(
            _pcmk(
                bundles=(
                    BundleSummary("galera-bundle", 3, 2, Capped(("galera-bundle-2 Stopped",))),
                )
            ),
            id="bundle-unhealthy",
        ),
        pytest.param(_pcmk(stopped_resources=Capped(("ip-x Stopped",))), id="stopped"),
        pytest.param(_pcmk(failed_actions=Capped(("x_monitor_0 on c0",))), id="failed-action"),
        pytest.param(_pcmk(failed_fencing=Capped(("reboot of c1 failed",))), id="fencing"),
        pytest.param(_ctr(unhealthy=Capped(("nova_api",))), id="ctr-unhealthy"),
        pytest.param(_ctr(exited_nonzero=Capped(("nova_api",))), id="ctr-exited"),
        pytest.param(_ctr(other=Capped(("nova_api Created",))), id="ctr-other"),
        pytest.param(_ctr(malformed=1), id="ctr-malformed"),
        pytest.param(_ctr(total=0, running=0), id="ctr-none"),
        pytest.param(_ctr(truncated=True), id="ctr-truncated"),
        pytest.param(_pcmk(truncated=True), id="pcmk-truncated"),
        pytest.param(_pcmk(online=Capped()), id="no-online-node"),
        pytest.param(
            _pcmk(
                bundles=tuple(
                    BundleSummary(
                        name=b,
                        total=0 if b == "galera-bundle" else 2,
                        healthy=0 if b == "galera-bundle" else 2,
                    )
                    for b in KEY_BUNDLES
                )
            ),
            id="key-bundle-empty",
        ),
        pytest.param(
            _pcmk(bundles_omitted=3, bundles_omitted_unhealthy=1), id="hidden-bundle-unhealthy"
        ),
        pytest.param(
            _ok_result(containers_by_node=(("controller-0", _healthy_containers()),)),
            id="ctr-missing-for-target",
        ),
        pytest.param(
            _ok_result(errors=(NodeError("controller-1", "pacemaker: ssh failed"),)),
            id="errors",
        ),
    ],
)
def test_degraded(cfg: None, monkeypatch: pytest.MonkeyPatch, outcome: CpHealthResult) -> None:
    _fake(monkeypatch, outcome)
    result = _invoke()
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "overall: DEGRADED"


@pytest.mark.parametrize(
    "outcome, line",
    [
        (_ok_result(pacemaker=None, pacemaker_node=None), "pacemaker: unavailable"),
        (
            _ok_result(pacemaker=PacemakerStatus(parsed=False)),
            "pacemaker (from controller-0): unrecognized output",
        ),
    ],
)
def test_unknown_with_containers_exits_0(
    cfg: None, monkeypatch: pytest.MonkeyPatch, outcome: CpHealthResult, line: str
) -> None:
    _fake(monkeypatch, outcome)
    result = _invoke()
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[:2] == ["overall: UNKNOWN", line]
    assert not any(x.startswith("nodes:") for x in lines)


@pytest.mark.parametrize("json_out", [False, True])
def test_unknown_without_containers_exits_1_but_prints(
    cfg: None, monkeypatch: pytest.MonkeyPatch, json_out: bool
) -> None:
    outcome = CpHealthResult(
        pacemaker=PacemakerStatus(parsed=False),
        pacemaker_node="controller-1",
        errors=(
            NodeError("controller-0", "pacemaker: unrecognized crm_mon output"),
            NodeError("controller-1", "pacemaker: unrecognized crm_mon output"),
            NodeError("controller-0", "containers: ssh failed: timeout"),
            NodeError("controller-1", "containers: ssh failed: timeout"),
        ),
    )
    _fake(monkeypatch, outcome)
    result = _invoke(*(["--json"] if json_out else []))
    assert result.exit_code == ERROR_EXIT
    if json_out:
        data = json.loads(result.stdout)
        assert data["overall"] == "UNKNOWN"
        assert len(data["errors"]) == 4
    else:
        assert result.stdout.splitlines()[0] == "overall: UNKNOWN"
        assert "error: controller-0: containers: ssh failed: timeout" in result.stdout


def test_single_node_target(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # With --node only that node needs a container result.
    outcome = _ok_result(containers_by_node=(("controller-1", _healthy_containers()),))
    fake = _fake(monkeypatch, outcome)
    result = _invoke("--node", "controller-1")
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == "overall: OK"
    assert fake.calls == ["controller-1"]


def test_single_node_without_its_containers_is_degraded(
    cfg: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcome = _ok_result(containers_by_node=(("controller-0", _healthy_containers()),))
    _fake(monkeypatch, outcome)
    result = _invoke("--node", "controller-1")
    assert result.output.splitlines()[0] == "overall: DEGRADED"


# ---------------------------------------------------------------------------
# Config / adapter errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "platform, expected",
    # platform: rhoso is covered by tests/test_cli_cp_health_rhoso.py.
    [("auto", "platform: rhosp"), ("kolla", "not supported")],
)
def test_platform_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, expected: str
) -> None:
    _config(tmp_path, monkeypatch, CONFIG.replace("platform: rhosp", f"platform: {platform}"))
    fake = _fake(monkeypatch, _ok_result())
    result = _invoke()
    assert result.exit_code == ERROR_EXIT
    assert expected in result.output
    assert fake.calls == []


def test_unknown_node_not_echoed(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake(monkeypatch, _ok_result())
    result = _invoke("--node", EVIL)
    assert result.exit_code == ERROR_EXIT
    assert EVIL not in result.output
    assert fake.calls == []


def test_no_controllers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, NO_CONTROLLERS)
    monkeypatch.setattr(
        cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=_never_runner)
    )
    result = _invoke()
    assert result.exit_code == ERROR_EXIT
    assert "no controller nodes configured" in result.output


def _never_runner(argv: List[str]) -> RunResult:
    raise AssertionError("ssh must not run")


def test_platform_error_lists_nodes_on_stderr(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    errors = (
        NodeError("controller-0", f"pacemaker: ssh failed password={SECRET}"),
        NodeError("controller-1", "containers: ssh failed"),
    )
    _fake(monkeypatch, PlatformError("all control plane checks failed", errors))
    result = _invoke()
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "ostack: all nodes failed" in result.stderr
    assert "error: controller-1: containers: ssh failed" in result.stderr
    assert SECRET not in result.stderr


# ---------------------------------------------------------------------------
# Text limits and redaction
# ---------------------------------------------------------------------------


def _huge_result() -> CpHealthResult:
    many = Capped(tuple(f"item-{i} " + "x" * 80 for i in range(10)), 7)
    bundles = tuple(BundleSummary(f"bundle-{i}", 3, 1, many) for i in range(len(KEY_BUNDLES) + 10))
    pcmk = PacemakerStatus(
        parsed=True,
        quorum=False,
        dc="controller-0",
        online=Capped(tuple(f"controller-{i}" for i in range(32)), 5),
        offline=many,
        standby=many,
        other=many,
        bundles=bundles,
        bundles_omitted=4,
        missing_bundles=KEY_BUNDLES,
        stopped_resources=many,
        failed_actions=many,
    )
    ctr = ContainerStatus(total=50, running=20, unhealthy=many, exited_nonzero=many, other=many)
    return CpHealthResult(
        pacemaker=pcmk,
        pacemaker_node="controller-0",
        containers_by_node=tuple((f"controller-{i}", ctr) for i in range(20)),
        errors=tuple(NodeError(f"controller-{i}", "containers: ssh failed") for i in range(20)),
    )


def test_text_is_bounded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, _huge_result())
    result = _invoke()
    assert result.exit_code == 0
    lines = result.output.splitlines()
    assert len(lines) <= CP_MAX_LINES
    assert all(len(line) <= MAX_VALUE_LEN for line in lines)
    assert lines[0] == "overall: DEGRADED"
    assert "bundles: 4 more not shown (0 unhealthy)" in lines
    assert any(line.startswith("missing bundles: ") for line in lines)
    assert any(line.startswith("stopped: ") for line in lines)
    assert any(line.startswith("failed actions: ") for line in lines)
    assert "containers: 15 more nodes not shown" in lines
    assert lines[-1] == "error: 16 more errors"
    # Every node-state list stays visible with its overflow count.
    assert lines[2].startswith("nodes: online controller-0,")
    assert "(+34 more) | offline item-0 " in lines[2]
    assert " | standby item-0 " in lines[2]
    assert lines[2].endswith(" | other item-0 " + "x" * 40 + "... (+16 more)")


def test_text_cap_constant_applies(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "CP_MAX_LINES", 10)
    _fake(monkeypatch, _huge_result())
    lines = _invoke().output.splitlines()
    assert len(lines) == 10
    assert lines[-1].startswith("... ") and lines[-1].endswith(" more")


def test_container_line_parts(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    ctr = ContainerStatus(
        total=5,
        running=3,
        unhealthy=Capped(("nova_api",)),
        exited_nonzero=Capped(("a", "b"), 2),
        other=Capped(("c Created",)),
        malformed=1,
    )
    _fake(monkeypatch, _ok_result(containers_by_node=(("controller-0", ctr),)))
    lines = _invoke().output.splitlines()
    assert (
        "containers controller-0: running 3/5 | unhealthy nova_api | exited a,b (+2 more)"
        " | other c Created | malformed 1"
    ) in lines


def _secret_result() -> CpHealthResult:
    pcmk = dataclasses.replace(
        _healthy_pacemaker(),
        failed_actions=Capped((f"galera_monitor password={SECRET}",)),
        stopped_resources=Capped((f"ip-x Stopped token={SECRET}",)),
    )
    ctr = ContainerStatus(total=1, running=0, other=Capped((f"c1 Created password={SECRET}",)))
    return CpHealthResult(
        pacemaker=pcmk,
        pacemaker_node="controller-0",
        containers_by_node=(("controller-0", ctr),),
        errors=(NodeError("controller-1", f"containers: ssh failed password={SECRET}"),),
    )


@pytest.mark.parametrize("json_out", [False, True])
def test_secrets_redacted(cfg: None, monkeypatch: pytest.MonkeyPatch, json_out: bool) -> None:
    _fake(monkeypatch, _secret_result())
    result = _invoke(*(["--json"] if json_out else []))
    assert result.exit_code == 0
    assert SECRET not in result.output
    assert "***" in result.output
    if json_out:
        json.loads(result.output)


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def test_json_shape(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = _pcmk(
        quorum=False,
        online=Capped(("controller-0",), 2),
        bundles=(BundleSummary("galera-bundle", 3, 2, Capped(("galera-bundle-2 Stopped",))),),
    )
    outcome = dataclasses.replace(
        outcome, errors=(NodeError("controller-1", "containers: ssh failed"),)
    )
    _fake(monkeypatch, outcome)
    result = _invoke("--json")
    assert result.exit_code == 0
    data: Dict[str, Any] = json.loads(result.output)
    assert list(data) == [
        "overall",
        "controllers",
        "pacemaker_node",
        "pacemaker",
        "containers",
        "errors",
    ]
    assert data["overall"] == "DEGRADED"
    assert data["pacemaker_node"] == "controller-0"
    pcmk = data["pacemaker"]
    assert pcmk["quorum"] is False
    assert pcmk["online"] == {"items": ["controller-0"], "omitted": 2}
    assert pcmk["bundles"] == [
        {
            "name": "galera-bundle",
            "total": 3,
            "healthy": 2,
            "unhealthy": {"items": ["galera-bundle-2 Stopped"], "omitted": 0},
        }
    ]
    assert set(pcmk) == {
        "parsed",
        "quorum",
        "dc",
        "maintenance_mode",
        "online",
        "offline",
        "standby",
        "other",
        "bundles",
        "bundles_omitted",
        "bundles_omitted_unhealthy",
        "missing_bundles",
        "stopped_resources",
        "failed_actions",
        "failed_fencing",
        "truncated",
    }
    assert data["containers"][0] == {
        "node": "controller-0",
        "total": 10,
        "running": 10,
        "unhealthy": {"items": [], "omitted": 0},
        "exited_nonzero": {"items": [], "omitted": 0},
        "other": {"items": [], "omitted": 0},
        "starting": {"items": [], "omitted": 0},
        "bundle_leftover": {"items": [], "omitted": 0},
        "malformed": 0,
        "truncated": False,
    }
    assert data["errors"] == [{"node": "controller-1", "message": "containers: ssh failed"}]
    # online counts the omitted names too: 1 shown + 2 omitted.
    assert data["controllers"] == {"configured": 2, "online": 3}


def test_json_null_pacemaker(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, _ok_result(pacemaker=None, pacemaker_node=None))
    data = json.loads(_invoke("--json").output)
    assert data["overall"] == "UNKNOWN"
    assert data["pacemaker"] is None
    assert data["pacemaker_node"] is None
    assert data["controllers"] == {"configured": 2, "online": None}


# ---------------------------------------------------------------------------
# End to end through RhospAdapter with fixture output
# ---------------------------------------------------------------------------


class CpRunner:
    def __init__(self, responses: Dict[Tuple[str, str], bytes]) -> None:
        self.responses = responses
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        self.calls.append(argv)
        word, check = argv[-1].split(" ")
        assert word == "cp"
        return RunResult(0, self.responses[(argv[-2], check)], b"")


def _adapter(monkeypatch: pytest.MonkeyPatch, crm: str) -> CpRunner:
    crm_bytes = (CP / crm).read_bytes()
    podman = (CP / "podman_ps.txt").read_bytes()
    responses = {
        (addr, check): crm_bytes if check == "pacemaker" else podman
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    return fake


def test_fixture_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _adapter(monkeypatch, "crm_mon.txt")
    result = _invoke()
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert (
        lines[1] == "pacemaker (from controller-0): quorum yes | dc controller-1 | maintenance no"
    )
    assert "rabbitmq-bundle: 2/3 healthy | unhealthy: rabbitmq-bundle-2 Stopped" in lines
    assert any(line.startswith("failed actions: rabbitmq-bundle-2_monitor_60000") for line in lines)
    assert any(line.startswith("containers controller-1: running") for line in lines)
    assert len(lines) <= CP_MAX_LINES
    # Never touches the compute node.
    assert all(call[-2] != "192.0.2.20" for call in fake.calls)


def test_fixture_degraded_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _adapter(monkeypatch, "crm_mon_degraded.txt")
    result = _invoke("--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["overall"] == "DEGRADED"
    assert data["pacemaker"]["quorum"] is False
    assert data["pacemaker"]["maintenance_mode"] is True
    # ovn-dbs-bundle is absent but optional (I-7): never listed as missing.
    assert data["pacemaker"]["missing_bundles"] == []


def test_hidden_healthy_bundles_stay_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, _pcmk(bundles_omitted=3))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: OK"
    assert "bundles: 3 more not shown (0 unhealthy)" in lines


def test_empty_podman_output_is_degraded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    crm = (CP / "crm_mon.txt").read_bytes()
    responses = {
        (addr, check): crm if check == "pacemaker" else b""
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    result = _invoke()
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "containers controller-0: running 0/0 | no containers" in lines
    assert "containers controller-1: running 0/0 | no containers" in lines


def _crm_with_extra_bundles(count: int, bad: int) -> bytes:
    """Healthy fixture-like crm_mon with ``count`` extra bundles, ``bad`` unhealthy."""
    lines = [
        "Cluster Summary:",
        "  * Current DC: controller-0 (version 2.1.5) - partition with quorum",
        "Node List:",
        "  * Online: [ controller-0 controller-1 ]",
        "Full List of Resources:",
    ]
    for name in KEY_BUNDLES:
        lines.append(f"  * Container bundle set: {name} [img]:")
        lines.append(f"    * {name}-0\t(ocf:heartbeat:podman):\t Started controller-0")
    for i in range(count):
        state = "Stopped" if i == bad else "Started controller-0"
        lines.append(f"  * Container bundle set: extra{i}-bundle [img]:")
        lines.append(f"    * extra{i}-bundle-0\t(ocf:heartbeat:podman):\t {state}")
    return ("\n".join(lines) + "\n").encode()


def _healthy_podman() -> bytes:
    return b"keystone|Up 3 days ago (healthy)\nnova_api|Up 3 days ago (healthy)\n"


@pytest.mark.parametrize("count", [11, 12, 20, 40])
@pytest.mark.parametrize("json_out", [False, True])
def test_unhealthy_extra_bundle_beyond_cap_is_visible_and_degraded(
    cfg: None, monkeypatch: pytest.MonkeyPatch, count: int, json_out: bool
) -> None:
    responses = {
        (addr, check): _crm_with_extra_bundles(count, bad=count - 1)
        if check == "pacemaker"
        else _healthy_podman()
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    result = _invoke(*(["--json"] if json_out else []))
    assert result.exit_code == 0, result.output
    bad = f"extra{count - 1}-bundle"
    if json_out:
        data = json.loads(result.output)
        assert data["overall"] == "DEGRADED"
        assert bad in [b["name"] for b in data["pacemaker"]["bundles"]]
        assert data["pacemaker"]["bundles_omitted_unhealthy"] == 0
    else:
        lines = result.output.splitlines()
        assert lines[0] == "overall: DEGRADED"
        assert f"{bad}: 0/1 healthy | unhealthy: {bad}-0 Stopped" in lines


def test_extra_bundles_all_healthy_is_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Control for the test above: same layout with no unhealthy bundle is OK.
    responses = {
        (addr, check): _crm_with_extra_bundles(12, bad=-1)
        if check == "pacemaker"
        else _healthy_podman()
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: OK", lines
    assert "bundles: 2 more not shown (0 unhealthy)" in lines


def test_empty_extra_bundle_does_not_degrade(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Only key bundles must have instances; an empty non-key bundle is 0/0.
    bundles = _healthy_pacemaker().bundles + (BundleSummary("extra-bundle", 0, 0),)
    _fake(monkeypatch, _pcmk(bundles=bundles))
    assert _invoke().output.splitlines()[0] == "overall: OK"


def test_truncated_crm_mon_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Healthy view whose failed action lies beyond the line cap: never OK.
    head = _crm_with_extra_bundles(0, bad=-1)
    filler = "".join(
        f"  * stonith-{i}\t(stonith:fence_ipmilan):\t Started controller-0\n"
        for i in range(rhosp.MAX_CP_LINES)
    ).encode()
    failed = b"Failed Resource Actions:\n  * galera-bundle-0_monitor_0 on controller-0 'error'\n"
    responses = {
        (addr, check): head + filler + failed if check == "pacemaker" else _healthy_podman()
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    result = _invoke()
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert lines[1].endswith(" | output truncated")
    data = json.loads(_invoke("--json").output)
    assert data["overall"] == "DEGRADED"
    assert data["pacemaker"]["truncated"] is True


def test_truncated_containers_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    podman = b"".join(b"c%d|Up 1 day ago\n" % i for i in range(rhosp.MAX_CP_LINES + 1))
    responses = {
        (addr, check): _crm_with_extra_bundles(0, bad=-1) if check == "pacemaker" else podman
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    total = rhosp.MAX_CP_LINES
    assert f"containers controller-0: running {total}/{total} | output truncated" in lines


def test_garbled_bundle_replica_is_degraded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    crm = _crm_with_extra_bundles(0, bad=-1).replace(
        b"    * galera-bundle-0\t(ocf:heartbeat:podman):\t Started controller-0\n",
        b"    * galera-bundle-0\t(ocf:heartbeat:podman):\t Started controller-0\n"
        b"    * galera-bundle-1 FAILED something weird\n",
    )
    assert b"something weird" in crm
    responses = {
        (addr, check): crm if check == "pacemaker" else _healthy_podman()
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "galera-bundle: 1/2 healthy | unhealthy: galera-bundle-1 unrecognized" in lines


def test_error_overflow_label_is_per_check(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    errors = tuple(
        NodeError("controller-0", f"{check}: ssh failed {i}")
        for i in range(4)
        for check in ("pacemaker", "containers")
    )
    _fake(monkeypatch, _ok_result(errors=errors))
    lines = _invoke().output.splitlines()
    assert lines[-1] == f"error: {len(errors) - (cli.LOG_MAX_NODE_LINES - 1)} more errors"
    assert not any("more nodes failed" in line for line in lines)


def test_node_lines_default_label_unchanged() -> None:
    errors = [NodeError(f"n-{i}", "x") for i in range(10)]
    assert cli._node_lines((), errors)[-1].endswith(" more nodes failed")


# ---------------------------------------------------------------------------
# Help
# ---------------------------------------------------------------------------


def test_help_mentions_verdict_and_crm_mon_cost() -> None:
    result = runner.invoke(app, ["cp-health", "--help"])
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "--node" in text and "--json" in text
    assert "OK|DEGRADED|UNKNOWN" in text
    assert "every controller" in text


# ---------------------------------------------------------------------------
# platform: auto resolved by detection (cli.platform_detector is injected)
# ---------------------------------------------------------------------------

AUTO_CONFIG = CONFIG.replace("platform: rhosp", "platform: auto")


def test_auto_detected_rhosp_17_runs_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, AUTO_CONFIG)
    monkeypatch.setattr(
        cli,
        "platform_detector",
        lambda cfg: Detection(platform="rhosp", source="detected", version="17.1"),
    )
    fake = _fake(monkeypatch, _ok_result())
    result = _invoke()
    assert result.exit_code == 0
    assert result.output.splitlines()[0] == "overall: OK"
    assert fake.calls == [None]


@pytest.mark.parametrize(
    "found, message",
    [
        (Detection(platform="unknown", source="none"), "platform could not be detected"),
        (
            Detection(platform="rhosp", source="detected", version="16.2"),
            "ostack cp-health: detected RHOSP release is not supported",
        ),
        (
            Detection(platform="kolla", source="detected"),
            "ostack cp-health: platform not supported yet",
        ),
    ],
)
def test_auto_rejected_without_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: Detection, message: str
) -> None:
    _config(tmp_path, monkeypatch, AUTO_CONFIG)
    monkeypatch.setattr(cli, "platform_detector", lambda cfg: found)
    fake = _fake(monkeypatch, _ok_result())
    result = _invoke()
    assert result.exit_code == ERROR_EXIT
    assert message in result.output
    assert fake.calls == []


# ---------------------------------------------------------------------------
# crm_mon hardening: fencing, inactive resources, clones, remote/guest nodes
# ---------------------------------------------------------------------------


def _hardening_crm(*extra: str, section: str = "Full List of Resources:") -> bytes:
    """Healthy crm_mon (key bundles, two online controllers) plus ``extra`` lines.

    ``extra`` lines go into the Node List when ``section`` is ``Node List:``,
    else into a section of that name appended after the resources.
    """
    lines = [
        "Cluster Summary:",
        "  * Current DC: controller-0 (version 2.1.5) - partition with quorum",
        "Node List:",
        "  * Online: [ controller-0 controller-1 ]",
    ]
    if section == "Node List:":
        lines.extend(extra)
    lines.append("Full List of Resources:")
    for name in KEY_BUNDLES:
        lines.append(f"  * Container bundle set: {name} [img]:")
        lines.append(f"    * {name}-0\t(ocf:heartbeat:podman):\t Started controller-0")
    if section == "Full List of Resources:":
        lines.extend(extra)
    elif section != "Node List:":
        lines.append("")
        lines.append(section)
        lines.extend(extra)
    return ("\n".join(lines) + "\n").encode()


def _run_crm(monkeypatch: pytest.MonkeyPatch, crm: bytes, *args: str) -> Any:
    responses = {
        (addr, check): crm if check == "pacemaker" else _healthy_podman()
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    return _invoke(*args)


HEALTHY_EXTRAS = (
    "  * Clone Set: healthy-clone [healthy]:",
    "    * Started: [ controller-0 controller-1 ]",
    "  * Clone Set: promo-clone [promo] (promotable):",
    "    * Promoted: [ controller-0 ]",
    "    * Unpromoted: [ controller-1 ]",
)


def test_hardening_control_is_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Healthy clones and online remote/guest nodes never lower the verdict.
    crm = _hardening_crm(*HEALTHY_EXTRAS).replace(
        b"Full List of Resources:",
        b"  * RemoteOnline: [ compute-0 ]\n"
        b"  * GuestOnline: [ galera-bundle-0@controller-0 ]\n"
        b"  * RemoteNode compute-1: online\n"
        b"  * GuestNode galera-bundle-1@controller-1: online\n"
        b"Full List of Resources:",
    )
    result = _run_crm(monkeypatch, crm)
    lines = result.output.splitlines()
    assert lines[0] == "overall: OK", lines
    assert lines[2] == "nodes: online controller-0,controller-1 | offline - | standby - | other -"
    assert not any(line.startswith(("stopped:", "fencing:")) for line in lines)


@pytest.mark.parametrize(
    "extra, section, expected",
    [
        pytest.param(
            ("  * reboot of controller-1 failed: delegate=controller-0, origin=controller-0",),
            "Failed Fencing Actions:",
            "fencing: reboot of controller-1 failed: delegate=controller-0, origin=controller-0",
            id="failed-fencing",
        ),
        pytest.param(
            ("  * reboot of controller-1 pending: client=stonith_admin.1, origin=controller-0",),
            "Pending Fencing Actions:",
            "fencing: pending: reboot of controller-1 pending: client=stonith_admin.1,"
            " origin=controller-0",
            id="pending-fencing",
        ),
        pytest.param(
            ("  * ip-198.51.100.20\t(ocf:heartbeat:IPaddr2):\t Stopped",),
            "Inactive Resources:",
            "stopped: ip-198.51.100.20 Stopped",
            id="inactive-resource",
        ),
        pytest.param(
            ("  * Clone Set: unfence-clone [unfence]:", "    * Stopped: [ compute-0 compute-1 ]"),
            "Full List of Resources:",
            "stopped: unfence-clone stopped on 2 node(s)",
            id="clone-stopped",
        ),
        pytest.param(
            (
                "  * Clone Set: promo-clone [promo] (promotable):",
                "    * Promoted: [ controller-0 ]",
                "    * Stopped (disabled): [ controller-1 ]",
            ),
            "Full List of Resources:",
            "stopped: promo-clone stopped (disabled) on 1 node(s)",
            id="promotable-clone-stopped-disabled",
        ),
        pytest.param(
            (
                "  * Clone Set: ping-clone [ping]:",
                "    * ping\t(ocf:pacemaker:ping):\t FAILED controller-1",
                "    * Started: [ controller-0 ]",
            ),
            "Full List of Resources:",
            "stopped: ping FAILED controller-1",
            id="clone-instance-failed",
        ),
        pytest.param(
            ("  * RemoteOFFLINE: [ compute-0 ]",),
            "Node List:",
            "nodes: online controller-0,controller-1 | offline compute-0 | standby - | other -",
            id="remote-offline",
        ),
        pytest.param(
            ("  * GuestOFFLINE: [ galera-bundle-1@controller-1 ]",),
            "Node List:",
            "nodes: online controller-0,controller-1 | offline galera-bundle-1@controller-1"
            " | standby - | other -",
            id="guest-offline",
        ),
        pytest.param(
            ("  * Node compute-0: RemoteOFFLINE",),
            "Node List:",
            "nodes: online controller-0,controller-1 | offline compute-0 | standby - | other -",
            id="node-state-remote-offline",
        ),
        pytest.param(
            ("  * GuestNode galera-bundle-1@controller-1: OFFLINE",),
            "Node List:",
            "nodes: online controller-0,controller-1 | offline galera-bundle-1@controller-1"
            " | standby - | other -",
            id="guestnode-offline",
        ),
        pytest.param(
            ("  * RemoteNode compute-0: OFFLINE",),
            "Node List:",
            "nodes: online controller-0,controller-1 | offline compute-0 | standby - | other -",
            id="remotenode-offline",
        ),
    ],
)
def test_hardening_single_problem_is_degraded(
    cfg: None,
    monkeypatch: pytest.MonkeyPatch,
    extra: Tuple[str, ...],
    section: str,
    expected: str,
) -> None:
    crm = _hardening_crm(*extra, section=section)
    result = _run_crm(monkeypatch, crm)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED", lines
    assert expected in lines
    assert len(lines) <= CP_MAX_LINES
    # The only problem is the one under test.
    problems = ("stopped:", "fencing:", "failed actions:", "missing bundles:")
    assert [line for line in lines if line.startswith(problems)] in ([], [expected])


def test_hardening_fencing_json(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    crm = _hardening_crm(
        "  * reboot of controller-1 failed: delegate=controller-0",
        section="Failed Fencing Actions:",
    )
    data = json.loads(_run_crm(monkeypatch, crm, "--json").output)
    assert data["overall"] == "DEGRADED"
    assert data["pacemaker"]["failed_fencing"] == {
        "items": ["reboot of controller-1 failed: delegate=controller-0"],
        "omitted": 0,
    }
    assert data["pacemaker"]["failed_actions"] == {"items": [], "omitted": 0}


@pytest.mark.parametrize("json_out", [False, True])
def test_fencing_redacted(cfg: None, monkeypatch: pytest.MonkeyPatch, json_out: bool) -> None:
    _fake(monkeypatch, _pcmk(failed_fencing=Capped((f"reboot of c-1 password={SECRET}",))))
    result = _invoke(*(["--json"] if json_out else []))
    assert result.exit_code == 0
    assert SECRET not in result.output
    assert "***" in result.output


def test_fencing_capped_in_text(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    items = tuple(f"reboot of controller-{i} failed: " + "x" * 150 for i in range(10))
    _fake(monkeypatch, _pcmk(failed_fencing=Capped(items, 5)))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    (fencing,) = [line for line in lines if line.startswith("fencing: ")]
    assert len(fencing) <= MAX_VALUE_LEN
    assert "more)" in fencing


def test_hardening_fixture_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _adapter(monkeypatch, "crm_mon_hardening.txt")
    result = _invoke()
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert any(line.startswith("fencing: reboot of controller-2 failed") for line in lines)
    assert len(lines) <= CP_MAX_LINES


@pytest.mark.parametrize("json_out", [False, True])
def test_clone_list_long_state_bounded(
    cfg: None, monkeypatch: pytest.MonkeyPatch, json_out: bool
) -> None:
    crm = _hardening_crm(
        "  * Clone Set: x-clone [x]:",
        "    * " + "Q" * 5000 + ": [ controller-0 ]",
        "    * " + "Q" * 200 + ": [ controller-0 ]",
        "    * " + "R" * 32 + ": [ controller-1 ]",
    )
    result = _run_crm(monkeypatch, crm, *(["--json"] if json_out else []))
    assert result.exit_code == 0, result.output
    assert "Q" * 33 not in result.output
    if json_out:
        data = json.loads(result.output)
        assert data["overall"] == "DEGRADED"
        items = data["pacemaker"]["stopped_resources"]["items"]
        assert items == ["x-clone unrecognized", "x-clone " + "R" * 32 + " on 1 node(s)"]
    else:
        lines = result.output.splitlines()
        assert lines[0] == "overall: DEGRADED"
        assert "stopped: x-clone unrecognized; x-clone " + "R" * 32 + " on 1 node(s)" in lines
        assert all(len(line) <= MAX_VALUE_LEN for line in lines)


@pytest.mark.parametrize(
    "extra, expected",
    [
        pytest.param(
            (
                "  * Clone Set: x-clone [x] (1 of 2 disabled) [weird]:",
                "    * Started: [ controller-0 controller-1 ]",
            ),
            "stopped: clone-? unrecognized",
            id="unparseable-clone-header",
        ),
        pytest.param(
            (
                "  * Clone Set: x-clone [x] (promotable, unmanaged):",
                "    * Promoted: [ controller-0 ]",
            ),
            "stopped: x-clone promotable, unmanaged",
            id="clone-header-unmanaged",
        ),
        pytest.param(
            ("    * Stopped: [ controller-1 ]",),
            "stopped: clone-? stopped on 1 node(s)",
            id="list-outside-clone",
        ),
    ],
)
def test_clone_fail_closed_is_degraded(
    cfg: None, monkeypatch: pytest.MonkeyPatch, extra: Tuple[str, ...], expected: str
) -> None:
    lines = _run_crm(monkeypatch, _hardening_crm(*extra)).output.splitlines()
    assert lines[0] == "overall: DEGRADED", lines
    assert expected in lines


# ---------------------------------------------------------------------------
# Hardening part 2: podman (starting), controller count, long cp lines,
# continuation lines, invalid node names, fixture regression
# ---------------------------------------------------------------------------

THREE_CONTROLLERS = """\
platform: rhosp
ssh_user: ostack-ro
nodes:
  - name: controller-0
    address: 192.0.2.10
    roles: [controller]
  - name: controller-1
    address: 192.0.2.11
    roles: [controller]
  - name: controller-2
    address: 192.0.2.12
    roles: [controller]
"""


def _responses(crm: bytes, podman: bytes) -> Dict[Tuple[str, str], bytes]:
    return {
        (addr, check): crm if check == "pacemaker" else podman
        for addr in ("192.0.2.10", "192.0.2.11")
        for check in ("pacemaker", "containers")
    }


def _real(monkeypatch: pytest.MonkeyPatch, crm: bytes, podman: bytes) -> CpRunner:
    fake = CpRunner(_responses(crm, podman))
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    return fake


def test_starting_container_is_degraded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, _ctr(starting=Capped(("nova_api", "keystone"))))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "containers controller-1: running 10/10 | starting nova_api,keystone" in lines
    assert "containers controller-0: running 10/10" in lines


def test_starting_omitted_only_is_degraded(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, _ctr(starting=Capped((), 3)))
    assert _invoke().output.splitlines()[0] == "overall: DEGRADED"


def test_starting_json(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _fake(monkeypatch, _ctr(starting=Capped(("nova_api",), 2)))
    data = json.loads(_invoke("--json").output)
    assert data["overall"] == "DEGRADED"
    assert data["containers"][1]["starting"] == {"items": ["nova_api"], "omitted": 2}


def test_starting_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    podman = _healthy_podman() + b"neutron_api|Up 4 seconds (starting)\n"
    _real(monkeypatch, _crm_with_extra_bundles(0, bad=-1), podman)
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "containers controller-0: running 3/3 | starting neutron_api" in lines


def test_fewer_online_than_configured_is_degraded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, THREE_CONTROLLERS)
    outcome = _ok_result(
        containers_by_node=tuple((f"controller-{i}", _healthy_containers()) for i in range(3))
    )
    _fake(monkeypatch, outcome)
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert lines[2].startswith("nodes: ")
    assert lines[3] == "controllers: 2 online < 3 configured"
    assert len(lines) <= CP_MAX_LINES
    data = json.loads(_invoke("--json").output)
    assert data["overall"] == "DEGRADED"
    assert data["controllers"] == {"configured": 3, "online": 2}


def test_omitted_online_names_count(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, THREE_CONTROLLERS)
    pcmk = dataclasses.replace(_healthy_pacemaker(), online=Capped(("controller-0",), 2))
    outcome = _ok_result(
        pacemaker=pcmk,
        containers_by_node=tuple((f"controller-{i}", _healthy_containers()) for i in range(3)),
    )
    _fake(monkeypatch, outcome)
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: OK"
    assert not any(line.startswith("controllers:") for line in lines)


def test_more_online_than_configured_is_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    pcmk = dataclasses.replace(
        _healthy_pacemaker(), online=Capped(("controller-0", "controller-1", "controller-2"))
    )
    _fake(monkeypatch, _ok_result(pacemaker=pcmk))
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: OK"
    assert not any(line.startswith("controllers:") for line in lines)
    data = json.loads(_invoke("--json").output)
    assert data["controllers"] == {"configured": 2, "online": 3}


def test_controller_count_skipped_with_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, THREE_CONTROLLERS)
    pcmk = dataclasses.replace(_healthy_pacemaker(), online=Capped(("controller-0",)))
    outcome = _ok_result(
        pacemaker=pcmk, containers_by_node=(("controller-1", _healthy_containers()),)
    )
    _fake(monkeypatch, outcome)
    lines = _invoke("--node", "controller-1").output.splitlines()
    assert lines[0] == "overall: OK"
    assert not any(line.startswith("controllers:") for line in lines)
    data = json.loads(_invoke("--node", "controller-1", "--json").output)
    assert data["controllers"] == {"configured": 1, "online": 1}


def test_long_clone_stopped_list_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    names = " ".join(f"compute-{i:03d}" for i in range(90))
    crm = (
        _crm_with_extra_bundles(0, bad=-1)
        + (
            f"  * Clone Set: compute-unfence-trigger-clone [compute-unfence-trigger]:\n"
            f"    * Stopped: [ {names} ]\n"
        ).encode()
    )
    _real(monkeypatch, crm, _healthy_podman())
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "stopped: compute-unfence-trigger-clone stopped on 90 node(s)" in lines
    assert "output truncated" not in lines[1]


def test_line_over_cp_cap_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    names = " ".join(f"compute-{i:03d}" for i in range(200))
    crm = (
        _crm_with_extra_bundles(0, bad=-1)
        + (f"  * Clone Set: x-clone [x]:\n    * Started: [ {names} ]\n").encode()
    )
    _real(monkeypatch, crm, _healthy_podman())
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert lines[1].endswith(" | output truncated")
    assert all(len(line) <= MAX_VALUE_LEN for line in lines)


def test_pacemaker20_fixture_end_to_end(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    _real(monkeypatch, (CP / "crm_mon_pcmk20.txt").read_bytes(), _healthy_podman())
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    failed = next(line for line in lines if line.startswith("failed actions: "))
    assert "rabbitmq-bundle-2_monitor_60000" in failed
    assert "last-rc-change" not in failed
    fencing = next(line for line in lines if line.startswith("fencing: "))
    assert "pending: reboot of controller-2" in fencing
    assert len(lines) <= CP_MAX_LINES


def test_action_text_before_first_item_end_to_end(
    cfg: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    crm = _crm_with_extra_bundles(0, bad=-1) + b"Failed Fencing Actions:\n  odd text\n"
    _real(monkeypatch, crm, _healthy_podman())
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "fencing: unrecognized" in lines


@pytest.mark.parametrize(
    "line",
    [
        "  * OFFLINE: [ bad;name ]",
        "  * Standby: [ bad;name ]",
        "  * RemoteOFFLINE: [ bad;name ]",
        "  * Node bad;name: maintenance",
    ],
)
def test_invalid_node_name_end_to_end(
    cfg: None, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    crm = _crm_with_extra_bundles(0, bad=-1).replace(
        b"Full List of Resources:\n", line.encode() + b"\nFull List of Resources:\n"
    )
    _real(monkeypatch, crm, _healthy_podman())
    output = _invoke().output
    assert output.splitlines()[0] == "overall: DEGRADED"
    assert "node-?" in output
    assert "bad;name" not in output


def test_invalid_online_name_alone_stays_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    crm = _crm_with_extra_bundles(0, bad=-1).replace(
        b"  * Online: [ controller-0 controller-1 ]",
        b"  * Online: [ controller-0 controller-1 bad;name ]",
    )
    _real(monkeypatch, crm, _healthy_podman())
    output = _invoke().output
    assert output.splitlines()[0] == "overall: OK"
    assert "bad;name" not in output


@pytest.mark.parametrize(
    "crm, podman, verdict",
    [
        # Unchanged by this task: each fixture keeps its earlier verdict.
        ("crm_mon.txt", "podman_ps.txt", "DEGRADED"),
        ("crm_mon_degraded.txt", "podman_ps.txt", "DEGRADED"),
        ("crm_mon_hardening.txt", "podman_ps.txt", "DEGRADED"),
        ("crm_mon_pcmk20.txt", "podman_ps.txt", "DEGRADED"),
        ("crm_mon_rhosp171_lab.txt", "podman_ps.txt", "DEGRADED"),
        ("crm_mon_rhosp171_real.txt", "podman_ps.txt", "DEGRADED"),
    ],
)
def test_fixture_verdict_regression(
    cfg: None, monkeypatch: pytest.MonkeyPatch, crm: str, podman: str, verdict: str
) -> None:
    _real(monkeypatch, (CP / crm).read_bytes(), (CP / podman).read_bytes())
    lines = _invoke().output.splitlines()
    assert lines[0] == f"overall: {verdict}"
    assert len(lines) <= CP_MAX_LINES
    # Two controllers configured; every fixture has >= 1 online, and only a
    # shortfall prints the controllers line.
    data = json.loads(_invoke("--json").output)
    online = data["controllers"]["online"]
    assert data["controllers"]["configured"] == 2
    assert any(line.startswith("controllers:") for line in lines) is (online < 2)


# ---------------------------------------------------------------------------
# RHOSP 17.1 verdict rules (I-7) with the synthetic lab fixture
# ---------------------------------------------------------------------------

LAB_VIP_STOPPED = "  * ip-192.0.2.10\t(ocf:heartbeat:IPaddr2):\t Stopped\n"
LAB_UNFENCE = (
    "    * Started: [ compute-0 compute-1 ]\n"
    "    * Stopped: [ controller-0 controller-1 controller-2 ]\n"
)


def _lab(*replacements: Tuple[str, str]) -> bytes:
    """Synthetic fictional 17.1.13-shaped crm_mon (see test_cphealth.test_lab_fixture)."""
    text = (CP / "crm_mon_rhosp171_lab.txt").read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in text
        text = text.replace(old, new)
    return text.encode()


def test_lab_fixture_only_vip_degrades(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_crm(monkeypatch, _lab())
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert [line for line in lines if line.startswith("stopped:")] == [
        "stopped: ip-192.0.2.10 Stopped"
    ]
    assert not any(line.startswith(("missing bundles:", "controllers:")) for line in lines)
    assert "compute-unfence-trigger-clone" not in result.output
    assert "galera-bundle: 3/3 healthy" in lines
    assert "openstack-manila-share: 1/1 healthy" in lines


def test_lab_fixture_json(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    data = json.loads(_run_crm(monkeypatch, _lab(), "--json").output)
    assert data["overall"] == "DEGRADED"
    assert data["pacemaker"]["missing_bundles"] == []
    assert data["pacemaker"]["stopped_resources"] == {
        "items": ["ip-192.0.2.10 Stopped"],
        "omitted": 0,
    }


@pytest.mark.parametrize("json_out", [False, True])
def test_lab_fixture_vip_started_is_ok(
    cfg: None, monkeypatch: pytest.MonkeyPatch, json_out: bool
) -> None:
    crm = _lab((LAB_VIP_STOPPED, LAB_VIP_STOPPED.replace("Stopped", "Started controller-2")))
    result = _run_crm(monkeypatch, crm, *(["--json"] if json_out else []))
    assert result.exit_code == 0, result.output
    if json_out:
        data = json.loads(result.output)
        assert data["overall"] == "OK"
        assert data["pacemaker"]["missing_bundles"] == []
        assert data["pacemaker"]["stopped_resources"]["items"] == []
    else:
        lines = result.output.splitlines()
        assert lines[0] == "overall: OK"
        assert not any(line.startswith(("stopped:", "missing bundles:")) for line in lines)


def _lab_ok(*replacements: Tuple[str, str]) -> bytes:
    started = LAB_VIP_STOPPED.replace("Stopped", "Started controller-2")
    return _lab((LAB_VIP_STOPPED, started), *replacements)


@pytest.mark.parametrize(
    "replacement, line",
    [
        pytest.param(
            (
                LAB_UNFENCE,
                "    * Started: [ compute-0 ]\n"
                "    * Stopped: [ compute-1 controller-0 controller-1 controller-2 ]\n",
            ),
            "stopped: compute-unfence-trigger-clone stopped on 4 node(s)",
            id="unfence-stopped-on-compute",
        ),
        pytest.param(
            (
                LAB_UNFENCE,
                "    * Started: [ compute-0 compute-1 ]\n"
                "    * Stopped (disabled): [ controller-0 controller-1 controller-2 ]\n",
            ),
            "stopped: compute-unfence-trigger-clone stopped (disabled) on 3 node(s)",
            id="unfence-disabled",
        ),
        pytest.param(
            (
                "  * Container bundle set: galera-bundle [cluster.common.tag/"
                "rhosp17-openstack-mariadb:pcmklatest]:\n"
                "    * galera-bundle-0\t(ocf:heartbeat:galera):\t Promoted controller-0\n"
                "    * galera-bundle-1\t(ocf:heartbeat:galera):\t Promoted controller-1\n"
                "    * galera-bundle-2\t(ocf:heartbeat:galera):\t Promoted controller-2\n",
                "",
            ),
            "missing bundles: galera-bundle",
            id="no-galera",
        ),
        pytest.param(
            (
                "  * Container bundle: openstack-cinder-volume",
                "  * Container bundle set: redis-bundle [cluster.common.tag/"
                "rhosp17-openstack-redis:pcmklatest]:\n"
                "    * redis-bundle-0\t(ocf:heartbeat:redis):\t Promoted controller-0\n"
                "    * redis-bundle-1\t(ocf:heartbeat:redis):\t Unpromoted controller-1\n"
                "    * redis-bundle-2\t(ocf:heartbeat:redis):\t Stopped\n"
                "  * Container bundle: openstack-cinder-volume",
            ),
            "redis-bundle: 2/3 healthy | unhealthy: redis-bundle-2 Stopped",
            id="redis-replica-stopped",
        ),
        pytest.param(
            (
                "  * Container bundle: openstack-cinder-volume",
                "  * Container bundle set: ovn-dbs-bundle [img]:\n"
                "  * Container bundle: openstack-cinder-volume",
            ),
            "ovn-dbs-bundle: 0/0 healthy",
            id="ovn-dbs-no-instance",
        ),
    ],
)
def test_lab_fixture_negative_variants(
    cfg: None, monkeypatch: pytest.MonkeyPatch, replacement: Tuple[str, str], line: str
) -> None:
    result = _run_crm(monkeypatch, _lab_ok(replacement))
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert line in lines


def test_lab_fixture_healthy_redis_is_ok(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    redis = (
        "  * Container bundle set: redis-bundle [img]:\n"
        "    * redis-bundle-0\t(ocf:heartbeat:redis):\t Promoted controller-0\n"
        "    * redis-bundle-1\t(ocf:heartbeat:redis):\t Unpromoted controller-1\n"
        "  * Container bundle: openstack-cinder-volume"
    )
    crm = _lab_ok(("  * Container bundle: openstack-cinder-volume", redis))
    lines = _run_crm(monkeypatch, crm).output.splitlines()
    assert lines[0] == "overall: OK"
    # Optional bundles follow the required ones.
    names = [line.split(":")[0] for line in lines if "-bundle:" in line]
    assert names == ["galera-bundle", "rabbitmq-bundle", "haproxy-bundle", "redis-bundle"]


# ---------------------------------------------------------------------------
# Real RHOSP 17.1.13 crm_mon output, scrubbed (N-6)
# ---------------------------------------------------------------------------

REAL_VIP_STOPPED = "  * ip-192.0.2.16\t(ocf:heartbeat:IPaddr2):\t Stopped\n"
REAL_VIP_STARTED = "  * ip-192.0.2.16\t(ocf:heartbeat:IPaddr2):\t Started overcloud-controller-1\n"
THREE_ADDRS = ("192.0.2.10", "192.0.2.11", "192.0.2.12")


def _real_crm(*replacements: Tuple[str, str]) -> bytes:
    text = (CP / "crm_mon_rhosp171_real.txt").read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in text
        text = text.replace(old, new)
    return text.encode()


def _run_real_three(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crm: bytes, *args: str) -> Any:
    """Three controllers configured, all with healthy podman output."""
    _config(tmp_path, monkeypatch, THREE_CONTROLLERS)
    responses = {
        (addr, check): crm if check == "pacemaker" else _healthy_podman()
        for addr in THREE_ADDRS
        for check in ("pacemaker", "containers")
    }
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    return _invoke(*args)


def test_real_fixture_only_vip_degrades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_real_three(tmp_path, monkeypatch, _real_crm())
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert [line for line in lines if line.startswith("stopped:")] == [
        "stopped: ip-192.0.2.16 Stopped"
    ]
    assert not any(line.startswith("missing bundles:") for line in lines)
    assert "compute-unfence-trigger-clone" not in result.output
    for line in (
        "galera-bundle: 3/3 healthy",
        "rabbitmq-bundle: 3/3 healthy",
        "haproxy-bundle: 3/3 healthy",
        "openstack-cinder-volume: 1/1 healthy",
        "openstack-manila-share: 1/1 healthy",
    ):
        assert line in lines
    assert len(lines) <= CP_MAX_LINES


def test_real_fixture_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_real_three(tmp_path, monkeypatch, _real_crm(), "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["overall"] == "DEGRADED"
    assert data["pacemaker"]["missing_bundles"] == []
    assert data["pacemaker"]["stopped_resources"] == {
        "items": ["ip-192.0.2.16 Stopped"],
        "omitted": 0,
    }


@pytest.mark.parametrize("json_out", [False, True])
def test_real_fixture_vip_started_is_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_out: bool
) -> None:
    crm = _real_crm((REAL_VIP_STOPPED, REAL_VIP_STARTED))
    result = _run_real_three(tmp_path, monkeypatch, crm, *(["--json"] if json_out else []))
    assert result.exit_code == 0, result.output
    if json_out:
        data = json.loads(result.output)
        assert data["overall"] == "OK"
        assert data["controllers"] == {"configured": 3, "online": 3}
        assert data["pacemaker"]["missing_bundles"] == []
        assert data["pacemaker"]["stopped_resources"]["items"] == []
    else:
        lines = result.output.splitlines()
        assert lines[0] == "overall: OK"
        assert not any(
            line.startswith(("stopped:", "missing bundles:", "controllers:")) for line in lines
        )
        assert "compute-unfence-trigger-clone" not in result.output
        assert len(lines) <= CP_MAX_LINES


# ---------------------------------------------------------------------------
# Leftover pacemaker bundle replica containers (N-2)
# ---------------------------------------------------------------------------

LEFTOVER_FIXTURE = "podman_ps_rhosp171_leftover.txt"
RABBIT_LEFTOVER = "rabbitmq-bundle-podman-1|Created\n"


def _leftover_podman(*replacements: Tuple[str, str]) -> bytes:
    text = (CP / LEFTOVER_FIXTURE).read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in text
        text = text.replace(old, new)
    return text.encode()


def _run_leftover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    crm: bytes,
    podman: Optional[Tuple[bytes, bytes, bytes]] = None,
    *args: str,
) -> Any:
    """Real crm_mon; controller-1 has a rabbitmq leftover, controller-2 an ovn-dbs one."""
    if podman is None:
        podman = (
            _leftover_podman((RABBIT_LEFTOVER, "")),
            _leftover_podman(),
            _leftover_podman((RABBIT_LEFTOVER, "ovn-dbs-bundle-podman-1|Created\n")),
        )
    _config(tmp_path, monkeypatch, THREE_CONTROLLERS)
    responses: Dict[Tuple[str, str], bytes] = {}
    for addr, ps in zip(THREE_ADDRS, podman):
        responses[(addr, "pacemaker")] = crm
        responses[(addr, "containers")] = ps
    fake = CpRunner(responses)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    return _invoke(*args)


def _container_lines(output: str) -> List[str]:
    return [line for line in output.splitlines() if line.startswith("containers ")]


def test_leftover_only_vip_degrades(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_leftover(tmp_path, monkeypatch, _real_crm())
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert [line for line in lines if line.startswith("stopped:")] == [
        "stopped: ip-192.0.2.16 Stopped"
    ]
    assert _container_lines(result.output) == [
        "containers controller-0: running 14/15",
        "containers controller-1: running 14/16 | leftover rabbitmq-bundle-podman-1",
        "containers controller-2: running 14/16 | leftover ovn-dbs-bundle-podman-1",
    ]
    for line in _container_lines(result.output):
        assert "| other " not in line and "| exited " not in line


def test_leftover_vip_started_is_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crm = _real_crm((REAL_VIP_STOPPED, REAL_VIP_STARTED))
    result = _run_leftover(tmp_path, monkeypatch, crm)
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "overall: OK"
    assert "containers controller-1: running 14/16 | leftover rabbitmq-bundle-podman-1" in lines


def test_leftover_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crm = _real_crm((REAL_VIP_STOPPED, REAL_VIP_STARTED))
    result = _run_leftover(tmp_path, monkeypatch, crm, None, "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["overall"] == "OK"
    assert [c["bundle_leftover"] for c in data["containers"]] == [
        {"items": [], "omitted": 0},
        {"items": ["rabbitmq-bundle-podman-1"], "omitted": 0},
        {"items": ["ovn-dbs-bundle-podman-1"], "omitted": 0},
    ]
    assert all(c["other"] == {"items": [], "omitted": 0} for c in data["containers"])


RABBIT_1_STARTED = (
    "    * rabbitmq-bundle-1\t(ocf:heartbeat:rabbitmq-cluster):\t Started overcloud-controller-0\n"
)
RABBIT_1_STOPPED = "    * rabbitmq-bundle-1\t(ocf:heartbeat:rabbitmq-cluster):\t Stopped\n"
GALERA_BUNDLE = (
    "  * Container bundle set: galera-bundle [cluster.common.tag/mariadb:pcmklatest]:\n"
    "    * galera-bundle-0\t(ocf:heartbeat:galera):\t Promoted overcloud-controller-0\n"
    "    * galera-bundle-1\t(ocf:heartbeat:galera):\t Promoted overcloud-controller-1\n"
    "    * galera-bundle-2\t(ocf:heartbeat:galera):\t Promoted overcloud-controller-2\n"
)


def _vip_ok(*replacements: Tuple[str, str]) -> bytes:
    return _real_crm((REAL_VIP_STOPPED, REAL_VIP_STARTED), *replacements)


def _ctl1(line: str) -> Tuple[bytes, bytes, bytes]:
    """Only controller-1 has a leftover: ``line`` instead of the rabbitmq one."""
    clean = _leftover_podman((RABBIT_LEFTOVER, ""))
    return clean, _leftover_podman((RABBIT_LEFTOVER, line)), clean


def test_leftover_baseline_single_is_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _run_leftover(tmp_path, monkeypatch, _vip_ok(), _ctl1(RABBIT_LEFTOVER))
    assert result.output.splitlines()[0] == "overall: OK"


@pytest.mark.parametrize(
    "crm, line",
    [
        # Leftover of a bundle that is not healthy in pacemaker.
        (_vip_ok((RABBIT_1_STARTED, RABBIT_1_STOPPED)), RABBIT_LEFTOVER),
        # Replica index beyond the bundle size.
        (_vip_ok(), "rabbitmq-bundle-podman-5|Created\n"),
        # Required bundle absent from pacemaker.
        (_vip_ok((GALERA_BUNDLE, "")), "galera-bundle-podman-0|Created\n"),
        # Unknown, non-optional bundle absent from pacemaker.
        (_vip_ok(), "foo-bundle-podman-0|Created\n"),
        # Pacemaker view unusable.
        (b"garbage\n", RABBIT_LEFTOVER),
    ],
)
def test_leftover_negative_is_not_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crm: bytes, line: str
) -> None:
    result = _run_leftover(tmp_path, monkeypatch, crm, _ctl1(line))
    lines = result.output.splitlines()
    assert lines[0] in ("overall: DEGRADED", "overall: UNKNOWN")
    name = line.split("|", 1)[0]
    assert f"containers controller-1: running 14/16 | leftover {name}" in lines


def test_leftover_omitted_is_degraded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    many = "".join(f"rabbitmq-bundle-podman-{i % 3}|Created\n" for i in range(21))
    result = _run_leftover(tmp_path, monkeypatch, _vip_ok(), _ctl1(many))
    lines = result.output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    line = next(x for x in lines if x.startswith("containers controller-1:"))
    assert "(+" in line and "more)" in line
    data = json.loads(_run_leftover(tmp_path, monkeypatch, _vip_ok(), _ctl1(many), "--json").output)
    assert data["containers"][1]["bundle_leftover"]["omitted"] == 1


def test_leftover_fixture_verdict_regression(cfg: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Two controllers, the real crm_mon has the stopped VIP: DEGRADED either way.
    _real(monkeypatch, _real_crm(), (CP / LEFTOVER_FIXTURE).read_bytes())
    lines = _invoke().output.splitlines()
    assert lines[0] == "overall: DEGRADED"
    assert "containers controller-0: running 14/16 | leftover rabbitmq-bundle-podman-1" in lines
