import json
from typing import Any, List

import pytest
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api import hypervisors as hv
from ostack_agent.api import services as svc
from ostack_agent.api.client import FORBIDDEN_MESSAGE
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection

runner = CliRunner()

HV_ID = "a3d9e7c2-6b4f-4e1a-9d8c-2b3a4c5d6e71"
SVC_ID = "c4e8f2a6-1d3b-4f5a-8b7c-9d0e1f2a3b42"
SERVER_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
SECRETS = ["FakeFixtureRabbitPw7", "FakeFixtureSvcPw8", "FakeFixtureCpuModel"]


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    return fake


def _invoke(args: List[str]) -> Any:
    return runner.invoke(app, args)


def _clean(result: Any, conn: FakeConnection) -> None:
    for secret in SECRETS:
        assert secret not in result.output
    assert "cpu_info" not in result.output
    assert conn.compute.write_calls == []


# --- hypervisor -------------------------------------------------------------


def test_hypervisor_list_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "hypervisor"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == list(hv.LIST_COLUMNS)
    assert [line.split()[1] for line in lines[1:]] == [
        "compute-0.example.com",
        "compute-1.example.com",
        "compute-2.example.com",
    ]
    assert lines[1].split()[2:] == ["down", "disabled", "QEMU", "192.0.2.20", "9"]
    assert lines[3].split()[-1] == "-"
    assert result.stderr == ""
    assert conn.compute.calls == ["hypervisors"]
    _clean(result, conn)


def test_hypervisor_list_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "hypervisor", "--json"])
    rows = json.loads(result.stdout)
    assert len(rows) == 3 and all(set(r) == set(hv.LIST_COLUMNS) for r in rows)
    _clean(result, conn)


def test_hypervisor_list_truncated(conn: FakeConnection) -> None:
    base = conn.compute._hypervisors[0]
    conn.compute._hypervisors = [
        dict(base, id=f"id-{i}", hypervisor_hostname=f"compute-{i:03d}.example.com")
        for i in range(60)
    ]
    lines = _invoke(["info", "hypervisor"]).stdout.splitlines()
    assert len(lines) == DEFAULT_MAX_LINES
    assert lines[-1] == f"... {60 - (DEFAULT_MAX_LINES - 2)} more"
    assert len(json.loads(_invoke(["info", "hypervisor", "--json"]).stdout)) == 60


@pytest.mark.parametrize("ref", [HV_ID, "compute-0.example.com"])
def test_hypervisor_show_text(conn: FakeConnection, ref: str) -> None:
    result = _invoke(["info", "hypervisor", ref])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(hv.DETAIL_FIELDS)
    for line in [
        f"id: {HV_ID}",
        "name: compute-0.example.com",
        "type: QEMU",
        "vcpus_used: 48",
        "memory_mb_used: 190000",
        "service_host: compute-0.example.com",
    ]:
        assert line in lines
    assert "rabbit://nova:***@ctrl-0.example.com" in result.stdout
    assert conn.compute.calls == ["find_hypervisor", "get_hypervisor"]
    _clean(result, conn)


def test_hypervisor_show_missing_fields_empty(conn: FakeConnection) -> None:
    result = _invoke(["info", "hypervisor", "compute-2.example.com"])
    assert result.exit_code == 0
    assert "vcpus: -" in result.stdout.splitlines()
    assert "memory_mb: -" in result.stdout.splitlines()


def test_hypervisor_show_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "hypervisor", HV_ID, "--json"])
    data = json.loads(result.stdout)
    assert list(data) == list(hv.DETAIL_FIELDS)
    assert data["running_vms"] == 9
    _clean(result, conn)


def test_hypervisor_not_found(conn: FakeConnection) -> None:
    result = _invoke(["info", "hypervisor", "compute-99.example.com"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "hypervisor not found" in result.stderr


# --- service ----------------------------------------------------------------


def test_service_list_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "service"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == list(svc.LIST_COLUMNS)
    assert len(lines) == 6
    assert lines[1].split()[:6] == [
        SVC_ID,
        "nova-compute",
        "compute-0.example.com",
        "nova",
        "disabled",
        "down",
    ]
    assert lines[4].split()[2:4] == ["ctrl-0.example.com", "internal"]
    assert "nova-conductor" in lines[4] and "nova-scheduler" in lines[5]
    assert conn.compute.calls == ["services"]
    _clean(result, conn)


def test_service_list_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "service", "--json"])
    rows = json.loads(result.stdout)
    assert len(rows) == 5 and all(list(r) == list(svc.DETAIL_FIELDS) for r in rows)
    assert rows[0]["forced_down"] is True
    _clean(result, conn)


def test_service_show_text_and_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "service", SVC_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(svc.DETAIL_FIELDS)
    assert "forced_down: true" in lines
    assert "disabled_reason: maintenance: password=***" in lines
    data = json.loads(_invoke(["info", "service", SVC_ID, "--json"]).stdout)
    assert data["id"] == SVC_ID and data["forced_down"] is True
    _clean(result, conn)


@pytest.mark.parametrize("ref", ["nova-compute", "c4e8f2a6", "compute-0.example.com"])
def test_service_show_requires_exact_id(conn: FakeConnection, ref: str) -> None:
    result = _invoke(["info", "service", ref])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "service not found" in result.stderr


# --- shared -----------------------------------------------------------------


@pytest.mark.parametrize("resource", ["hypervisor", "service"])
@pytest.mark.parametrize("bad_id", ["-x", "a/b", "..", "a b", " "])
def test_invalid_id_rejected(conn: FakeConnection, resource: str, bad_id: str) -> None:
    result = _invoke(["info", resource, "--", bad_id])
    assert result.exit_code == ERROR_EXIT
    assert "invalid ID" in result.stderr
    assert conn.compute.calls == []


@pytest.mark.parametrize("args", [["hypervisor"], ["hypervisor", HV_ID], ["service"]])
def test_forbidden_is_short_and_redacted(conn: FakeConnection, args: List[str]) -> None:
    conn.compute.error = sdk_exc.ForbiddenException(
        "Policy doesn't allow os_compute_api:os-hypervisors:list. token=FakeFixtureTok5"
    )
    result = _invoke(["info"] + args)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureTok5" not in result.output
    assert result.stderr == f"ostack: {FORBIDDEN_MESSAGE}\n"
    assert "os-hypervisors" not in result.output


@pytest.mark.parametrize("found", [{"name": "x"}, {"id": "", "name": "x"}, {"id": None}])
@pytest.mark.parametrize(
    "args, message",
    [
        (["info", "server", "web-01"], "server not found"),
        (["events", "server", "web-01"], "server not found"),
        (["info", "hypervisor", "compute-0.example.com"], "hypervisor not found"),
    ],
)
def test_find_without_id_is_not_found(
    conn: FakeConnection, found: Any, args: List[str], message: str
) -> None:
    conn.compute.find_result = found
    result = _invoke(args)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert message in result.stderr
    assert not {"get_server", "server_actions", "get_hypervisor"} & set(conn.compute.calls)


def test_server_find_with_id_still_resolves(conn: FakeConnection) -> None:
    conn.compute.find_result = {"id": SERVER_ID}
    result = _invoke(["info", "server", "web-01"])
    assert result.exit_code == 0
    assert f"id: {SERVER_ID}" in result.stdout
