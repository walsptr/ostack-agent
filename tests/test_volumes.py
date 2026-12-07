import json

from openstack.block_storage.v3.volume import Volume

from ostack_agent.api import volumes as vl
from tests.fake_cloud import load_fixture

SERVER_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
PROJECT_ID = "0123456789abcdef0123456789abcdef"
BACKEND = "hostgroup@tripleo_ceph#tripleo_ceph"
FORBIDDEN_KEYS = (
    "metadata",
    "volume_image_metadata",
    "encryption_key_id",
    "connection_info",
    "host_name",
    "attachment_id",
    "name_id",
    "migration_id",
)


def _no_leaks(data: object) -> None:
    text = json.dumps(data)
    assert "FakeFixture" not in text
    for key in FORBIDDEN_KEYS:
        assert f'"{key}"' not in text


def test_detail_from_raw_api_keys() -> None:
    detail = vl.volume_detail(load_fixture("volumes_list.json")[1])
    assert list(detail) == list(vl.DETAIL_FIELDS)
    assert detail["status"] == "in-use"
    assert detail["size"] == 20
    assert detail["volume_type"] == "tripleo"
    assert detail["attached_to"] == SERVER_ID
    assert detail["attachments"] == f"{SERVER_ID}:/dev/vda"
    assert detail["host"] == BACKEND
    assert detail["bootable"] is True
    assert detail["encrypted"] is True
    assert detail["multiattach"] is False
    assert detail["migration_status"] == "success"
    assert detail["replication_status"] == "disabled"
    assert detail["project_id"] == PROJECT_ID
    _no_leaks(detail)


def test_detail_from_sdk_attribute_names() -> None:
    raw = load_fixture("volumes_list.json")[1]
    record = Volume(**raw).to_dict()
    assert "is_bootable" in record and "os-vol-host-attr:host" not in record
    detail = vl.volume_detail(record)
    assert detail["host"] == BACKEND
    assert detail["project_id"] == PROJECT_ID
    assert detail["bootable"] is True
    assert detail["encrypted"] is True
    assert detail["multiattach"] is False
    assert detail["migration_status"] == "success"
    assert detail["attachments"] == f"{SERVER_ID}:/dev/vda"
    _no_leaks(detail)


def test_available_and_error_volumes() -> None:
    available, _, error = load_fixture("volumes_list.json")
    row = vl.volume_summary(available)
    assert list(row) == list(vl.LIST_COLUMNS)
    assert row["attached_to"] is None
    assert vl.volume_detail(available)["bootable"] is False
    err = vl.volume_detail(error)
    assert err["name"] is None and err["host"] is None and err["volume_type"] is None
    assert err["attachments"] is None
    _no_leaks(row)


def test_attachments_tolerate_odd_entries() -> None:
    value = [
        {"server_id": "s1", "device": "/dev/vdb", "host_name": "FakeFixtureHost"},
        "junk",
        {"device": "/dev/vdc"},
        {"server_id": "s2"},
    ]
    detail = vl.volume_detail({"attachments": value})
    assert detail["attached_to"] == "s1,s2"
    assert detail["attachments"] == "s1:/dev/vdb,s2"
    assert vl.volume_detail({"attachments": "x"})["attachments"] is None


def test_bool_parsing() -> None:
    assert vl.volume_detail({"bootable": "FALSE"})["bootable"] is False
    assert vl.volume_detail({"is_bootable": True})["bootable"] is True
    assert vl.volume_detail({"bootable": "maybe"})["bootable"] is None
    assert vl.volume_detail({})["encrypted"] is None


def test_project_name_follows_project_id() -> None:
    fields = list(vl.DETAIL_FIELDS)
    assert fields.index("project_name") == fields.index("project_id") + 1
    assert "project_name" not in vl.LIST_COLUMNS
    assert vl.volume_detail(load_fixture("volumes_list.json")[1])["project_name"] is None


def test_attached_server_ids_unique_in_order() -> None:
    record = {
        "attachments": [
            {"server_id": "s2", "device": "/dev/vdb"},
            {"server_id": "s1"},
            {"server_id": "s2", "device": "/dev/vdc"},
            {"server_id": ""},
            "junk",
        ]
    }
    assert vl.attached_server_ids(record) == ["s2", "s1"]
    assert vl.attached_server_ids({}) == []


def test_with_names() -> None:
    detail = vl.volume_detail(
        {
            "id": "v",
            "project_id": PROJECT_ID,
            "attachments": [{"server_id": "s1", "device": "/dev/vdb"}, {"server_id": "s1"}],
        }
    )
    out = vl.with_names(detail, ["s1", "s2\nx"], {"s1": "web-01"}, project_name="ops")
    assert out["attached_to"] == "web-01 (s1),s2 x"
    assert out["attachments"] == "s1:/dev/vdb,s1"
    assert out["project_id"] == PROJECT_ID and out["project_name"] == "ops"
    assert detail["project_name"] is None
    empty = vl.with_names(vl.volume_detail({"id": "v"}), [], {}, project_name="")
    assert empty["attached_to"] is None and empty["project_name"] is None
