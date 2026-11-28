from typing import Any, Dict, List

import pytest

from ostack_agent.api import quotas as qt
from tests.fake_cloud import load_fixture


def _by_resource(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    return {row["resource"]: (row["limit"], row["in_use"], row["reserved"]) for row in rows}


def test_compute_raw_api_shape() -> None:
    rows = qt.quota_rows("compute", qt.COMPUTE_RESOURCES, load_fixture("compute_quota.json"))
    assert [r["resource"] for r in rows] == [name for name, _ in qt.COMPUTE_RESOURCES]
    assert all(r["service"] == "compute" and list(r) == list(qt.COLUMNS) for r in rows)
    assert _by_resource(rows) == {
        "instances": (10, 4, 0),
        "cores": (20, 18, 2),
        "ram": (51200, 40960, 0),
        "server_groups": (10, 1, 0),
        "server_group_members": (-1, 0, 0),
        "key_pairs": (100, 2, 0),
    }


def test_compute_sdk_shape() -> None:
    record = {
        "cores": 20,
        "instances": 10,
        "ram": -1,
        "key_pairs": None,
        "server_groups": 10,
        "server_group_members": 10,
        "injected_files": 5,
        "metadata_items": 128,
        "fixed_ips": -1,
        "usage": {"cores": 4, "instances": 2, "ram": 8192, "server_groups": 0},
        "reservation": {"cores": 1, "instances": 0},
        "id": None,
        "name": None,
        "location": {"cloud": "FakeFixtureCloud"},
    }
    rows = qt.quota_rows("compute", qt.COMPUTE_RESOURCES, record)
    assert _by_resource(rows) == {
        "instances": (10, 2, 0),
        "cores": (20, 4, 1),
        "ram": (-1, 8192, None),
        "server_groups": (10, 0, None),
        "server_group_members": (10, None, None),
        "key_pairs": (None, None, None),
    }


def test_network_raw_api_shape() -> None:
    rows = qt.quota_rows("network", qt.NETWORK_RESOURCES, load_fixture("network_quota.json"))
    assert [r["resource"] for r in rows] == [
        "networks",
        "subnets",
        "ports",
        "routers",
        "floating_ips",
        "security_groups",
        "security_group_rules",
    ]
    assert _by_resource(rows) == {
        "networks": (100, 3, 0),
        "subnets": (100, 4, 0),
        "ports": (500, 37, 1),
        "routers": (10, 1, 0),
        "floating_ips": (50, 50, 0),
        "security_groups": (10, 2, 0),
        "security_group_rules": (-1, 12, 0),
    }


def test_network_sdk_details_shape() -> None:
    record = {
        "networks": {"limit": 100, "used": 3, "reserved": 0},
        "subnets": {"limit": 100, "used": 4, "reserved": 0},
        "ports": {"limit": 500, "used": 37, "reserved": 1},
        "routers": {"limit": 10, "used": 1, "reserved": 0},
        "floating_ips": {"limit": 50, "used": 50, "reserved": 0},
        "security_groups": {"limit": 10, "used": 2, "reserved": 0},
        "security_group_rules": {"limit": -1, "used": 12, "reserved": 0},
        "rbac_policies": {"limit": 10, "used": 0, "reserved": 0},
        "load_balancers": None,
        "project_id": None,
        "id": None,
        "name": None,
        "location": None,
    }
    raw_rows = qt.quota_rows("network", qt.NETWORK_RESOURCES, load_fixture("network_quota.json"))
    assert qt.quota_rows("network", qt.NETWORK_RESOURCES, record) == raw_rows


def test_network_sdk_plain_limits() -> None:
    rows = qt.quota_rows("network", qt.NETWORK_RESOURCES, {"networks": 100, "ports": -1})
    by = _by_resource(rows)
    assert by["networks"] == (100, None, None)
    assert by["ports"] == (-1, None, None)
    assert by["routers"] == (None, None, None)


def test_volume_raw_api_shape() -> None:
    rows = qt.quota_rows("volume", qt.VOLUME_RESOURCES, load_fixture("volume_quota.json"))
    assert _by_resource(rows) == {
        "volumes": (10, 3, 0),
        "gigabytes": (1000, 35, 0),
        "snapshots": (10, 0, 0),
        "backups": (10, 1, 0),
        "backup_gigabytes": (1000, 20, 0),
    }


def test_volume_sdk_shape() -> None:
    record = {
        "volumes": 10,
        "gigabytes": 1000,
        "snapshots": 10,
        "backups": 10,
        "backup_gigabytes": 1000,
        "per_volume_gigabytes": -1,
        "groups": 10,
        "usage": {"volumes": 3, "gigabytes": 35, "backups": 1, "gigabytes_tripleo": 35},
        "reservation": None,
        "id": None,
    }
    rows = qt.quota_rows("volume", qt.VOLUME_RESOURCES, record)
    assert _by_resource(rows) == {
        "volumes": (10, 3, None),
        "gigabytes": (1000, 35, None),
        "snapshots": (10, None, None),
        "backups": (10, 1, None),
        "backup_gigabytes": (1000, None, None),
    }


@pytest.mark.parametrize("service,resources", qt.SERVICES)
def test_empty_record_gives_all_missing(service: str, resources: Any) -> None:
    rows = qt.quota_rows(service, resources, {})
    assert len(rows) == len(resources)
    assert all(r["limit"] is None and r["in_use"] is None for r in rows)


def test_nested_or_bool_values_are_dropped() -> None:
    record = {"cores": {"limit": {"x": 1}, "in_use": True, "reserved": [1]}}
    row = qt.quota_rows("compute", qt.COMPUTE_RESOURCES, record)[1]
    assert row == {
        "service": "compute",
        "resource": "cores",
        "limit": None,
        "in_use": None,
        "reserved": None,
    }


def test_zero_in_use_is_kept() -> None:
    record = {"cores": {"limit": 0, "in_use": 0, "reserved": 0}}
    row = qt.quota_rows("compute", qt.COMPUTE_RESOURCES, record)[1]
    assert (row["limit"], row["in_use"], row["reserved"]) == (0, 0, 0)


def test_allowlists_exclude_unsafe_or_noisy_fields() -> None:
    names = {name for _, resources in qt.SERVICES for name, _ in resources}
    keys = {key for _, resources in qt.SERVICES for _, srcs in resources for key in srcs}
    for forbidden in (
        "injected_files",
        "injected_file_content_bytes",
        "metadata_items",
        "fixed_ips",
        "per_volume_gigabytes",
        "gigabytes_tripleo",
        "id",
        "location",
        "name",
    ):
        assert forbidden not in names and forbidden not in keys


def test_unavailable_row_and_error_lines() -> None:
    row = qt.unavailable_row("network", "Forbidden:\n" + "x" * 500)
    assert row["resource"] == qt.UNAVAILABLE
    assert row["limit"] is None and row["in_use"] is None and row["reserved"] is None
    assert "\n" not in row["error"] and len(row["error"]) == qt.MAX_ERROR_LEN
    ok = qt.quota_rows("compute", qt.COMPUTE_RESOURCES, {})
    assert qt.error_lines(ok + [row]) == ["network: " + row["error"]]
    assert qt.error_lines(ok) == []


@pytest.mark.parametrize("value", ["20", True, False, None, [1], {"a": 1}])
def test_non_numeric_values_are_dropped(value: Any) -> None:
    row = qt.quota_rows("compute", qt.COMPUTE_RESOURCES, {"cores": value})[1]
    assert row["limit"] is None


def test_float_values_are_kept() -> None:
    row = qt.quota_rows("compute", qt.COMPUTE_RESOURCES, {"cores": 2.5})[1]
    assert row["limit"] == 2.5


def test_short_error_keeps_short_messages() -> None:
    assert qt.short_error("  a\tb  ") == "a b"
