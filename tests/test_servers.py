from typing import Any, Optional

import pytest

from ostack_agent.api.names import MAX_LIST_ITEMS, MAX_NAME_LEN
from ostack_agent.api.servers import (
    DETAIL_FIELDS,
    LIST_COLUMNS,
    flavor_lookup_id,
    image_lookup_id,
    server_detail,
    server_summary,
    with_names,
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


def test_detail_field_order() -> None:
    assert DETAIL_FIELDS == (
        "id",
        "name",
        "status",
        "task_state",
        "vm_state",
        "power_state",
        "host",
        "hypervisor_hostname",
        "flavor",
        "image",
        "volumes",
        "addresses",
        "security_groups",
        "fault",
        "created",
        "updated",
        "project_id",
        "project_name",
    )
    assert "project_name" not in LIST_COLUMNS
    assert "volumes" not in LIST_COLUMNS and "security_groups" not in LIST_COLUMNS


def test_detail_volumes_and_security_groups_raw() -> None:
    detail = server_detail(load_fixture("server_show.json"))
    assert detail["volumes"] == ["5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02"]
    assert detail["security_groups"] == ["default", "web"]


def test_detail_volumes_and_security_groups_sdk_names() -> None:
    detail = server_detail(
        {
            "id": "x",
            "attached_volumes": [{"id": "v2"}, {"id": "v1"}, {"id": "v2"}, {}, "junk"],
            "security_groups": [{"name": "b\nc"}, "a", {"name": ""}, None],
        }
    )
    assert detail["volumes"] == ["v2", "v1"]
    assert detail["security_groups"] == ["a", "b c"]


def test_detail_security_group_names_cleaned() -> None:
    detail = server_detail(
        {
            "id": "x",
            "security_groups": [
                {"name": "sg password=FakeFixtureSgPw1"},
                {"name": "g" * 300},
                {"name": "sg password=FakeFixtureSgPw1"},
            ],
        }
    )
    groups = detail["security_groups"]
    assert len(groups) == 2
    assert all("FakeFixtureSgPw1" not in g and len(g) <= MAX_NAME_LEN for g in groups)
    assert "sg password=***" in groups


def test_detail_lists_capped() -> None:
    count = MAX_LIST_ITEMS + 7
    detail = server_detail(
        {
            "id": "x",
            "attached_volumes": [{"id": f"v{i:03d}"} for i in range(count)],
            "security_groups": [{"name": f"sg-{i:03d}"} for i in range(count)],
        }
    )
    for field, prefix in (("volumes", "v"), ("security_groups", "sg-")):
        items = detail[field]
        assert len(items) == MAX_LIST_ITEMS
        assert items[-1] == "... 8 more"
        assert items[:-1] == [f"{prefix}{i:03d}" for i in range(MAX_LIST_ITEMS - 1)]


def test_detail_lists_at_limit_not_capped() -> None:
    detail = server_detail(
        {"id": "x", "attached_volumes": [{"id": f"v{i}"} for i in range(MAX_LIST_ITEMS)]}
    )
    assert len(detail["volumes"]) == MAX_LIST_ITEMS
    assert not any(v.startswith("...") for v in detail["volumes"])


def test_detail_without_volumes_or_security_groups() -> None:
    detail = server_detail({"id": "x"})
    assert detail["volumes"] == [] and detail["security_groups"] == []


@pytest.mark.parametrize(
    "flavor, expected",
    [
        ({"original_name": "m1.small", "vcpus": 1}, None),
        ({"name": "m1.tiny", "id": "f1"}, None),
        ({"id": "f1", "name": None, "original_name": None}, "f1"),
        ({"id": "f1"}, "f1"),
        ("f1", "f1"),
        ({}, None),
        (None, None),
        ("", None),
        # Malformed values never become a lookup.
        ([], None),
        (["f1"], None),
        (42, None),
        (4.2, None),
        (True, None),
        ({"id": 42}, None),
        ({"id": ["f1"]}, None),
        ({"id": ""}, None),
    ],
)
def test_flavor_lookup_id(flavor: Any, expected: Optional[str]) -> None:
    assert flavor_lookup_id({"flavor": flavor}) == expected


def test_with_names() -> None:
    detail = server_detail(
        {"id": "x", "flavor": {"id": "f1"}, "attached_volumes": [{"id": "v1"}, {"id": "v2"}]}
    )
    out = with_names(detail, {"f1": "m1.small"}, {"v1": "data-01"})
    assert out["flavor"] == "m1.small (f1)"
    assert out["volumes"] == ["data-01 (v1)", "v2"]
    assert tuple(out) == DETAIL_FIELDS
    # Pure: the input is not changed.
    assert detail["flavor"] == "f1" and detail["volumes"] == ["v1", "v2"]


def test_with_names_keeps_named_flavor() -> None:
    detail = server_detail({"id": "x", "flavor": {"original_name": "f1"}})
    assert with_names(detail, {}, {})["flavor"] == "f1"


@pytest.mark.parametrize(
    "image, expected",
    [
        ({"id": "i1", "links": []}, "i1"),
        ({"id": "i1", "name": None}, "i1"),
        ("i1", "i1"),
        ({"id": "i1", "name": "cirros"}, None),
        # Boot from volume: Nova sends "".
        ("", None),
        (None, None),
        ({}, None),
        ([], None),
        (["i1"], None),
        (7, None),
        ({"id": 7}, None),
        ({"id": {"id": "i1"}}, None),
    ],
)
def test_image_lookup_id(image: Any, expected: Optional[str]) -> None:
    assert image_lookup_id({"image": image}) == expected


def test_image_lookup_id_missing_key() -> None:
    assert image_lookup_id({}) is None and flavor_lookup_id({}) is None


def test_detail_project_name_is_empty_without_lookup() -> None:
    detail = server_detail(load_fixture("server_show.json"))
    assert detail["project_id"] == "3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e"
    assert detail["project_name"] is None
    # A record field with that name is never taken over.
    assert server_detail({"id": "x", "project_name": "spoofed"})["project_name"] is None


def test_with_names_image_and_project() -> None:
    detail = server_detail({"id": "x", "image": {"id": "i1"}, "tenant_id": "p1"})
    out = with_names(detail, {}, {}, image_names={"i1": "cirros"}, project_name="web-team")
    assert out["image"] == "cirros (i1)"
    assert out["project_id"] == "p1"
    assert out["project_name"] == "web-team"
    assert tuple(out) == DETAIL_FIELDS
    assert detail["image"] == "i1" and detail["project_name"] is None


def test_with_names_unresolved_image_and_project() -> None:
    detail = server_detail({"id": "x", "image": "i1", "tenant_id": "p1"})
    out = with_names(detail, {}, {}, image_names={"other": "x"}, project_name=None)
    assert out["image"] == "i1" and out["project_name"] is None
    assert with_names(detail, {}, {})["image"] == "i1"


def test_with_names_boot_from_volume_untouched() -> None:
    detail = server_detail({"id": "x", "image": ""})
    out = with_names(detail, {}, {}, image_names={"(boot from volume)": "evil"})
    assert out["image"] == "(boot from volume)"
