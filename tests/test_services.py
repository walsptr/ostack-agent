from openstack.compute.v2.service import Service

from ostack_agent.api import services as svc
from tests.fake_cloud import load_fixture


def test_detail_from_raw_api_keys() -> None:
    record = load_fixture("compute_services.json")[1]
    detail = svc.service_detail(record)
    assert list(detail) == list(svc.DETAIL_FIELDS)
    assert detail["zone"] == "nova"
    assert detail["forced_down"] is True
    assert detail["state"] == "down"


def test_detail_from_sdk_attribute_names() -> None:
    raw = load_fixture("compute_services.json")[0]
    record = Service(**raw).to_dict()
    detail = svc.service_detail(record)
    assert detail["binary"] == "nova-compute"
    assert detail["zone"] == "nova"
    assert detail["forced_down"] is False
    assert detail["host"] == "compute-1.example.com"


def test_sdk_style_dict_without_raw_keys() -> None:
    detail = svc.service_detail({"id": "s", "name": "nova-compute", "availability_zone": "az1"})
    assert detail["binary"] == "nova-compute" and detail["zone"] == "az1"
    assert detail["forced_down"] is None


def test_rows_sorted_by_host_then_binary() -> None:
    rows = svc.service_rows(load_fixture("compute_services.json"))
    assert [(r["host"], r["binary"]) for r in rows] == [
        ("compute-0.example.com", "nova-compute"),
        ("compute-1.example.com", "nova-compute"),
        ("compute-2.example.com", "nova-compute"),
        ("ctrl-0.example.com", "nova-conductor"),
        ("ctrl-0.example.com", "nova-scheduler"),
    ]


def test_find_by_id_is_exact() -> None:
    records = load_fixture("compute_services.json")
    found = svc.find_by_id(records, "7a6b5c4d-3e2f-4a1b-8c9d-0e1f2a3b4c64")
    assert found is not None and found["binary"] == "nova-scheduler"
    assert svc.find_by_id(records, "7a6b5c4d") is None
    assert svc.find_by_id(records, "nova-scheduler") is None
    assert svc.find_by_id(records, "7A6B5C4D-3E2F-4A1B-8C9D-0E1F2A3B4C64") is None


def test_find_by_integer_id() -> None:
    # Microversions < 2.53 return integer IDs.
    found = svc.find_by_id([{"id": 7, "binary": "nova-compute"}], "7")
    assert found is not None and found["id"] == 7
    assert svc.find_by_id([{"binary": "x"}], "None") is None
