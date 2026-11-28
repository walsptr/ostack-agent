from ostack_agent.api.servers import (
    DETAIL_FIELDS,
    LIST_COLUMNS,
    server_detail,
    server_summary,
)
from tests.fake_cloud import load_fixture


def test_detail_from_raw_api_record() -> None:
    detail = server_detail(load_fixture("server_show.json"))
    assert tuple(detail) == DETAIL_FIELDS
    assert detail["host"] == "compute-0.example.com"
    assert detail["hypervisor_hostname"] == "compute-0.example.com"
    assert detail["vm_state"] == "error"
    assert detail["task_state"] is None
    assert detail["power_state"] == "NOSTATE"
    assert detail["flavor"] == "m1.small"
    assert detail["image"] == "ef2ce75d-5018-4cb6-8239-a6acf1a8eed2"
    assert detail["addresses"] == "storage-net=192.0.2.115; tenant-net=192.0.2.15,198.51.100.25"
    assert detail["fault"]["code"] == 500
    assert "details" not in detail["fault"]
    assert detail["project_id"] == "3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e"
    assert detail["created"] == "2026-01-15T10:20:11Z"


def test_detail_drops_unselected_secrets() -> None:
    detail = server_detail(load_fixture("server_show.json"))
    assert "adminPass" not in detail and "metadata" not in detail


def test_detail_from_sdk_attribute_names() -> None:
    record = {
        "id": "x",
        "compute_host": "compute-1.example.com",
        "hypervisor_hostname": "compute-1.example.com",
        "power_state": 1,
        "task_state": "rebooting",
        "created_at": "c",
        "updated_at": "u",
        "project_id": "p",
        "flavor": {"name": "m1.tiny"},
        "image": {"id": "img"},
        "fault": None,
    }
    detail = server_detail(record)
    assert detail["host"] == "compute-1.example.com"
    assert detail["power_state"] == "RUNNING"
    assert detail["task_state"] == "rebooting"
    assert detail["created"] == "c" and detail["updated"] == "u"
    assert detail["project_id"] == "p"
    assert detail["flavor"] == "m1.tiny"
    assert detail["fault"] is None


def test_boot_from_volume_and_flavor_id() -> None:
    detail = server_detail({"id": "x", "image": "", "flavor": {"id": "42"}, "power_state": 9})
    assert detail["image"] == "(boot from volume)"
    assert detail["flavor"] == "42"
    assert detail["power_state"] == "9"


def test_summary_columns() -> None:
    rows = [server_summary(r) for r in load_fixture("servers_list.json")]
    assert all(tuple(r) == LIST_COLUMNS for r in rows)
    assert rows[1]["host"] == "compute-1.example.com"
    assert rows[3]["host"] is None
