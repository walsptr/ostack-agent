import json
from typing import Any, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api import volumes as vl
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection, expected_error_prefix

runner = CliRunner()

AVAILABLE_ID = "4b5c6d7e-8f9a-4b0c-9d1e-2f3a4b5c6d01"
IN_USE_ID = "5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02"
ERROR_ID = "6d7e8f9a-0b1c-4d2e-9f3a-4b5c6d7e8f03"
SERVER_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
DB_SERVER_ID = "856d90df-eaf4-44c0-abb6-43b2cb86b324"
PROJECT_ID = "0123456789abcdef0123456789abcdef"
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
    assert conn.compute.calls == [] and conn.identity.calls == []
    _clean(result, conn)


def test_volume_list_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "volume", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert len(rows) == 3 and all(list(r) == list(vl.LIST_COLUMNS) for r in rows)
    assert rows[1]["attached_to"] == SERVER_ID and rows[0]["attached_to"] is None
    assert rows[1]["host"] == BACKEND
    assert conn.compute.calls == [] and conn.identity.calls == []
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
        f"attached_to: web-01 ({SERVER_ID})",
        f"host: {BACKEND}",
        "availability_zone: nova",
        "bootable: true",
        "multiattach: false",
        "encrypted: true",
        f"attachments: {SERVER_ID}:/dev/vda",
        "migration_status: success",
        "replication_status: disabled",
        f"project_id: {PROJECT_ID}",
        "project_name: ops-reader",
    ]:
        assert line in lines
    assert conn.block_storage.calls == ["find_volume", "get_volume"]
    assert conn.compute.calls == ["get_server"]
    assert conn.identity.calls == ["get_project"]
    assert conn.identity.requested_ids == [PROJECT_ID]
    _clean(result, conn)


def test_volume_show_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "volume", "web-01-root", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert list(data) == list(vl.DETAIL_FIELDS)
    assert data["bootable"] is True and data["encrypted"] is True
    assert data["attachments"] == f"{SERVER_ID}:/dev/vda"
    assert data["attached_to"] == f"web-01 ({SERVER_ID})"
    keys = list(data)
    assert keys.index("project_name") == keys.index("project_id") + 1
    assert data["project_id"] == PROJECT_ID and data["project_name"] == "ops-reader"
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
    assert result.stderr.startswith(f"ostack: {expected_error_prefix(error)}")
    assert len(result.stderr.splitlines()) == 1


# --- server and project names (part 3c) ---------------------------------------


def _attach(conn: FakeConnection, server_ids: List[str]) -> None:
    conn.block_storage._volumes[1]["attachments"] = [
        {"server_id": sid, "device": f"/dev/vd{chr(98 + n % 20)}"}
        for n, sid in enumerate(server_ids)
    ]


def test_list_with_attachments_makes_no_lookups(conn: FakeConnection) -> None:
    _attach(conn, [SERVER_ID, DB_SERVER_ID, SERVER_ID])
    for args in (["info", "volume"], ["info", "volume", "--json"]):
        result = _invoke(args)
        assert result.exit_code == 0, result.output
    rows = json.loads(_invoke(["info", "volume", "--json"]).stdout)
    # The list keeps the plain comma separated server IDs, duplicates included.
    assert rows[1]["attached_to"] == f"{SERVER_ID},{DB_SERVER_ID},{SERVER_ID}"
    assert all(list(row) == list(vl.LIST_COLUMNS) for row in rows)
    assert conn.block_storage.calls == ["volumes"] * 3
    assert conn.compute.calls == [] and conn.identity.calls == []


def test_multiattach_servers_in_order_and_deduplicated(conn: FakeConnection) -> None:
    _attach(conn, [DB_SERVER_ID, SERVER_ID, DB_SERVER_ID])
    result = _invoke(["info", "volume", IN_USE_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["attached_to"] == f"db-01 ({DB_SERVER_ID}),web-01 ({SERVER_ID})"
    # attachments is unchanged (one entry per attachment).
    assert data["attachments"] == (
        f"{DB_SERVER_ID}:/dev/vdb,{SERVER_ID}:/dev/vdc,{DB_SERVER_ID}:/dev/vdd"
    )
    assert conn.compute.calls == ["get_server", "get_server"]
    text = _invoke(["info", "volume", IN_USE_ID]).stdout.splitlines()
    assert f"attached_to: db-01 ({DB_SERVER_ID}),web-01 ({SERVER_ID})" in text


def test_server_lookups_capped(conn: FakeConnection) -> None:
    ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(25)]
    conn.compute._servers = [{"id": sid, "name": f"vm-{n}"} for n, sid in enumerate(ids)]
    _attach(conn, ids)
    result = _invoke(["info", "volume", IN_USE_ID, "--json"])
    assert result.exit_code == 0, result.output
    attached = json.loads(result.stdout)["attached_to"].split(",")
    assert conn.compute.calls.count("get_server") == cli.name_lookup.MAX_SERVER_LOOKUPS == 20
    assert attached[:20] == [f"vm-{n} ({sid})" for n, sid in enumerate(ids[:20])]
    assert attached[20:] == ids[20:]


def test_attached_to_list_capped(conn: FakeConnection) -> None:
    limit = cli.name_lookup.MAX_LIST_ITEMS
    ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(limit + 10)]
    _attach(conn, ids)
    data = json.loads(_invoke(["info", "volume", IN_USE_ID, "--json"]).stdout)
    attached = data["attached_to"].split(",")
    assert len(attached) == limit
    assert attached[-1] == "... 11 more"
    assert attached[:-1] == ids[: limit - 1]
    result = _invoke(["info", "volume", IN_USE_ID])
    assert result.exit_code == 0, result.output
    assert len(result.stdout.splitlines()) == len(vl.DETAIL_FIELDS)


@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("Policy does not allow get token=FakeFixtureSrvTok1"),
        sdk_exc.NotFoundException("No Server found"),
        sdk_exc.HttpException("Service Unavailable"),
    ],
)
def test_server_and_project_lookup_failure_keeps_id(conn: FakeConnection, error: Exception) -> None:
    conn.compute.error = error
    conn.identity.get_error = error
    result = _invoke(["info", "volume", IN_USE_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert f"attached_to: {SERVER_ID}" in lines
    assert f"project_id: {PROJECT_ID}" in lines
    assert "project_name: -" in lines
    assert result.stderr == ""
    for text in ("Policy", "Forbidden", "No Server", "Unavailable", "not found"):
        assert text not in result.output
    _clean(result, conn)
    data = json.loads(_invoke(["info", "volume", IN_USE_ID, "--json"]).stdout)
    assert data["attached_to"] == SERVER_ID and data["project_name"] is None
    assert data["project_id"] == PROJECT_ID


def test_unknown_server_and_project_keep_id(conn: FakeConnection) -> None:
    other = "00000000-0000-4000-8000-0000000000aa"
    _attach(conn, [other])
    conn.block_storage._volumes[1]["os-vol-tenant-attr:tenant_id"] = "0000000000004000800000000bbb"
    data = json.loads(_invoke(["info", "volume", IN_USE_ID, "--json"]).stdout)
    assert data["attached_to"] == other and data["project_name"] is None


@pytest.mark.parametrize("facade", ["compute", "identity"])
def test_read_only_violation_in_lookup_propagates(conn: FakeConnection, facade: str) -> None:
    violation = cli.ReadOnlyViolation(f"{facade}: denied")
    if facade == "compute":
        conn.compute.error = violation
    else:
        conn.identity.get_error = violation
    result = _invoke(["info", "volume", IN_USE_ID])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "denied" in result.stderr


def test_lookup_skips_invalid_ids(conn: FakeConnection) -> None:
    _attach(conn, ["../servers/detail", "a b\nattachments: fake"])
    conn.block_storage._volumes[1]["os-vol-tenant-attr:tenant_id"] = "a?b=c"
    result = _invoke(["info", "volume", IN_USE_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["attached_to"] == "../servers/detail,a b attachments: fake"
    assert data["project_id"] == "a?b=c" and data["project_name"] is None
    assert conn.compute.calls == [] and conn.identity.calls == []
    lines = _invoke(["info", "volume", IN_USE_ID]).stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(vl.DETAIL_FIELDS)


def test_no_attachments_or_project_no_lookup(conn: FakeConnection) -> None:
    del conn.block_storage._volumes[0]["os-vol-tenant-attr:tenant_id"]
    result = _invoke(["info", "volume", AVAILABLE_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "attached_to: -" in lines and "project_name: -" in lines
    assert conn.compute.calls == [] and conn.identity.calls == []


def test_lookup_names_are_sanitized(conn: FakeConnection) -> None:
    conn.compute._detail["name"] = "web\nproject_name: fake password=FakeFixtureSrvPw3\x1b[31m"
    conn.identity._items[1]["name"] = "ops\r\nstatus: ok token=FakeFixtureProjTok4" + "x" * 300
    result = _invoke(["info", "volume", IN_USE_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(vl.DETAIL_FIELDS)
    assert "FakeFixtureSrvPw3" not in result.output
    assert "FakeFixtureProjTok4" not in result.output
    assert "\x1b" not in result.output
    attached = [line for line in lines if line.startswith("attached_to: ")][0]
    assert attached.startswith("attached_to: web project_name: fake password=")
    assert attached.endswith(f"({SERVER_ID})")
    data = json.loads(_invoke(["info", "volume", IN_USE_ID, "--json"]).stdout)
    assert "\n" not in data["attached_to"] and "\n" not in data["project_name"]
    assert len(data["project_name"]) <= cli.name_lookup.MAX_NAME_LEN
    assert "FakeFixture" not in json.dumps(data)
