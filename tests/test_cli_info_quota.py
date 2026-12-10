import json
from typing import Any, Iterator, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api import quotas as qt
from ostack_agent.api.client import FORBIDDEN_MESSAGE
from ostack_agent.cli import ERROR_EXIT, INFO_RESOURCES, app
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection

runner = CliRunner()

CURRENT_PROJECT = "0123456789abcdef0123456789abcdef"
OTHER_PROJECT = "00000000-0000-0000-0000-000000000001"
FORBIDDEN_TEXT = (
    "FakeFixture",
    "injected",
    "metadata_items",
    "fixed_ips",
    "per_volume_gigabytes",
    "gigabytes_tripleo",
    "volumes_tripleo",
    "rbac",
    "subnetpool",
    "location",
)

EXPECTED_TEXT_ROWS = [
    ["compute", "instances", "10", "4", "0"],
    ["compute", "cores", "20", "18", "2"],
    ["compute", "ram", "51200", "40960", "0"],
    ["compute", "server_groups", "10", "1", "0"],
    ["compute", "server_group_members", "-1", "0", "0"],
    ["compute", "key_pairs", "100", "2", "0"],
    ["network", "networks", "100", "3", "0"],
    ["network", "subnets", "100", "4", "0"],
    ["network", "ports", "500", "37", "1"],
    ["network", "routers", "10", "1", "0"],
    ["network", "floating_ips", "50", "50", "0"],
    ["network", "security_groups", "10", "2", "0"],
    ["network", "security_group_rules", "-1", "12", "0"],
    ["volume", "volumes", "10", "3", "0"],
    ["volume", "gigabytes", "1000", "35", "0"],
    ["volume", "snapshots", "10", "0", "0"],
    ["volume", "backups", "10", "1", "0"],
    ["volume", "backup_gigabytes", "1000", "20", "0"],
]


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeConnection]:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    yield fake
    # No quota test may ever reach a write method.
    assert fake.compute.write_calls == []
    assert fake.network.write_calls == []
    assert fake.block_storage.write_calls == []


def _invoke(args: List[str]) -> Any:
    return runner.invoke(app, args)


def _no_leaks(output: str) -> None:
    for text in FORBIDDEN_TEXT:
        assert text not in output


def _quota_project_ids(conn: FakeConnection) -> List[List[str]]:
    return [
        conn.compute.quota_project_ids,
        conn.network.quota_project_ids,
        conn.block_storage.quota_project_ids,
    ]


def test_quota_text_current_project(conn: FakeConnection) -> None:
    result = _invoke(["info", "quota"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == list(qt.COLUMNS)
    assert [line.split() for line in lines[1:]] == EXPECTED_TEXT_ROWS
    assert len(lines) <= DEFAULT_MAX_LINES
    assert result.stderr == ""
    assert _quota_project_ids(conn) == [[CURRENT_PROJECT]] * 3
    _no_leaks(result.output)


def test_quota_explicit_project(conn: FakeConnection) -> None:
    conn.current_project_id = None
    result = _invoke(["info", "quota", OTHER_PROJECT])
    assert result.exit_code == 0, result.output
    assert _quota_project_ids(conn) == [[OTHER_PROJECT]] * 3


def test_quota_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "quota", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert all(list(row) == list(qt.COLUMNS) for row in rows)
    assert [
        [
            row["service"],
            row["resource"],
            str(row["limit"]),
            str(row["in_use"]),
            str(row["reserved"]),
        ]
        for row in rows
    ] == EXPECTED_TEXT_ROWS
    assert rows[1]["limit"] == 20 and rows[4]["limit"] == -1
    _no_leaks(result.stdout)


def test_quota_missing_values_are_dashes(conn: FakeConnection) -> None:
    conn.compute.quota = {"cores": 20, "usage": {"cores": 4}, "reservation": {}}
    result = _invoke(["info", "quota"])
    assert result.exit_code == 0, result.output
    lines = [line.split() for line in result.stdout.splitlines()]
    assert ["compute", "cores", "20", "4", "-"] in lines
    assert ["compute", "instances", "-", "-", "-"] in lines


@pytest.mark.parametrize("value", [None, "", "  "])
def test_quota_no_current_project(conn: FakeConnection, value: Any) -> None:
    conn.current_project_id = value
    result = _invoke(["info", "quota"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "project ID" in result.stderr
    assert len(result.stderr.splitlines()) == 1
    assert _quota_project_ids(conn) == [[], [], []]


def test_quota_invalid_current_project(conn: FakeConnection) -> None:
    conn.current_project_id = "../admin"
    result = _invoke(["info", "quota"])
    assert result.exit_code == ERROR_EXIT
    assert _quota_project_ids(conn) == [[], [], []]


@pytest.mark.parametrize(
    "bad_id", ["-x", "..", "a/b", "a b", " ", "a?b", "a%2f", "x" * 256, "a\tb"]
)
def test_invalid_project_id_rejected_before_connection(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    opened: List[int] = []

    def factory(_cfg: Any) -> Any:
        opened.append(1)
        return lambda: FakeConnection()

    monkeypatch.setattr(cli, "connection_factory", factory)
    result = _invoke(["info", "quota", "--", bad_id])
    assert result.exit_code == ERROR_EXIT
    assert "invalid ID" in result.stderr
    assert opened == []


FAILURES = [
    sdk_exc.ForbiddenException("Policy doesn't allow quota. token=FakeFixtureTok6"),
    ksa_exc.EndpointNotFound("no volumev3 endpoint password=FakeFixtureTok6"),
    sdk_exc.NotFoundException("quota gone token=FakeFixtureTok6"),
]


@pytest.mark.parametrize("error", FAILURES)
@pytest.mark.parametrize("failing", ["compute", "network", "block_storage"])
def test_one_service_failing_degrades(conn: FakeConnection, failing: str, error: Exception) -> None:
    getattr(conn, failing).error = error
    label = {"block_storage": "volume"}.get(failing, failing)
    result = _invoke(["info", "quota"])
    assert result.exit_code == 0, result.output
    assert "FakeFixtureTok6" not in result.output
    lines = result.stdout.splitlines()
    # Table: header + rows of the other services + one all-dash row; then
    # exactly one error line after the table.
    table, errors = lines[:-1], lines[-1:]
    unavailable = [line for line in table if qt.UNAVAILABLE in line]
    assert len(unavailable) == 1
    assert unavailable[0].split() == [label, qt.UNAVAILABLE, "-", "-", "-"]
    if isinstance(error, sdk_exc.NotFoundException):
        assert errors[0] == f"{label}: {label} quota not found"
    elif isinstance(error, sdk_exc.ForbiddenException):
        assert errors[0] == f"{label}: {FORBIDDEN_MESSAGE}"
    else:
        assert errors[0].startswith(f"{label}: {type(error).__name__}")
    message = errors[0][len(label) + 2 :]
    assert 0 < len(message) <= qt.MAX_ERROR_LEN
    other_rows = [row for row in EXPECTED_TEXT_ROWS if row[0] != label]
    assert [line.split() for line in table[1:] if qt.UNAVAILABLE not in line] == other_rows
    # Service order stays compute -> network -> volume.
    services = [line.split()[0] for line in table[1:]]
    assert services == sorted(services, key=["compute", "network", "volume"].index)


def test_one_service_failing_json(conn: FakeConnection) -> None:
    conn.network.error = sdk_exc.ForbiddenException("denied token=FakeFixtureTok6")
    result = _invoke(["info", "quota", "--json"])
    assert result.exit_code == 0, result.output
    assert "FakeFixtureTok6" not in result.stdout
    rows = json.loads(result.stdout)
    failed = [row for row in rows if row["service"] == "network"]
    assert len(failed) == 1
    assert failed[0]["resource"] == qt.UNAVAILABLE
    assert failed[0]["error"] == FORBIDDEN_MESSAGE
    assert set(failed[0]) == set(qt.COLUMNS) | {"error"}
    assert all("error" not in row for row in rows if row["service"] != "network")


def test_long_error_is_one_line_and_capped(conn: FakeConnection) -> None:
    conn.compute.error = ksa_exc.InternalServerError("denied\n" + "y" * 1000)
    result = _invoke(["info", "quota"])
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    row = [x for x in lines if qt.UNAVAILABLE in x][0]
    assert row.split() == ["compute", qt.UNAVAILABLE, "-", "-", "-"]
    assert lines[-1].startswith("compute: InternalServerError: denied y")
    assert len(lines[-1]) <= len("compute: ") + qt.MAX_ERROR_LEN
    assert sum(1 for x in lines if "denied" in x) == 1


@pytest.mark.parametrize("failing", ["compute", "network", "block_storage"])
def test_table_stays_narrow_when_a_service_fails(conn: FakeConnection, failing: str) -> None:
    getattr(conn, failing).error = sdk_exc.ForbiddenException("denied " + "z" * 1000)
    result = _invoke(["info", "quota"])
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    table = lines[:-1]
    assert all(len(line) < 100 for line in table)
    assert len(lines) <= DEFAULT_MAX_LINES
    assert len(result.stdout) < 1200


def test_two_services_failing_print_two_error_lines(conn: FakeConnection) -> None:
    conn.compute.error = sdk_exc.ForbiddenException("denied")
    conn.block_storage.error = ksa_exc.EndpointNotFound("no endpoint")
    result = _invoke(["info", "quota"])
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert lines[-2:] == [
        f"compute: {FORBIDDEN_MESSAGE}",
        "volume: EndpointNotFound: no endpoint",
    ]
    assert len([x for x in lines if qt.UNAVAILABLE in x]) == 2


def test_help_mentions_unverified_project(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "--help"], terminal_width=200)
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "not verified" in text and "default quotas" in text


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_all_services_failing(conn: FakeConnection, json_flag: List[str]) -> None:
    conn.compute.error = sdk_exc.ForbiddenException("denied token=FakeFixtureTok6")
    conn.network.error = ksa_exc.EndpointNotFound("password=FakeFixtureTok6")
    conn.block_storage.error = sdk_exc.NotFoundException("token=FakeFixtureTok6")
    result = _invoke(["info", "quota"] + json_flag)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureTok6" not in result.output
    assert result.stderr.startswith("ostack: quota unavailable")
    assert len(result.stderr.splitlines()) == 1


def test_current_project_lookup_failure_is_redacted(
    conn: FakeConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_self: Any) -> Any:
        raise ksa_exc.Unauthorized("password=FakeFixtureTok6 rejected")

    monkeypatch.setattr(FakeConnection, "current_project_id", property(boom), raising=False)
    result = _invoke(["info", "quota"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureTok6" not in result.output
    assert result.stderr.startswith("ostack: Unauthorized")
    assert _quota_project_ids(conn) == [[], [], []]


def test_every_info_resource_is_implemented() -> None:
    assert set(cli._INFO_HANDLERS) == set(INFO_RESOURCES)
    assert INFO_RESOURCES == (
        "server",
        "hypervisor",
        "service",
        "agent",
        "port",
        "volume",
        "flavor",
        "quota",
        "credential",
    )


def test_unknown_resource_still_rejected(conn: FakeConnection) -> None:
    result = _invoke(["info", "quotas"])
    assert result.exit_code == ERROR_EXIT
    assert "unknown resource" in result.stderr
    assert _quota_project_ids(conn) == [[], [], []]
