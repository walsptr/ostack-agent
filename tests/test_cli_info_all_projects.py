"""`ostack info server|volume|port --all-projects` and the list read limit."""

import json
from typing import Any, Dict, Iterator, List

import pytest
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.agent.tools import run_ostack
from ostack_agent.api import ports as port_fields
from ostack_agent.api import servers as server_fields
from ostack_agent.api import volumes as volume_fields
from ostack_agent.api.client import FORBIDDEN_MESSAGE, ReadOnlyCloud
from ostack_agent.cli import (
    ALL_PROJECTS_USAGE,
    ERROR_EXIT,
    LIST_NOT_READ_LINE,
    MAX_LIST_FETCH,
    MISSING_PROJECT_PORTS,
    app,
)
from tests.fake_cloud import FakeConnection

runner = CliRunner()

CURRENT_PROJECT = "0123456789abcdef0123456789abcdef"
SERVER_PROJECT = "3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e"
LIST_RESOURCES = ("server", "volume", "port")


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    return fake


def _proxy(conn: FakeConnection, resource: str) -> Any:
    return {"server": conn.compute, "volume": conn.block_storage, "port": conn.network}[resource]


# --------------------------------------------------------------------------
# AC1: --all-projects passes the all-projects filter to the SDK
# --------------------------------------------------------------------------


def test_server_all_projects_sdk_arguments(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", "--all-projects"])
    assert result.exit_code == 0, result.output
    assert conn.compute.list_kwargs == [{"details": True, "all_projects": True}]


def test_volume_all_projects_sdk_arguments(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "volume", "--all-projects"])
    assert result.exit_code == 0, result.output
    assert conn.block_storage.list_kwargs == [{"details": True, "all_projects": True}]


def test_port_all_projects_has_no_project_filter(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "port", "--all-projects"])
    assert result.exit_code == 0, result.output
    assert conn.network.list_kwargs == [{}]


def test_facade_all_projects_arguments() -> None:
    fake = FakeConnection()
    cloud = ReadOnlyCloud(lambda: fake)
    cloud.compute.servers(all_projects=True)
    cloud.block_storage.volumes(all_projects=True)
    cloud.network.ports()
    cloud.network.ports(project_id=CURRENT_PROJECT)
    assert fake.compute.list_kwargs == [{"details": True, "all_projects": True}]
    assert fake.block_storage.list_kwargs == [{"details": True, "all_projects": True}]
    assert fake.network.list_kwargs == [{}, {"project_id": CURRENT_PROJECT}]


# --------------------------------------------------------------------------
# AC2: default mode
# --------------------------------------------------------------------------


def test_server_default_has_no_all_projects(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server"])
    assert result.exit_code == 0, result.output
    assert conn.compute.list_kwargs == [{"details": True}]


def test_volume_default_has_no_all_projects(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "volume"])
    assert result.exit_code == 0, result.output
    assert conn.block_storage.list_kwargs == [{"details": True}]


def test_port_default_filters_current_project(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "port"])
    assert result.exit_code == 0, result.output
    assert conn.network.list_kwargs == [{"project_id": CURRENT_PROJECT}]


@pytest.mark.parametrize("current", [None, "", "  "])
def test_port_default_fails_closed_without_current_project(
    conn: FakeConnection, current: Any
) -> None:
    conn.current_project_id = current
    result = runner.invoke(app, ["info", "port"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {MISSING_PROJECT_PORTS}\n"
    assert conn.network.calls == []


def test_port_default_fails_closed_on_invalid_current_project(conn: FakeConnection) -> None:
    conn.current_project_id = "bad/LEAKMARK"
    result = runner.invoke(app, ["info", "port", "--json"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr == "ostack: current project ID from the connection is not a valid ID\n"
    assert "LEAKMARK" not in result.output
    assert conn.network.calls == []


def test_port_all_projects_does_not_need_current_project(conn: FakeConnection) -> None:
    conn.current_project_id = None
    result = runner.invoke(app, ["info", "port", "--all-projects"])
    assert result.exit_code == 0, result.output
    assert conn.network.list_kwargs == [{}]


# --------------------------------------------------------------------------
# AC3: read limit
# --------------------------------------------------------------------------


class CountingList:
    """Stands in for an SDK list generator; counts the items pulled."""

    def __init__(self, base: Dict[str, Any], total: int) -> None:
        self.base = base
        self.total = total
        self.pulled = 0

    def __call__(self, *args: Any, **kwargs: Any) -> Iterator[Dict[str, Any]]:
        return self._items()

    def _items(self) -> Iterator[Dict[str, Any]]:
        for i in range(self.total):
            self.pulled += 1
            yield dict(self.base, id=f"id-{i:05d}", name=f"item-{i}")


def _counting(
    conn: FakeConnection, monkeypatch: pytest.MonkeyPatch, resource: str, total: int
) -> CountingList:
    proxy = _proxy(conn, resource)
    name = {"server": "servers", "volume": "volumes", "port": "ports"}[resource]
    counter = CountingList(getattr(proxy, "_" + name)[0], total)
    monkeypatch.setattr(proxy, name, counter)
    return counter


@pytest.mark.parametrize("resource", LIST_RESOURCES)
@pytest.mark.parametrize("extra", [[], ["--all-projects"]])
def test_list_reads_at_most_limit_plus_one_text(
    conn: FakeConnection, monkeypatch: pytest.MonkeyPatch, resource: str, extra: List[str]
) -> None:
    counter = _counting(conn, monkeypatch, resource, 5000)
    result = runner.invoke(app, ["info", resource] + extra)
    assert result.exit_code == 0, result.output
    assert counter.pulled == MAX_LIST_FETCH + 1
    assert result.stdout.splitlines()[-1] == LIST_NOT_READ_LINE
    assert LIST_NOT_READ_LINE == (
        "... more items not read (limit 500); narrow the query or show one by ID or name"
    )


@pytest.mark.parametrize("resource", LIST_RESOURCES)
@pytest.mark.parametrize("extra", [[], ["--all-projects"]])
def test_list_truncated_json_marker(
    conn: FakeConnection, monkeypatch: pytest.MonkeyPatch, resource: str, extra: List[str]
) -> None:
    counter = _counting(conn, monkeypatch, resource, 5000)
    result = runner.invoke(app, ["info", resource, "--json"] + extra)
    assert result.exit_code == 0, result.output
    assert counter.pulled == MAX_LIST_FETCH + 1
    data = json.loads(result.stdout)
    assert set(data) == {f"{resource}s", "truncated", "limit"}
    assert data["truncated"] is True
    assert data["limit"] == MAX_LIST_FETCH
    rows = data[f"{resource}s"]
    assert len(rows) == MAX_LIST_FETCH
    assert rows[-1]["id"] == f"id-{MAX_LIST_FETCH - 1:05d}"


@pytest.mark.parametrize("resource", LIST_RESOURCES)
def test_list_at_limit_is_not_truncated(
    conn: FakeConnection, monkeypatch: pytest.MonkeyPatch, resource: str
) -> None:
    counter = _counting(conn, monkeypatch, resource, MAX_LIST_FETCH)
    result = runner.invoke(app, ["info", resource, "--json"])
    assert result.exit_code == 0, result.output
    assert counter.pulled == MAX_LIST_FETCH
    rows = json.loads(result.stdout)
    assert isinstance(rows, list) and len(rows) == MAX_LIST_FETCH
    text = runner.invoke(app, ["info", resource]).stdout
    assert LIST_NOT_READ_LINE not in text


def test_facade_max_items_stops_the_generator() -> None:
    fake = FakeConnection()
    counter = CountingList(fake.compute._servers[0], 100)
    fake.compute.servers = counter  # type: ignore[method-assign]
    rows = ReadOnlyCloud(lambda: fake).compute.servers(max_items=7)
    assert len(rows) == 7 and counter.pulled == 7


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "3"])
def test_facade_max_items_must_be_positive_int(bad: Any) -> None:
    cloud = ReadOnlyCloud(FakeConnection)
    with pytest.raises(ValueError):
        cloud.network.ports(max_items=bad)


# --------------------------------------------------------------------------
# AC4: project_id column only in all-projects mode
# --------------------------------------------------------------------------

PROJECT_IDS = {"server": SERVER_PROJECT, "volume": CURRENT_PROJECT, "port": CURRENT_PROJECT}
DEFAULT_COLUMNS = {
    "server": ["id", "name", "status", "host", "flavor", "created"],
    "volume": ["id", "name", "status", "size", "volume_type", "attached_to", "host"],
    "port": [
        "id",
        "name",
        "status",
        "network_id",
        "device_owner",
        "device_id",
        "binding_host_id",
    ],
}


def test_default_columns_are_locked() -> None:
    assert list(server_fields.LIST_COLUMNS) == DEFAULT_COLUMNS["server"]
    assert list(volume_fields.LIST_COLUMNS) == DEFAULT_COLUMNS["volume"]
    assert list(port_fields.LIST_COLUMNS) == DEFAULT_COLUMNS["port"]


@pytest.mark.parametrize("resource", LIST_RESOURCES)
def test_all_projects_adds_project_id_column(conn: FakeConnection, resource: str) -> None:
    text = runner.invoke(app, ["info", resource, "--all-projects"])
    assert text.exit_code == 0, text.output
    assert text.stdout.splitlines()[0].split() == DEFAULT_COLUMNS[resource] + ["project_id"]
    assert PROJECT_IDS[resource] in text.stdout
    rows = json.loads(runner.invoke(app, ["info", resource, "--all-projects", "--json"]).stdout)
    assert rows and all(list(row) == DEFAULT_COLUMNS[resource] + ["project_id"] for row in rows)
    assert {row["project_id"] for row in rows} == {PROJECT_IDS[resource]}


@pytest.mark.parametrize("resource", LIST_RESOURCES)
def test_default_mode_has_no_project_id_column(conn: FakeConnection, resource: str) -> None:
    text = runner.invoke(app, ["info", resource])
    assert text.exit_code == 0, text.output
    assert text.stdout.splitlines()[0].split() == DEFAULT_COLUMNS[resource]
    rows = json.loads(runner.invoke(app, ["info", resource, "--json"]).stdout)
    assert rows and all(list(row) == DEFAULT_COLUMNS[resource] for row in rows)


def test_port_project_id_from_tenant_id() -> None:
    row = port_fields.port_summary({"id": "p", "tenant_id": "t1"}, port_fields.ALL_PROJECTS_COLUMNS)
    assert row["project_id"] == "t1"


# --------------------------------------------------------------------------
# AC5: usage errors, no API call, no echo
# --------------------------------------------------------------------------


@pytest.fixture
def no_cloud(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    calls: List[str] = []

    def _never() -> Any:
        calls.append("open")
        raise AssertionError("_open_cloud must not be called")

    monkeypatch.setattr(cli, "_open_cloud", _never)
    return calls


@pytest.mark.parametrize(
    "argv",
    [
        ["info", "server", "web-LEAKMARK", "--all-projects"],
        ["info", "volume", "--all-projects", "vol-LEAKMARK"],
        ["info", "port", "port-LEAKMARK", "--all-projects", "--json"],
        ["info", "hypervisor", "--all-projects"],
        ["info", "service", "--all-projects"],
        ["info", "agent", "--all-projects"],
        ["info", "flavor", "--all-projects"],
        ["info", "quota", "--all-projects"],
        ["info", "credential", "--all-projects"],
    ],
)
def test_all_projects_usage_errors(no_cloud: List[str], argv: List[str]) -> None:
    result = runner.invoke(app, argv)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {ALL_PROJECTS_USAGE}\n"
    assert "LEAKMARK" not in result.output
    assert no_cloud == []


def test_usage_error_has_the_same_exit_as_other_info_errors(no_cloud: List[str]) -> None:
    other = runner.invoke(app, ["info", "server", "bad/id"])
    usage = runner.invoke(app, ["info", "hypervisor", "--all-projects"])
    assert other.exit_code == usage.exit_code == ERROR_EXIT


# --------------------------------------------------------------------------
# AC6: API errors stay one redacted line
# --------------------------------------------------------------------------


@pytest.mark.parametrize("resource", LIST_RESOURCES)
def test_forbidden_is_fixed_line(conn: FakeConnection, resource: str) -> None:
    _proxy(conn, resource).error = sdk_exc.ForbiddenException(
        "Policy doesn't allow os_compute_api:servers:detail:get_all_tenants LEAKMARK "
        "https://nova.example.test:13774/v2.1/servers/detail?all_tenants=1 "
        "X-Auth-Token: gAAAAAFakeFixtureTokenLEAKMARK"
    )
    result = runner.invoke(app, ["info", resource, "--all-projects"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {FORBIDDEN_MESSAGE}\n"
    assert "LEAKMARK" not in result.output


@pytest.mark.parametrize("resource", LIST_RESOURCES)
def test_other_api_error_is_redacted_one_line(conn: FakeConnection, resource: str) -> None:
    _proxy(conn, resource).error = sdk_exc.HttpException(
        "boom https://admin:FakeFixtureLEAKMARK@keystone.example.test:13000/v3 "
        "password=FakeFixtureLEAKMARK\nsecond line"
    )
    result = runner.invoke(app, ["info", resource, "--all-projects"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.startswith("ostack: HttpException")
    assert result.stderr.count("\n") == 1
    assert "LEAKMARK" not in result.output


# --------------------------------------------------------------------------
# AC7: the agent tool accepts the option (no allowlist change)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("resource", LIST_RESOURCES)
def test_agent_tool_accepts_all_projects(conn: FakeConnection, resource: str) -> None:
    result = run_ostack(["info", resource, "--all-projects", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert all("project_id" in row for row in rows)


def test_agent_tool_usage_error_is_fixed(conn: FakeConnection) -> None:
    result = run_ostack(["info", "quota", "--all-projects"])
    assert result.exit_code == ERROR_EXIT
    assert result.output.strip() == f"ostack: {ALL_PROJECTS_USAGE}"


def test_help_documents_the_option() -> None:
    result = runner.invoke(app, ["info", "--help"], env={"COLUMNS": "200"})
    assert result.exit_code == 0
    text = " ".join(result.stdout.split())
    assert "--all-projects" in text
    assert "project_id column" in text
    assert '"truncated": true' in text
    assert str(MAX_LIST_FETCH) in text
