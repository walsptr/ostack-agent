import json
from typing import Any, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api import agents as ag
from ostack_agent.api import ports as pt
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection, expected_error_prefix, load_fixture

runner = CliRunner()

AGENT_ID = "2a3b4c5d-6e7f-4a8b-9c0d-1e2f3a4b5c62"
PORT_ID = "6e7f8a9b-0c1d-4e2f-9a3b-5c6d7e8f9a01"
SUBNET4 = "b1c2d3e4-f5a6-4b7c-8d9e-0f1a2b3c4d21"
SUBNET6 = "c2d3e4f5-a6b7-4c8d-9e0f-1a2b3c4d5e32"
SECRETS = [
    "FakeFixtureBridgeMap",
    "FakeFixtureAgentPw3",
    "FakeFixtureInternalPath",
    "FakeFixturePciSlot",
    "FakeFixtureVifDetail",
    "FakeFixtureVifSecret",
]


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
    for key in ("configurations", "bridge_mappings", "binding:profile", "vif_details"):
        assert key not in result.output
    assert conn.network.write_calls == []
    assert conn.compute.write_calls == []


# --- agent ------------------------------------------------------------------


def test_agent_list_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "agent"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == list(ag.LIST_COLUMNS)
    assert len(lines) == 6
    assert lines[1].split()[0] == AGENT_ID
    assert "compute-0.example.com" in lines[1]
    assert lines[1].split()[-3:] == ["false", "true", "neutron-openvswitch-agent"]
    assert lines[3].split()[-3:] == ["true", "false", "neutron-dhcp-agent"]
    assert "neutron-l3-agent" in lines[4] and "neutron-metadata-agent" in lines[5]
    assert result.stderr == ""
    assert conn.network.calls == ["agents"]
    _clean(result, conn)


def test_agent_list_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "agent", "--json"])
    rows = json.loads(result.stdout)
    assert len(rows) == 5 and all(list(r) == list(ag.LIST_COLUMNS) for r in rows)
    assert rows[0]["alive"] is False and rows[0]["admin_state_up"] is True
    _clean(result, conn)


EMPTY_NOTE = (
    "no agents visible; network agents usually need admin, the list may be filtered by policy"
)


@pytest.fixture
def empty_agents(conn: FakeConnection) -> FakeConnection:
    # Neutron answers 200 with an empty list when policy hides the agents.
    conn.network._agents = load_fixture("network_agents_empty.json")
    return conn


def test_agent_list_empty_text_warns_policy(empty_agents: FakeConnection) -> None:
    result = _invoke(["info", "agent"])
    assert result.exit_code == 0, result.output
    assert result.stdout == f"({EMPTY_NOTE})\n"
    assert "(no agents)" not in result.output
    assert result.stderr == ""
    assert ag.EMPTY_NOTE == EMPTY_NOTE
    assert empty_agents.network.calls == ["agents"]
    _clean(result, empty_agents)


def test_agent_list_empty_json_has_note(empty_agents: FakeConnection) -> None:
    result = _invoke(["info", "agent", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"agents": [], "note": EMPTY_NOTE}
    assert result.stderr == ""
    assert empty_agents.network.calls == ["agents"]
    _clean(result, empty_agents)


def test_agent_list_json_without_note(conn: FakeConnection) -> None:
    rows = json.loads(_invoke(["info", "agent", "--json"]).stdout)
    assert isinstance(rows, list) and rows
    assert "note" not in json.dumps(rows)


def test_agent_show_unchanged_when_list_would_be_empty(empty_agents: FakeConnection) -> None:
    # The note belongs to the list only; a lookup by ID keeps its own error.
    result = _invoke(["info", "agent", AGENT_ID])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "agent not found" in result.stderr
    assert EMPTY_NOTE not in result.output
    assert empty_agents.network.calls == ["get_agent"]


def test_agent_show_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "agent", AGENT_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(ag.DETAIL_FIELDS)
    for line in [
        f"id: {AGENT_ID}",
        "agent_type: Open vSwitch agent",
        "host: compute-0.example.com",
        "availability_zone: -",
        "alive: false",
        "admin_state_up: true",
        "heartbeat_timestamp: 2026-01-15 09:12:40",
        "description: rack 3 password=***",
    ]:
        assert line in lines
    assert conn.network.calls == ["get_agent"]
    _clean(result, conn)


def test_agent_show_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "agent", AGENT_ID, "--json"])
    data = json.loads(result.stdout)
    assert list(data) == list(ag.DETAIL_FIELDS)
    assert data["alive"] is False
    _clean(result, conn)


def test_agent_not_found(conn: FakeConnection) -> None:
    result = _invoke(["info", "agent", "00000000-0000-0000-0000-00000000dead"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "agent not found" in result.stderr


# --- port -------------------------------------------------------------------


def test_port_list_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "port"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == list(pt.LIST_COLUMNS)
    assert len(lines) == 4
    assert lines[1].split() == [
        PORT_ID,
        "web-01-port",
        "ACTIVE",
        "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c11",
        "compute:nova",
        "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515",
        "compute-1.example.com",
    ]
    assert lines[2].split()[1:3] == ["-", "DOWN"]
    assert conn.network.calls == ["ports"]
    _clean(result, conn)


def test_port_list_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "port", "--json"])
    rows = json.loads(result.stdout)
    assert len(rows) == 3 and all(list(r) == list(pt.LIST_COLUMNS) for r in rows)
    _clean(result, conn)


def test_port_list_truncated(conn: FakeConnection) -> None:
    base = conn.network._ports[0]
    conn.network._ports = [dict(base, id=f"port-{i:03d}", name=f"p-{i:03d}") for i in range(45)]
    lines = _invoke(["info", "port"]).stdout.splitlines()
    assert len(lines) == DEFAULT_MAX_LINES
    assert lines[-1] == f"... {45 - (DEFAULT_MAX_LINES - 2)} more"
    assert len(json.loads(_invoke(["info", "port", "--json"]).stdout)) == 45


@pytest.mark.parametrize("ref", [PORT_ID, "web-01-port"])
def test_port_show_text(conn: FakeConnection, ref: str) -> None:
    result = _invoke(["info", "port", ref])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(pt.DETAIL_FIELDS)
    for line in [
        f"id: {PORT_ID}",
        "binding_host_id: compute-1.example.com",
        "mac_address: fa:16:3e:00:00:01",
        f"fixed_ips: {SUBNET4}=192.0.2.101,{SUBNET6}=fd00::101",
        "admin_state_up: true",
        "binding_vif_type: ovs",
        "binding_vnic_type: normal",
        "security_group_ids: d3e4f5a6-b7c8-4d9e-8f0a-2b3c4d5e6f41,"
        "e4f5a6b7-c8d9-4e0f-9a1b-3c4d5e6f7a52",
    ]:
        assert line in lines
    assert conn.network.calls == ["find_port", "get_port"]
    _clean(result, conn)


def test_port_show_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "port", "dhcp-port", "--json"])
    data = json.loads(result.stdout)
    assert list(data) == list(pt.DETAIL_FIELDS)
    assert data["device_owner"] == "network:dhcp"
    assert data["fixed_ips"] == f"{SUBNET4}=192.0.2.2"
    _clean(result, conn)


def test_port_not_found(conn: FakeConnection) -> None:
    result = _invoke(["info", "port", "nope"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "port not found" in result.stderr
    assert conn.network.calls == ["find_port"]


@pytest.mark.parametrize("found", [{"name": "x"}, {"id": "", "name": "x"}, {"id": None}])
def test_port_find_without_id_is_not_found(conn: FakeConnection, found: Any) -> None:
    conn.network.find_result = found
    result = _invoke(["info", "port", "web-01-port"])
    assert result.exit_code == ERROR_EXIT
    assert "port not found" in result.stderr
    assert "get_port" not in conn.network.calls


# --- shared -----------------------------------------------------------------


@pytest.mark.parametrize("resource", ["agent", "port"])
@pytest.mark.parametrize("bad_id", ["-x", "a/b", "..", "a b", " ", "a?b", "a%2f"])
def test_invalid_id_rejected(conn: FakeConnection, resource: str, bad_id: str) -> None:
    result = _invoke(["info", resource, "--", bad_id])
    assert result.exit_code == ERROR_EXIT
    assert "invalid ID" in result.stderr
    assert conn.network.calls == []


@pytest.mark.parametrize("args", [["agent"], ["agent", AGENT_ID], ["port"], ["port", PORT_ID]])
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("Policy doesn't allow get_agent. token=FakeFixtureTok5"),
        ksa_exc.ConnectFailure("unable to connect password=FakeFixtureTok5"),
    ],
)
def test_errors_are_short_and_redacted(
    conn: FakeConnection, args: List[str], error: Exception
) -> None:
    conn.network.error = error
    result = _invoke(["info"] + args)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureTok5" not in result.output
    assert result.stderr.startswith(f"ostack: {expected_error_prefix(error)}")
    assert len(result.stderr.splitlines()) == 1
