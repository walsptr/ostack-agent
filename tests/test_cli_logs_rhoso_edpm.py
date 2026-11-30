"""Tests for `ostack logs nova-compute` on RHOSO (EDPM nodes over ssh).

No real ssh or oc: ``cli.rhoso_adapter_factory`` is replaced by a
``RhosoAdapter`` whose oc runner fails the test when called and whose ssh
runner is a fake that answers per node address with the fictional RHOSP
nova-compute fixtures. All names and addresses are documentation values.
"""

import datetime
import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import ERROR_EXIT, LOGS_RHOSO_NOT_EDPM, app
from ostack_agent.config import Node
from ostack_agent.detect import Detection
from ostack_agent.platform import rhosp
from ostack_agent.platform.base import RunResult
from ostack_agent.platform.rhoso import RhosoAdapter

runner = CliRunner()

LOGS = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "logs"
LOG0 = (LOGS / "nova-compute.log").read_bytes()
LOG1 = (LOGS / "nova-compute-1.log").read_bytes()
SECRETS = ("FAKEtoken0000", "FAKEpass")
EVIL = "evil-INPUT-zz9"
NOW = datetime.datetime(2026, 1, 15, 10, 30, tzinfo=datetime.timezone.utc)
SVC = "nova-compute"
REQ3 = "req-33333333-cccc-4ddd-8eee-000000000003"

A0 = "192.0.2.31"
A1 = "edpm-compute-1.example.test"
CONFIG = f"""platform: {{platform}}
ssh_user: ostack-ro
nodes:
  - name: edpm-compute-0
    address: {A0}
    roles: [edpm]
  - name: ocp-master-0
    address: 192.0.2.41
    roles: [controller]
  - name: edpm-compute-1
    address: {A1}
    roles: [edpm]
  - name: edpm-upper
    address: 192.0.2.43
    roles: [EDPM]
"""


def ok(data: bytes) -> RunResult:
    return RunResult(0, data, b"")


class FakeSsh:
    def __init__(self, responses: Dict[str, Any]) -> None:
        self.responses = responses
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        assert isinstance(argv, list)
        self.calls.append(list(argv))
        response = self.responses[argv[-2]]
        if isinstance(response, BaseException):
            raise response
        return response  # type: ignore[no-any-return]


def _no_oc(argv: List[str]) -> RunResult:
    raise AssertionError("oc must not run for EDPM logs")


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(path))


def _refuse_rhosp(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(cfg: Any) -> Any:
        raise AssertionError("RHOSP adapter factory must not be used for rhoso")

    monkeypatch.setattr(cli, "rhosp_adapter_factory", refuse)


def _install(monkeypatch: pytest.MonkeyPatch, responses: Dict[str, Any]) -> FakeSsh:
    fake = FakeSsh(responses)

    def factory(config: Any) -> RhosoAdapter:
        return RhosoAdapter(runner=_no_oc, now=lambda: NOW, config=config, ssh_runner=fake)

    monkeypatch.setattr(cli, "rhoso_adapter_factory", factory)
    _refuse_rhosp(monkeypatch)
    return fake


def _detect_rhoso(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    calls: List[str] = []

    def detector(config: Any) -> Detection:
        calls.append(config.platform)
        return Detection(platform="rhoso", source="detected", version="18.0.3")

    monkeypatch.setattr(cli, "platform_detector", detector)
    return calls


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str) -> List[str]:
    _config(tmp_path, monkeypatch, CONFIG.format(platform=platform))
    return _detect_rhoso(monkeypatch)


def _invoke(*args: str) -> Any:
    return runner.invoke(app, ["logs", *args])


def _argv(name: str, address: str, remote: str) -> List[str]:
    return rhosp.ssh_argv(Node(name=name, address=address), "ostack-ro", remote)


def _no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text


PLATFORMS = ["rhoso", "auto"]


# --------------------------------------------------------------------------
# Happy path (criterion 5)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("platform", PLATFORMS)
def test_text_all_edpm_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    calls = _setup(tmp_path, monkeypatch, platform)
    fake = _install(monkeypatch, {A0: ok(LOG0), A1: ok(LOG1)})
    result = _invoke(SVC)
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    remote = rhosp.tail_command(SVC)
    assert fake.calls == [
        _argv("edpm-compute-0", A0, remote),
        _argv("edpm-compute-1", A1, remote),
    ]
    nodes = {line.split(" | ")[1] for line in result.stdout.splitlines() if " | " in line}
    assert nodes == {"edpm-compute-0", "edpm-compute-1"}
    assert calls == ([] if platform == "rhoso" else ["auto"])
    _no_secrets(result.output)


@pytest.mark.parametrize("platform", PLATFORMS)
def test_req_id_since_node_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    _setup(tmp_path, monkeypatch, platform)
    fake = _install(monkeypatch, {A1: ok(LOG1)})
    result = _invoke(SVC, "--req-id", REQ3, "--since", "2h", "--node", "edpm-compute-1", "--json")
    assert result.exit_code == 0, result.output
    assert fake.calls == [_argv("edpm-compute-1", A1, rhosp.grep_req_command(SVC, REQ3))]
    data = json.loads(result.stdout)
    assert data["records"]
    assert {r["node"] for r in data["records"]} == {"edpm-compute-1"}
    assert {r["service"] for r in data["records"]} == {SVC}
    _no_secrets(result.output)


# --------------------------------------------------------------------------
# Failures use node wording (criterion 5)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("platform", PLATFORMS)
def test_all_nodes_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    _setup(tmp_path, monkeypatch, platform)
    _install(
        monkeypatch,
        {A0: RunResult(255, b"", b"denied password=FAKEpass1"), A1: RunResult(2, b"", b"")},
    )
    result = _invoke(SVC)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert lines[0] == "ostack: all nodes failed"
    assert lines[1].startswith("error: edpm-compute-0: ")
    assert lines[2] == "error: edpm-compute-1: request rejected by node wrapper"
    assert "pods" not in result.stderr
    _no_secrets(result.output)


def _many_nodes(count: int) -> str:
    nodes = "".join(
        f"  - name: edpm-{i}\n    address: 192.0.2.{50 + i}\n    roles: [edpm]\n"
        for i in range(count)
    )
    return f"platform: rhoso\nnodes:\n{nodes}"


def test_many_failed_nodes_overflow_says_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, _many_nodes(8))
    responses: Dict[str, Any] = {f"192.0.2.{50 + i}": RunResult(2, b"", b"") for i in range(8)}
    responses["192.0.2.50"] = ok(LOG0)
    _install(monkeypatch, responses)
    result = _invoke(SVC)
    assert result.exit_code == 0, result.output
    assert "more nodes failed" in result.stdout
    assert "more pods failed" not in result.output

    responses["192.0.2.50"] = RunResult(2, b"", b"")
    _install(monkeypatch, responses)
    result = _invoke(SVC)
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.splitlines()[0] == "ostack: all nodes failed"
    assert result.stderr.splitlines()[-1].endswith("more nodes failed")


# --------------------------------------------------------------------------
# Refusals before ssh (criterion 5)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("platform", PLATFORMS)
@pytest.mark.parametrize(
    "node, expected",
    [
        ("ocp-master-0", f"ostack: {LOGS_RHOSO_NOT_EDPM}\n"),
        ("edpm-upper", f"ostack: {LOGS_RHOSO_NOT_EDPM}\n"),
        (EVIL, "ostack: unknown node (not listed in config nodes)\n"),
    ],
)
def test_bad_node_refused_before_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, node: str, expected: str
) -> None:
    _setup(tmp_path, monkeypatch, platform)
    built: List[Any] = []
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda config: built.append(config))
    _refuse_rhosp(monkeypatch)
    result = _invoke(SVC, "--node", node)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == expected
    assert node not in result.stderr
    assert built == []


def test_not_edpm_message_text() -> None:
    assert LOGS_RHOSO_NOT_EDPM == ("ostack logs: node is not an EDPM node (role 'edpm') for rhoso")


@pytest.mark.parametrize(
    "text, args, expected",
    [
        ("platform: rhoso\n", [SVC], "ostack: no EDPM nodes configured (role 'edpm')"),
        (
            "platform: rhoso\nnodes:\n  - name: c0\n    address: 192.0.2.9\n",
            [SVC],
            "ostack: no EDPM nodes configured (role 'edpm')",
        ),
        ("platform: rhoso\n", [SVC, "--node", "c0"], "ostack: no nodes configured"),
    ],
)
def test_no_edpm_nodes_refused_before_ssh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, args: List[str], expected: str
) -> None:
    _config(tmp_path, monkeypatch, text)
    built: List[Any] = []
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda config: built.append(config))
    _refuse_rhosp(monkeypatch)
    result = _invoke(*args)
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.startswith(expected)
    assert built == []


@pytest.mark.parametrize(
    "args", [[SVC, "--req-id", EVIL], [SVC, "--since", EVIL], [SVC, "--since", "31d"]]
)
def test_req_id_and_since_validated_before_config(
    monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    def no_config() -> Any:
        raise AssertionError("config must not be read")

    monkeypatch.setattr(cli, "load_config", no_config)
    calls = _detect_rhoso(monkeypatch)
    result = _invoke(*args)
    assert result.exit_code == ERROR_EXIT
    assert EVIL not in result.stderr
    assert calls == []


@pytest.mark.parametrize("platform", PLATFORMS)
def test_pod_service_node_still_not_supported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    _setup(tmp_path, monkeypatch, platform)
    built: List[Any] = []
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda config: built.append(config))
    _refuse_rhosp(monkeypatch)
    result = _invoke("nova-api", "--node", "edpm-compute-0")
    assert result.exit_code == ERROR_EXIT
    assert result.stderr == f"ostack: {cli.RHOSO_NODE_NOT_SUPPORTED}\n"
    assert built == []


# --------------------------------------------------------------------------
# README (task requirement)
# --------------------------------------------------------------------------


def test_readme_documents_edpm_logs() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    start = readme.index("### `ostack logs` on RHOSO")
    end = readme.find("\n## ", start)
    section = readme[start:end]
    flat = " ".join(section.split())
    assert "$ ostack logs nova-compute" in section
    assert "role `edpm`" in flat
    assert "not verified in a lab" in flat.lower()
    assert LOGS_RHOSO_NOT_EDPM in flat
    _no_secrets(section)
