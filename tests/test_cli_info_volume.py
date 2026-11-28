import json
from typing import Any, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api import volumes as vl
from ostack_agent.cli import ERROR_EXIT, NOT_IMPLEMENTED_EXIT, app
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection

runner = CliRunner()

AVAILABLE_ID = "4b5c6d7e-8f9a-4b0c-9d1e-2f3a4b5c6d01"
IN_USE_ID = "5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02"
ERROR_ID = "6d7e8f9a-0b1c-4d2e-9f3a-4b5c6d7e8f03"
SERVER_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
BACKEND = "hostgroup@tripleo_ceph#tripleo_ceph"
FORBIDDEN_KEYS = (
    "metadata",
    "volume_image_metadata",
    "encryption_key_id",
    "connection_info",
    "os-vol-mig-status-attr:name_id",
    "name_id",
    "host_name",
    "attachment_id",
)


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
    assert "FakeFixture" not in result.output
    for key in FORBIDDEN_KEYS:
        assert key not in result.output
    assert conn.block_storage.write_calls == []
    assert conn.compute.write_calls == []
    assert conn.network.write_calls == []


def test_volume_list_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "volume"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == list(vl.LIST_COLUMNS)
    assert len(lines) == 4
    assert lines[1].split() == [AVAILABLE_ID, "data-01", "available", "10", "tripleo", "-", BACKEND]
    assert lines[2].split() == [
        IN_USE_ID,
        "web-01-root",
        "in-use",
        "20",
        "tripleo",
        SERVER_ID,
        BACKEND,
    ]
    assert lines[3].split() == [ERROR_ID, "-", "error", "5", "-", "-", "-"]
    assert result.stderr == ""
    assert conn.block_storage.calls == ["volumes"]
    _clean(result, conn)


def test_volume_list_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "volume", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert len(rows) == 3 and all(list(r) == list(vl.LIST_COLUMNS) for r in rows)
    assert rows[1]["attached_to"] == SERVER_ID and rows[0]["attached_to"] is None
    assert rows[1]["host"] == BACKEND
    _clean(result, conn)


def test_volume_list_empty(conn: FakeConnection) -> None:
    conn.block_storage._volumes = []
    result = _invoke(["info", "volume"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "(no volumes)"


def test_volume_list_truncated(conn: FakeConnection) -> None:
    base = conn.block_storage._volumes[0]
    conn.block_storage._volumes = [
        dict(base, id=f"vol-{i:03d}", name=f"v-{i:03d}") for i in range(45)
    ]
    lines = _invoke(["info", "volume"]).stdout.splitlines()
    assert len(lines) == DEFAULT_MAX_LINES
    assert lines[-1] == f"... {45 - (DEFAULT_MAX_LINES - 2)} more"
    assert len(json.loads(_invoke(["info", "volume", "--json"]).stdout)) == 45


@pytest.mark.parametrize("ref", [IN_USE_ID, "web-01-root"])
def test_volume_show_text(conn: FakeConnection, ref: str) -> None:
    result = _invoke(["info", "volume", ref])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(vl.DETAIL_FIELDS)
    for line in [
        f"id: {IN_USE_ID}",
        "name: web-01-root",
        "status: in-use",
        "size: 20",
        "volume_type: tripleo",
        f"attached_to: {SERVER_ID}",
        f"host: {BACKEND}",
        "availability_zone: nova",
        "bootable: true",
        "multiattach: false",
        "encrypted: true",
        f"attachments: {SERVER_ID}:/dev/vda",
        "migration_status: success",
        "replication_status: disabled",
        "project_id: 0123456789abcdef0123456789abcdef",
    ]:
        assert line in lines
    assert conn.block_storage.calls == ["find_volume", "get_volume"]
    _clean(result, conn)


def test_volume_show_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "volume", "web-01-root", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert list(data) == list(vl.DETAIL_FIELDS)
    assert data["bootable"] is True and data["encrypted"] is True
    assert data["attachments"] == f"{SERVER_ID}:/dev/vda"
    _clean(result, conn)


def test_volume_show_uses_found_id(conn: FakeConnection) -> None:
    conn.block_storage.find_result = {"id": ERROR_ID, "name": "other"}
    result = _invoke(["info", "volume", "web-01-root"])
    assert result.exit_code == 0, result.output
    assert f"id: {ERROR_ID}" in result.stdout.splitlines()


def test_volume_not_found(conn: FakeConnection) -> None:
    result = _invoke(["info", "volume", "nope"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack: volume not found"
    assert conn.block_storage.calls == ["find_volume"]


@pytest.mark.parametrize("found", [{"name": "x"}, {"id": "", "name": "x"}, {"id": None}])
def test_volume_find_without_id_is_not_found(conn: FakeConnection, found: Any) -> None:
    conn.block_storage.find_result = found
    result = _invoke(["info", "volume", "data-01"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == "ostack: volume not found"
    assert "get_volume" not in conn.block_storage.calls


def test_volume_get_not_found(conn: FakeConnection) -> None:
    conn.block_storage.get_error = sdk_exc.NotFoundException("gone token=FakeFixtureTok7")
    result = _invoke(["info", "volume", "data-01"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == "ostack: volume not found"
    assert conn.block_storage.calls == ["find_volume", "get_volume"]


@pytest.mark.parametrize("bad_id", ["-x", "a/b", "..", "a b", " ", "a?b", "a%2f", "a\tb"])
def test_invalid_id_rejected_before_connection(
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
    result = _invoke(["info", "volume", "--", bad_id])
    assert result.exit_code == ERROR_EXIT
    assert "invalid ID" in result.stderr
    assert opened == []


@pytest.mark.parametrize("args", [["volume"], ["volume", IN_USE_ID]])
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("Policy doesn't allow volume:get. token=FakeFixtureTok5"),
        ksa_exc.ConnectFailure("unable to connect password=FakeFixtureTok5"),
    ],
)
def test_errors_are_short_and_redacted(
    conn: FakeConnection, args: List[str], error: Exception
) -> None:
    conn.block_storage.error = error
    result = _invoke(["info"] + args)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureTok5" not in result.output
    assert result.stderr.startswith(f"ostack: {type(error).__name__}")
    assert len(result.stderr.splitlines()) == 1


def test_quota_still_stub(conn: FakeConnection) -> None:
    result = _invoke(["info", "quota"])
    assert result.exit_code == NOT_IMPLEMENTED_EXIT
    assert "not implemented yet" in result.stderr
    assert conn.block_storage.calls == []
