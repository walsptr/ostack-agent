import json
from typing import Any, List

import pytest
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import ERROR_EXIT, NOT_IMPLEMENTED_EXIT, app, validate_id
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection

runner = CliRunner()

SHOW_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
SECRETS = [
    "FakeFixtureAdminPass1",
    "FakeFixtureMetaPass2",
    "FakeFixtureAdminPass3",
    "FakeFixturePw42",
]


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    return fake


def _no_secrets(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text
    assert "adminPass" not in text


def test_list_text(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == ["id", "name", "status", "host", "flavor", "created"]
    assert len(lines) == 5
    assert SHOW_ID in result.stdout and "compute-1.example.com" in result.stdout
    assert len(lines) <= DEFAULT_MAX_LINES
    assert result.stderr == ""
    _no_secrets(result.output)
    assert conn.compute.write_calls == []


def test_list_json(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", "--json"])
    assert result.exit_code == 0
    rows = json.loads(result.stdout)
    assert len(rows) == 4
    assert set(rows[0]) == {"id", "name", "status", "host", "flavor", "created"}
    _no_secrets(result.output)


def test_list_truncated_to_max_lines(conn: FakeConnection) -> None:
    base = conn.compute._servers[1]
    conn.compute._servers = [dict(base, id=f"id-{i}", name=f"vm-{i}") for i in range(120)]
    result = runner.invoke(app, ["info", "server"])
    lines = result.stdout.splitlines()
    assert len(lines) == DEFAULT_MAX_LINES
    assert lines[-1] == f"... {120 - (DEFAULT_MAX_LINES - 2)} more"
    json_rows = json.loads(runner.invoke(app, ["info", "server", "--json"]).stdout)
    assert len(json_rows) == 120


def test_show_text(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    out = result.stdout
    for line in [
        f"id: {SHOW_ID}",
        "name: web-01",
        "status: ERROR",
        "task_state: -",
        "vm_state: error",
        "power_state: NOSTATE",
        "host: compute-0.example.com",
        "hypervisor_hostname: compute-0.example.com",
        "flavor: m1.small",
        "addresses: storage-net=192.0.2.115; tenant-net=192.0.2.15,198.51.100.25",
        "created: 2026-01-15T10:20:11Z",
        "updated: 2026-01-15T10:21:03Z",
        "project_id: 3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e",
    ]:
        assert line in out.splitlines()
    assert "fault: code=500 message=MessagingTimeout" in out
    assert "nova:***@ctrl-0.example.com" in out
    assert "Traceback" not in out
    assert len(out.splitlines()) <= DEFAULT_MAX_LINES
    _no_secrets(result.output)
    assert conn.compute.write_calls == []


def test_show_by_name(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", "web-01"])
    assert result.exit_code == 0
    assert f"id: {SHOW_ID}" in result.stdout


def test_show_json(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["id"] == SHOW_ID
    assert data["fault"]["code"] == 500
    assert set(data) == set(cli.server_fields.DETAIL_FIELDS)
    _no_secrets(result.output)


def test_show_not_found(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", "00000000-0000-0000-0000-00000000dead"])
    assert result.exit_code == ERROR_EXIT
    assert result.exit_code not in (0, NOT_IMPLEMENTED_EXIT)
    assert result.stdout == ""
    assert "server not found" in result.stderr


def test_api_error_is_short_and_redacted(conn: FakeConnection) -> None:
    conn.compute.error = sdk_exc.HttpException(
        "failed https://admin:FakeFixtureSecret9@keystone.example.com/v3"
    )
    result = runner.invoke(app, ["info", "server"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureSecret9" not in result.output
    assert len(result.stderr.splitlines()) == 1


def test_cloud_not_set(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    called: List[int] = []
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: called.append(1))
    result = runner.invoke(app, ["info", "server"])
    assert result.exit_code == ERROR_EXIT
    assert result.exit_code not in (0, NOT_IMPLEMENTED_EXIT)
    assert "cloud is not set" in result.stderr
    assert result.stdout == ""
    assert called == []


def test_config_error_reported(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    result = runner.invoke(app, ["info", "server"])
    assert result.exit_code == ERROR_EXIT
    assert "OSTACK_CONFIG" in result.stderr


@pytest.mark.parametrize(
    "bad_id",
    [
        "-rf",
        "--all",
        "a b",
        "a\tb",
        "a\nb",
        "abc\x00",
        "abc\x1b[31m",
        "x" * 256,
        "../os-hypervisors",
        "a?b=c",
        "a#b",
        "a%2Fb",
        "a\\b",
        "a\u200bb\u2028",
        ".",
        "..",
    ],
)
def test_invalid_id_rejected(conn: FakeConnection, bad_id: str) -> None:
    result = runner.invoke(app, ["info", "server", "--", bad_id])
    assert result.exit_code == ERROR_EXIT
    assert "invalid ID" in result.stderr
    assert result.stdout == ""
    assert conn.compute.calls == []


def test_invalid_id_rejected_for_stub_resources_too(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "port", "--", "-x"])
    assert result.exit_code == ERROR_EXIT
    assert "invalid ID" in result.stderr


def test_max_length_id_accepted() -> None:
    assert validate_id("x" * 255) == "x" * 255


def test_unknown_resource_rejected(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "secret"])
    assert result.exit_code == ERROR_EXIT
    assert "unknown resource" in result.stderr
    assert conn.compute.calls == []


@pytest.mark.parametrize("resource", ["hypervisor", "service", "agent", "port", "volume", "quota"])
def test_other_resources_still_stubs(conn: FakeConnection, resource: str) -> None:
    result = runner.invoke(app, ["info", resource])
    assert result.exit_code == NOT_IMPLEMENTED_EXIT
    assert "not implemented yet" in result.stderr
    assert conn.compute.calls == []
