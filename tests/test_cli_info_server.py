import json
from typing import Any, Dict, List

import pytest
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import ERROR_EXIT, NOT_IMPLEMENTED_EXIT, app, validate_id
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection

runner = CliRunner()

SHOW_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
IMAGE_ID = "ef2ce75d-5018-4cb6-8239-a6acf1a8eed2"
PROJECT_ID = "3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e"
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
        f"image: rhel-9.4-guest ({IMAGE_ID})",
        "project_id: 3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e",
        "project_name: web-team",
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


ROOT_VOL = "5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02"
FLAVOR_ID = "1a2b3c4d-0000-4000-8000-000000000001"


def _volume(volume_id: str, name: str) -> Dict[str, Any]:
    return {"id": volume_id, "name": name, "status": "in-use", "attachments": []}


def test_show_names_text(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(cli.server_fields.DETAIL_FIELDS)
    assert f"volumes: web-01-root ({ROOT_VOL})" in lines
    assert "security_groups: default,web" in lines
    # The record already names the flavor (microversion >= 2.47): no lookup.
    assert "flavor: m1.small" in lines
    assert "get_flavor" not in conn.compute.calls
    assert conn.block_storage.calls == ["get_volume"]
    assert "FakeFixtureConnSecret2" not in result.output
    assert conn.compute.write_calls == [] and conn.block_storage.write_calls == []


def test_show_names_json(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert list(data) == list(cli.server_fields.DETAIL_FIELDS)
    assert data["volumes"] == [f"web-01-root ({ROOT_VOL})"]
    assert data["security_groups"] == ["default", "web"]
    assert data["flavor"] == "m1.small"


def test_show_without_volumes_or_security_groups(conn: FakeConnection) -> None:
    del conn.compute._detail["os-extended-volumes:volumes_attached"]
    del conn.compute._detail["security_groups"]
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert "volumes: -" in result.stdout.splitlines()
    assert "security_groups: -" in result.stdout.splitlines()
    assert conn.block_storage.calls == []
    data = json.loads(runner.invoke(app, ["info", "server", SHOW_ID, "--json"]).stdout)
    assert data["volumes"] == [] and data["security_groups"] == []


@pytest.mark.parametrize("flavor", [{"id": FLAVOR_ID, "links": []}, FLAVOR_ID])
def test_flavor_id_only_is_looked_up_once(conn: FakeConnection, flavor: Any) -> None:
    conn.compute._detail["flavor"] = flavor
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert f"flavor: m1.small ({FLAVOR_ID})" in result.stdout.splitlines()
    assert conn.compute.calls.count("get_flavor") == 1


def test_flavor_lookup_failure_keeps_id(conn: FakeConnection) -> None:
    conn.compute._detail["flavor"] = {"id": "00000000-0000-0000-0000-0000000000ff"}
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert "flavor: 00000000-0000-0000-0000-0000000000ff" in result.stdout.splitlines()
    assert result.stderr == ""
    assert "not found" not in result.output


def test_volume_lookups_cached(conn: FakeConnection) -> None:
    conn.compute._detail["os-extended-volumes:volumes_attached"] = [
        {"id": ROOT_VOL},
        {"id": ROOT_VOL},
        {"id": "4b5c6d7e-8f9a-4b0c-9d1e-2f3a4b5c6d01"},
        {"id": "6d7e8f9a-0b1c-4d2e-9f3a-4b5c6d7e8f03"},
    ]
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["volumes"] == [
        f"web-01-root ({ROOT_VOL})",
        "data-01 (4b5c6d7e-8f9a-4b0c-9d1e-2f3a4b5c6d01)",
        # A volume without a name shows its ID only.
        "6d7e8f9a-0b1c-4d2e-9f3a-4b5c6d7e8f03",
    ]
    assert conn.block_storage.calls.count("get_volume") == 3


def test_volume_lookups_capped(conn: FakeConnection) -> None:
    ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(25)]
    conn.block_storage._volumes = [_volume(v, f"vol-{n}") for n, v in enumerate(ids)]
    conn.compute._detail["os-extended-volumes:volumes_attached"] = [{"id": v} for v in ids]
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    volumes = json.loads(result.stdout)["volumes"]
    assert conn.block_storage.calls.count("get_volume") == 20
    assert volumes[:20] == [f"vol-{n} ({v})" for n, v in enumerate(ids[:20])]
    assert volumes[20:] == ids[20:]


@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("Policy does not allow volume:get"),
        sdk_exc.NotFoundException("No Volume found"),
        sdk_exc.HttpException("Service Unavailable"),
    ],
)
def test_volume_lookup_failure_keeps_id(conn: FakeConnection, error: Exception) -> None:
    conn.block_storage.get_error = error
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert f"volumes: {ROOT_VOL}" in result.stdout.splitlines()
    assert result.stderr == ""
    for text in ("Policy", "Forbidden", "No Volume", "Unavailable", "not found"):
        assert text not in result.output


def test_read_only_violation_in_lookup_propagates(conn: FakeConnection) -> None:
    conn.block_storage.get_error = cli.ReadOnlyViolation("block_storage: denied")
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "denied" in result.stderr


def test_lookup_names_are_sanitized(conn: FakeConnection) -> None:
    conn.block_storage._volumes = [
        _volume(ROOT_VOL, "evil\nflavor: fake password=FakeFixtureVolPw8\x1b[31m")
    ]
    conn.compute._detail["flavor"] = {"id": FLAVOR_ID}
    conn.compute._flavors[0]["name"] = "m1\nsmall token=FakeFixtureFlavorTok9"
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert len(lines) == len(cli.server_fields.DETAIL_FIELDS)
    assert "FakeFixtureVolPw8" not in result.output
    assert "FakeFixtureFlavorTok9" not in result.output
    assert "\x1b" not in result.output
    volumes_line = [line for line in lines if line.startswith("volumes: ")][0]
    assert volumes_line.startswith("volumes: evil flavor: fake password=")
    assert volumes_line.endswith(f"({ROOT_VOL})")
    data = json.loads(runner.invoke(app, ["info", "server", SHOW_ID, "--json"]).stdout)
    assert "\n" not in data["volumes"][0] and "\n" not in data["flavor"]
    assert "FakeFixtureVolPw8" not in json.dumps(data)


def test_lookup_skips_invalid_ids(conn: FakeConnection) -> None:
    conn.compute._detail["os-extended-volumes:volumes_attached"] = [{"id": "../os-volumes"}]
    conn.compute._detail["flavor"] = {"id": "a?b=c"}
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["volumes"] == ["../os-volumes"] and data["flavor"] == "a?b=c"
    assert conn.block_storage.calls == [] and "get_flavor" not in conn.compute.calls


def test_list_makes_no_lookups(conn: FakeConnection) -> None:
    for args in (["info", "server"], ["info", "server", "--json"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
    assert conn.compute.calls == ["servers", "servers"]
    assert conn.block_storage.calls == []
    assert conn.image.calls == [] and conn.identity.calls == []
    rows = json.loads(runner.invoke(app, ["info", "server", "--json"]).stdout)
    assert all(list(row) == list(cli.server_fields.LIST_COLUMNS) for row in rows)


# --- image and project names (part 3b) ---------------------------------------


def test_show_image_and_project_names_json(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    keys = list(data)
    assert keys.index("project_name") == keys.index("project_id") + 1
    assert data["image"] == f"rhel-9.4-guest ({IMAGE_ID})"
    # project_id stays the raw ID; the name is a separate field.
    assert data["project_id"] == PROJECT_ID
    assert data["project_name"] == "web-team"
    assert conn.image.calls == ["get_image"] and conn.image.requested_ids == [IMAGE_ID]
    assert conn.identity.calls == ["get_project"]
    assert conn.identity.requested_ids == [PROJECT_ID]
    assert conn.image.write_calls == [] and conn.identity.write_calls == []


@pytest.mark.parametrize("image", [{"id": IMAGE_ID, "links": []}, IMAGE_ID])
def test_image_id_only_is_looked_up_once(conn: FakeConnection, image: Any) -> None:
    conn.compute._detail["image"] = image
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert f"image: rhel-9.4-guest ({IMAGE_ID})" in result.stdout.splitlines()
    assert conn.image.calls == ["get_image"]


def test_named_image_is_not_looked_up(conn: FakeConnection) -> None:
    conn.compute._detail["image"] = {"id": IMAGE_ID, "name": "golden"}
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert "image: golden" in result.stdout.splitlines()
    assert conn.image.calls == []


@pytest.mark.parametrize("image", ["", None, {}, [], 7])
def test_boot_from_volume_or_malformed_image_no_lookup(conn: FakeConnection, image: Any) -> None:
    conn.compute._detail["image"] = image
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert conn.image.calls == []
    if image in ("", None, {}, []):
        assert "image: (boot from volume)" in result.stdout.splitlines()


@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("Policy does not allow get_image token=FakeFixtureImgTok1"),
        sdk_exc.NotFoundException("No Image found"),
        sdk_exc.HttpException("Service Unavailable"),
    ],
)
def test_image_and_project_lookup_failure_keeps_id(conn: FakeConnection, error: Exception) -> None:
    conn.image.get_error = error
    conn.identity.get_error = error
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert f"image: {IMAGE_ID}" in lines
    assert f"project_id: {PROJECT_ID}" in lines
    assert "project_name: -" in lines
    assert result.stderr == ""
    for text in ("Policy", "Forbidden", "No Image", "Unavailable", "not found", "FakeFixture"):
        assert text not in result.output
    assert conn.image.calls == ["get_image"] and conn.identity.calls == ["get_project"]
    data = json.loads(runner.invoke(app, ["info", "server", SHOW_ID, "--json"]).stdout)
    assert data["image"] == IMAGE_ID and data["project_name"] is None


def test_unknown_image_and_project_keep_id(conn: FakeConnection) -> None:
    conn.compute._detail["image"] = {"id": "00000000-0000-4000-8000-0000000000aa"}
    conn.compute._detail["tenant_id"] = "00000000000040008000000000000bbb"
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["image"] == "00000000-0000-4000-8000-0000000000aa"
    assert data["project_id"] == "00000000000040008000000000000bbb"
    assert data["project_name"] is None
    assert result.stderr == ""


def test_project_without_name_is_empty(conn: FakeConnection) -> None:
    conn.identity._items[0]["name"] = ""
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert "project_name: -" in result.stdout.splitlines()


def test_no_project_id_no_lookup(conn: FakeConnection) -> None:
    del conn.compute._detail["tenant_id"]
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert "project_id: -" in result.stdout.splitlines()
    assert "project_name: -" in result.stdout.splitlines()
    assert conn.identity.calls == []


def test_lookup_skips_invalid_image_and_project_ids(conn: FakeConnection) -> None:
    conn.compute._detail["image"] = {"id": "../v2/images"}
    conn.compute._detail["tenant_id"] = "a?b=c"
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["image"] == "../v2/images" and data["project_name"] is None
    assert conn.image.calls == [] and conn.identity.calls == []


def test_non_string_project_id_no_lookup(conn: FakeConnection) -> None:
    conn.compute._detail["tenant_id"] = 12345
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert conn.identity.calls == []


@pytest.mark.parametrize("facade", ["image", "identity"])
def test_read_only_violation_in_image_or_project_lookup_propagates(
    conn: FakeConnection, facade: str
) -> None:
    getattr(conn, facade).get_error = cli.ReadOnlyViolation(f"{facade}: denied")
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "denied" in result.stderr


def test_image_and_project_names_are_sanitized(conn: FakeConnection) -> None:
    conn.image._items[0]["name"] = "img\nproject_name: fake password=FakeFixtureImgPw7\x1b[31m"
    conn.identity._items[0]["name"] = "team\r\nstatus: ACTIVE token=FakeFixtureProjTok6"
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(cli.server_fields.DETAIL_FIELDS)
    assert "FakeFixtureImgPw7" not in result.output
    assert "FakeFixtureProjTok6" not in result.output
    assert "\x1b" not in result.output
    image_line = [line for line in lines if line.startswith("image: ")][0]
    assert image_line.startswith("image: img project_name: fake password=")
    assert image_line.endswith(f"({IMAGE_ID})")
    project_line = [line for line in lines if line.startswith("project_name: ")][0]
    assert project_line.startswith("project_name: team status: ACTIVE token=")
    data = json.loads(runner.invoke(app, ["info", "server", SHOW_ID, "--json"]).stdout)
    assert "\n" not in data["image"] and "\n" not in data["project_name"]
    assert "FakeFixture" not in json.dumps(data)


def test_long_project_name_is_cut(conn: FakeConnection) -> None:
    conn.identity._items[0]["name"] = "p" * 500
    data = json.loads(runner.invoke(app, ["info", "server", SHOW_ID, "--json"]).stdout)
    assert 0 < len(data["project_name"]) <= cli.name_lookup.MAX_NAME_LEN


# --- list caps and security group names (part 3c) -----------------------------


def test_volume_and_security_group_lists_capped(conn: FakeConnection) -> None:
    limit = cli.name_lookup.MAX_LIST_ITEMS
    ids = [f"00000000-0000-4000-8000-{i:012d}" for i in range(limit + 5)]
    conn.compute._detail["os-extended-volumes:volumes_attached"] = [{"id": v} for v in ids]
    conn.compute._detail["security_groups"] = [{"name": f"sg-{i:03d}"} for i in range(limit + 5)]
    result = runner.invoke(app, ["info", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert len(data["volumes"]) == limit and data["volumes"][-1] == "... 6 more"
    assert len(data["security_groups"]) == limit
    assert data["security_groups"][-1] == "... 6 more"
    # The marker is never looked up; real IDs stay within the lookup cap.
    assert conn.block_storage.calls.count("get_volume") == cli.name_lookup.MAX_VOLUME_LOOKUPS
    text = runner.invoke(app, ["info", "server", SHOW_ID])
    assert text.exit_code == 0, text.output
    lines = text.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(cli.server_fields.DETAIL_FIELDS)
    sg_line = [line for line in lines if line.startswith("security_groups: ")][0]
    assert sg_line.startswith("security_groups: sg-000,sg-001,")


def test_security_group_names_are_sanitized(conn: FakeConnection) -> None:
    conn.compute._detail["security_groups"] = [
        {"name": "sg\nstatus: ACTIVE password=FakeFixtureSgPw5"},
        {"name": "x" * 500},
    ]
    result = runner.invoke(app, ["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == list(cli.server_fields.DETAIL_FIELDS)
    assert "FakeFixtureSgPw5" not in result.output
    data = json.loads(runner.invoke(app, ["info", "server", SHOW_ID, "--json"]).stdout)
    assert "FakeFixtureSgPw5" not in json.dumps(data)
    groups = data["security_groups"]
    assert len(groups) == 2
    assert all("\n" not in g and len(g) <= cli.name_lookup.MAX_NAME_LEN for g in groups)
    assert any(g.startswith("sg status: ACTIVE password=") for g in groups)
