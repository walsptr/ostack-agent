"""`ostack logs` for libvirt, ovn-controller and ovn-metadata-agent (M5.4 item 4c).

libvirt and ovn-controller logs carry no request ids: ``--req-id`` is refused
before the config is read; without it they run like every RHOSP service.
ovn-metadata-agent logs through oslo.log, so ``--req-id`` works for it. No real ssh:
the adapter gets a fake runner that returns fixture bytes.
"""

import datetime
import json
from pathlib import Path
from typing import Any, List

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.config import Config, Node
from ostack_agent.platform import rhoso, rhosp
from ostack_agent.platform.rhosp import (
    NO_REQ_ID_MESSAGE,
    NO_REQ_ID_SERVICES,
    SERVICES,
    RhospAdapter,
    RunResult,
    grep_req_command,
    tail_command,
)
from ostack_agent.rhoso_pods import LOG_SOURCES

runner = CliRunner()

LOGS = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "logs"
LIBVIRT = (LOGS / "libvirt.log").read_bytes()
OVN = (LOGS / "ovn-controller.log").read_bytes()
METADATA = (LOGS / "ovn-metadata-agent.log").read_bytes()
PINCTRL = (LOGS / "ovn-controller-pinctrl.log").read_bytes()
UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 1, 15, 10, 30, tzinfo=UTC)
REQ = "req-11111111-aaaa-4bbb-8ccc-000000000001"
METADATA_REQ = "req-33333333-cccc-4ddd-8eee-000000000003"
ADDR = "compute-0.example.test"
B64 = "RkFLRS1ub3QtYS1zZWNyZXQtdmFsdWU="  # base64 of a fictional value
QEMU_LINE = (
    "2026-01-15 10:00:09.900+0000: 12352: debug : qemuMonitorJSONCommand:1 : "
    f"object_add secret,id=sec0,data={B64}\n"
).encode()
SECRETS = (
    B64,
    "FAKE-libvirt-not-a-secret",
    "FAKE-ovn-not-a-secret",
    "FAKE-ovnmeta-not-a-secret",
    "FAKE-pinctrl-not-a-secret",
)
EXPECTED_STDERR = f"ostack: {NO_REQ_ID_MESSAGE}\n"

CONFIG = f"""\
platform: rhosp
ssh_user: ostack-ro
nodes:
  - name: compute-0
    address: {ADDR}
    roles: [compute]
"""


class FakeRunner:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        self.calls.append(list(argv))
        return RunResult(0, self.data, b"")


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = CONFIG) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))


def _fake(monkeypatch: pytest.MonkeyPatch, data: bytes, now: Any = NOW) -> FakeRunner:
    fake = FakeRunner(data)
    monkeypatch.setattr(
        cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake, now=lambda: now)
    )
    return fake


def _adapter(data: bytes, now: Any = NOW) -> Any:
    cfg = Config(
        platform="rhosp",
        ssh_user="ostack-ro",
        nodes=(Node(name="compute-0", address=ADDR, roles=("compute",)),),
    )
    fake = FakeRunner(data)
    return RhospAdapter(cfg, runner=fake, now=lambda: now), fake


# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------


def test_constants() -> None:
    assert NO_REQ_ID_SERVICES == ("libvirt", "ovn-controller")
    assert set(NO_REQ_ID_SERVICES) <= set(SERVICES)
    assert "ovn-metadata-agent" not in NO_REQ_ID_SERVICES
    assert SERVICES[-3:] == ("libvirt", "ovn-controller", "ovn-metadata-agent")
    assert len(SERVICES) == 14
    assert NO_REQ_ID_MESSAGE == (
        "--req-id is not supported for this service (its log has no request ids)"
    )


def test_rhoso_service_lists_unchanged() -> None:
    assert rhoso.EDPM_LOG_SERVICES == ("nova-compute",)
    for service in SERVICES[-3:]:
        assert service not in LOG_SOURCES
        assert service not in rhoso.EDPM_LOG_SERVICES


@pytest.mark.parametrize("service", SERVICES[-3:])
def test_tail_command_allowed(service: str) -> None:
    assert tail_command(service) == f"tail {service} 5000"


@pytest.mark.parametrize("service", NO_REQ_ID_SERVICES)
def test_grep_req_command_refused(service: str) -> None:
    with pytest.raises(ValueError) as info:
        grep_req_command(service, REQ)
    assert str(info.value) == NO_REQ_ID_MESSAGE


# --------------------------------------------------------------------------
# --req-id refused (adapter and CLI), before anything runs
# --------------------------------------------------------------------------


@pytest.mark.parametrize("service", NO_REQ_ID_SERVICES)
def test_adapter_refuses_req_id_before_runner(service: str) -> None:
    adapter, fake = _adapter(LIBVIRT)
    with pytest.raises(ValueError) as info:
        adapter.fetch_logs(service, since=datetime.timedelta(hours=1), req_id=REQ)
    assert str(info.value) == NO_REQ_ID_MESSAGE
    assert fake.calls == []


@pytest.mark.parametrize("service", NO_REQ_ID_SERVICES)
@pytest.mark.parametrize("extra", [[], ["--json"], ["--since", "2h"], ["--node", "compute-0"]])
def test_cli_refuses_req_id_before_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: str, extra: List[str]
) -> None:
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    called: List[Any] = []
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: called.append(cfg))
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda cfg: called.append(cfg))
    monkeypatch.setattr(cli, "load_config", lambda: called.append("config"))
    result = runner.invoke(app, ["logs", service, "--req-id", REQ, *extra])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == EXPECTED_STDERR
    assert called == []
    assert REQ not in result.stderr
    assert "missing.yaml" not in result.stderr


def test_cli_invalid_req_id_still_reported_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    result = runner.invoke(app, ["logs", "libvirt", "--req-id", "req-bad"])
    assert result.exit_code == ERROR_EXIT
    assert "invalid request id" in result.stderr
    assert "req-bad" not in result.stderr


def test_cli_rhoso_still_unknown_without_req_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, "platform: rhoso\n")
    called: List[Any] = []
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda cfg: called.append(cfg))
    for service in SERVICES[-3:]:
        result = runner.invoke(app, ["logs", service])
        assert result.exit_code == ERROR_EXIT
        assert "unknown service for rhoso" in result.stderr
    assert called == []


# --------------------------------------------------------------------------
# Without --req-id: normal reads
# --------------------------------------------------------------------------


def test_adapter_libvirt_records_utc_and_redacted() -> None:
    adapter, fake = _adapter(LIBVIRT + QEMU_LINE)
    result = adapter.fetch_logs("libvirt", since=datetime.timedelta(hours=1))
    assert fake.calls and fake.calls[0][-1] == "tail libvirt 5000"
    stamped = [r for r in result.records if r.timestamp is not None]
    assert stamped
    for record in result.records:
        assert record.service == "libvirt"
        assert record.node == "compute-0"
        assert record.request_ids == ()
    for record in stamped:
        assert record.timestamp.utcoffset() == datetime.timedelta(0)
    # "11:00:08.000+0100" is 10:00:08 UTC.
    assert any(r.timestamp == datetime.datetime(2026, 1, 15, 10, 0, 8, tzinfo=UTC) for r in stamped)
    text = "\n".join(r.message for r in result.records)
    for secret in SECRETS:
        assert secret not in text
    assert "data=***" in text


@pytest.mark.parametrize(
    "service, data", [("ovn-controller", OVN), ("ovn-metadata-agent", METADATA)]
)
def test_adapter_ovn_since_filter(service: str, data: bytes) -> None:
    now = datetime.datetime(2026, 1, 15, 10, 0, 30, tzinfo=UTC)
    adapter, fake = _adapter(data, now)
    everything = adapter.fetch_logs(service, since=datetime.timedelta(minutes=5))
    recent = adapter.fetch_logs(service, since=datetime.timedelta(seconds=25))
    cutoff = now - datetime.timedelta(seconds=25)
    assert fake.calls[0][-1] == f"tail {service} 5000"
    assert len(recent.records) < len(everything.records)
    assert recent.records
    # Unrecognized lines are continuation lines of the record before them.
    assert recent.records[0].timestamp is not None
    for record in recent.records:
        assert record.timestamp is None or record.timestamp >= cutoff
    assert any(r.timestamp is not None and r.timestamp < cutoff for r in everything.records)


@pytest.mark.parametrize(
    "service, data",
    [("libvirt", LIBVIRT + QEMU_LINE), ("ovn-controller", OVN), ("ovn-metadata-agent", METADATA)],
)
def test_cli_text_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: str, data: bytes
) -> None:
    _config(tmp_path, monkeypatch)
    fake = _fake(monkeypatch, data)
    result = runner.invoke(app, ["logs", service, "--since", "1h"])
    assert result.exit_code == 0, result.output
    assert fake.calls[0][-1] == f"tail {service} 5000"
    lines = [line for line in result.stdout.splitlines() if " | " in line]
    assert lines
    assert lines[0].startswith("2026-01-15T10:00:0")
    assert lines[0].split(" | ")[1:3] == ["compute-0", service]
    for secret in SECRETS:
        assert secret not in result.output
    if service == "libvirt":
        assert "data=***" in result.stdout


def test_cli_json_output_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, LIBVIRT + QEMU_LINE)
    result = runner.invoke(app, ["logs", "libvirt", "--since", "1h", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["records"]
    for record in data["records"]:
        assert record["service"] == "libvirt"
        assert record["request_ids"] == []
        assert record["timestamp"] is None or record["timestamp"].endswith("Z")
    for secret in SECRETS:
        assert secret not in result.stdout
    assert "data=***" in result.stdout


def test_cli_since_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, OVN, datetime.datetime(2026, 1, 15, 10, 0, 30, tzinfo=UTC))
    wide = runner.invoke(app, ["logs", "ovn-controller", "--since", "5m"])
    narrow = runner.invoke(app, ["logs", "ovn-controller", "--since", "25s"])
    assert wide.exit_code == 0 and narrow.exit_code == 0
    assert "Claiming lport" in wide.stdout
    assert "opened log file" in wide.stdout
    assert "opened log file" not in narrow.stdout
    assert "Claiming lport" in narrow.stdout


def _pinctrl_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *extra: str) -> Any:
    # now 10:30 UTC, --since 1h: cutoff 09:30, so the 09:00 binding line and
    # the 09:10 DHCPOFFER are outside the window.
    _config(tmp_path, monkeypatch)
    fake = _fake(monkeypatch, PINCTRL)
    argv = ["logs", "ovn-controller", "--since", "1h", "--node", "compute-0", *extra]
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    assert fake.calls[0][-1] == "tail ovn-controller 5000"
    return result


def test_cli_pinctrl_lines_pass_since_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _pinctrl_logs(tmp_path, monkeypatch)
    lines = [line for line in result.stdout.splitlines() if " | " in line]
    assert lines == [
        "2026-01-15T10:00:07.300Z | compute-0 | ovn-controller | INFO | "
        "pinctrl(ovn_pinctrl0): DHCPOFFER 02:00:00:00:00:01 192.0.2.50",
        "2026-01-15T10:00:07.320Z | compute-0 | ovn-controller | INFO | "
        "pinctrl(ovn_pinctrl0): DHCPACK 02:00:00:00:00:01 192.0.2.50",
        "2026-01-15T10:05:00.000Z | compute-0 | ovn-controller | WARNING | "
        "pinctrl(ovn_pinctrl0): Dropped 3 log messages in last 60 seconds "
        "(most recently, 5 seconds ago) due to excessive rate",
        "2026-01-15T10:06:00.000Z | compute-0 | ovn-controller | INFO | "
        "reconnect: ssl:ovsdb.example.invalid:6642: connected",
        "2026-01-15T10:07:00.000Z | compute-0 | ovn-controller | INFO | "
        "pinctrl(ovn_pinctrl0): ssl private key password=***",
    ]
    assert "192.0.2.40" not in result.stdout
    assert "Claiming lport" not in result.stdout
    for secret in SECRETS:
        assert secret not in result.output


def test_cli_pinctrl_lines_pass_since_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    result = _pinctrl_logs(tmp_path, monkeypatch, "--json")
    data = json.loads(result.stdout)
    stamps = [(r["timestamp"], r["level"], r["message"]) for r in data["records"]]
    assert stamps[:3] == [
        (
            "2026-01-15T10:00:07.300Z",
            "INFO",
            "pinctrl(ovn_pinctrl0): DHCPOFFER 02:00:00:00:00:01 192.0.2.50",
        ),
        (
            "2026-01-15T10:00:07.320Z",
            "INFO",
            "pinctrl(ovn_pinctrl0): DHCPACK 02:00:00:00:00:01 192.0.2.50",
        ),
        (
            "2026-01-15T10:05:00.000Z",
            "WARNING",
            "pinctrl(ovn_pinctrl0): Dropped 3 log messages in last 60 seconds "
            "(most recently, 5 seconds ago) due to excessive rate",
        ),
    ]
    assert len(data["records"]) == 5
    for record in data["records"]:
        assert record["timestamp"] is not None
        assert record["service"] == "ovn-controller"
        assert record["node"] == "compute-0"
        assert record["request_ids"] == []
    assert "192.0.2.40" not in result.stdout
    for secret in SECRETS:
        assert secret not in result.stdout
    assert "password=***" in result.stdout


def test_help_lists_new_services_and_paths() -> None:
    result = runner.invoke(app, ["logs", "--help"], terminal_width=400)
    assert result.exit_code == 0
    flat = " ".join(result.output.split())
    for text in (
        "libvirt",
        "ovn-controller",
        "ovn-metadata-agent",
        "libvirt/virtqemud.log",
        "openvswitch/ovn-controller.log",
        "neutron/ovn-metadata-agent.log",
        "no request ids",
    ):
        assert text in flat, text


def test_readme_lists_services_and_paths() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    start = readme.index("### `ostack logs`\n")
    section = " ".join(readme[start : readme.index("\n### ", start + 1)].split())
    for service in rhosp.SERVICES:
        assert f"`{service}`" in section, service
    for path in (
        "`libvirt/virtqemud.log`",
        "`openvswitch/ovn-controller.log`",
        "`neutron/ovn-metadata-agent.log`",
    ):
        assert path in section
    assert NO_REQ_ID_MESSAGE.replace(" ", "") in section.replace(" ", "")


def test_install_doc_covers_new_acl_dirs() -> None:
    root = Path(__file__).resolve().parent.parent
    doc = (root / "node-wrapper" / "INSTALL.md").read_text(encoding="utf-8")
    flat = " ".join(doc.split())
    assert "Step 5 grants read access to `libvirt/` and `openvswitch/`" in flat
    assert "`log not available`" in flat
    assert "The three paths are not verified in a lab yet." in flat
    assert "for d in nova placement neutron keystone glance cinder libvirt openvswitch; do" in doc
    readme = " ".join((root / "README.md").read_text(encoding="utf-8").split())
    assert (
        "wrapper installer grants read access to `libvirt/` and `openvswitch/` where they exist"
    ) in readme
    for text in (
        flat,
        " ".join((root / "README.md").read_text(encoding="utf-8").split()),
        " ".join(
            (root / ".claude" / "skills" / "openstack-rca" / "references" / "rhosp.md")
            .read_text(encoding="utf-8")
            .split()
        ),
        " ".join((root / "CHANGELOG.md").read_text(encoding="utf-8").split()),
    ):
        assert "ACL not installed yet" not in text
        assert "does not grant read access to `libvirt/`" not in text
        assert "Until the node wrapper install grants" not in text
        assert "is not installed yet" not in text


def test_rhosp_reference_log_not_available_is_unknown() -> None:
    ref = (
        Path(__file__).resolve().parent.parent / ".claude/skills/openstack-rca/references/rhosp.md"
    )
    flat = " ".join(ref.read_text(encoding="utf-8").split())
    assert (
        "On a node without `libvirt/` or `openvswitch/` (a controller, or a node installed "
        'before those log ACLs were added) they answer "log not available": that is Unknown, '
        "not ruled out and not evidence."
    ) in flat


# --------------------------------------------------------------------------
# ovn-metadata-agent logs through oslo.log: --req-id works
# --------------------------------------------------------------------------


def test_grep_req_command_metadata_allowed() -> None:
    assert grep_req_command("ovn-metadata-agent", METADATA_REQ).endswith(
        f"grep-req ovn-metadata-agent {METADATA_REQ}"
    )


def test_adapter_metadata_req_id_records() -> None:
    adapter, fake = _adapter(METADATA)
    result = adapter.fetch_logs(
        "ovn-metadata-agent", since=datetime.timedelta(hours=1), req_id=METADATA_REQ
    )
    assert fake.calls and fake.calls[0][-1] == f"grep-req ovn-metadata-agent {METADATA_REQ}"
    assert len(result.records) == 3
    for record in result.records:
        assert record.service == "ovn-metadata-agent"
        assert METADATA_REQ in record.request_ids


def test_cli_metadata_req_id_returns_matching_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch)
    fake = _fake(monkeypatch, METADATA)
    result = runner.invoke(
        app, ["logs", "ovn-metadata-agent", "--req-id", METADATA_REQ, "--since", "1h"]
    )
    assert result.exit_code == 0, result.output
    assert fake.calls[0][-1] == f"grep-req ovn-metadata-agent {METADATA_REQ}"
    lines = [line for line in result.stdout.splitlines() if " | " in line]
    assert len(lines) == 3
    for line in lines:
        assert line.split(" | ")[1:3] == ["compute-0", "ovn-metadata-agent"]
    assert "Failed to provision metadata proxy" in result.stdout
    assert "Remote metadata server returned 404" not in result.stdout
    assert "Metadata proxy for network" not in result.stdout
    for secret in SECRETS:
        assert secret not in result.output


def test_cli_metadata_req_id_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, METADATA)
    result = runner.invoke(
        app, ["logs", "ovn-metadata-agent", "--req-id", METADATA_REQ, "--since", "1h", "--json"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert len(data["records"]) == 3
    for record in data["records"]:
        assert METADATA_REQ in record["request_ids"]
        assert record["timestamp"].endswith("Z")
