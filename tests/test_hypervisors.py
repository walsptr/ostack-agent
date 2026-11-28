import warnings

from openstack.compute.v2.hypervisor import Hypervisor

from ostack_agent.api import hypervisors as hv
from ostack_agent.api.client import to_dict
from tests.fake_cloud import load_fixture


def test_detail_from_raw_api_keys() -> None:
    record = load_fixture("hypervisors_list.json")[1]
    detail = hv.hypervisor_detail(record)
    assert list(detail) == list(hv.DETAIL_FIELDS)
    assert detail["name"] == "compute-0.example.com"
    assert detail["type"] == "QEMU"
    assert detail["memory_mb_used"] == 190000
    assert detail["local_gb"] == 446
    assert detail["service_host"] == "compute-0.example.com"
    assert detail["disabled_reason"].startswith("maintenance")
    assert "cpu_info" not in detail


def test_detail_from_sdk_attribute_names() -> None:
    raw = load_fixture("hypervisors_list.json")[0]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        resource = Hypervisor(**raw)
    record = to_dict(resource)
    assert "service_details" in record and "memory_size" in record
    detail = hv.hypervisor_detail(record)
    assert detail["name"] == "compute-1.example.com"
    assert detail["memory_mb"] == 191844
    assert detail["local_gb_used"] == 60
    assert detail["service_host"] == "compute-1.example.com"
    assert detail["vcpus_used"] == 12


def test_sdk_style_dict_without_raw_keys() -> None:
    record = {
        "id": "x1",
        "name": "compute-9.example.com",
        "hypervisor_type": "QEMU",
        "memory_size": 1024,
        "memory_used": 512,
        "local_disk_size": 10,
        "local_disk_used": 0,
        "service_details": {"host": "compute-9.example.com", "disabled_reason": "r"},
    }
    detail = hv.hypervisor_detail(record)
    assert detail["name"] == "compute-9.example.com"
    assert detail["memory_mb"] == 1024 and detail["memory_mb_used"] == 512
    assert detail["local_gb_used"] == 0
    assert detail["disabled_reason"] == "r"


def test_missing_fields_after_microversion_2_88_are_none() -> None:
    detail = hv.hypervisor_detail(load_fixture("hypervisors_list.json")[2])
    for name in ("vcpus", "vcpus_used", "memory_mb", "memory_mb_used", "local_gb", "running_vms"):
        assert detail[name] is None
    assert detail["disabled_reason"] is None


def test_service_not_a_mapping() -> None:
    detail = hv.hypervisor_detail({"id": "x", "service": "weird"})
    assert detail["service_host"] is None


def test_rows_sorted_by_name() -> None:
    rows = hv.hypervisor_rows(load_fixture("hypervisors_list.json") + [{"id": "noname"}])
    assert [r["name"] for r in rows] == [
        None,
        "compute-0.example.com",
        "compute-1.example.com",
        "compute-2.example.com",
    ]
    assert set(rows[0]) == set(hv.LIST_COLUMNS)
