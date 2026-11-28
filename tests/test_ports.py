from openstack.network.v2.port import Port

from ostack_agent.api import ports as pt
from tests.fake_cloud import load_fixture

SUBNET4 = "b1c2d3e4-f5a6-4b7c-8d9e-0f1a2b3c4d21"
SUBNET6 = "c2d3e4f5-a6b7-4c8d-9e0f-1a2b3c4d5e32"
SG1 = "d3e4f5a6-b7c8-4d9e-8f0a-2b3c4d5e6f41"
SG2 = "e4f5a6b7-c8d9-4e0f-9a1b-3c4d5e6f7a52"


def test_detail_from_raw_api_keys() -> None:
    detail = pt.port_detail(load_fixture("ports_list.json")[0])
    assert list(detail) == list(pt.DETAIL_FIELDS)
    assert detail["binding_host_id"] == "compute-1.example.com"
    assert detail["binding_vif_type"] == "ovs"
    assert detail["binding_vnic_type"] == "normal"
    assert detail["fixed_ips"] == f"{SUBNET4}=192.0.2.101,{SUBNET6}=fd00::101"
    assert detail["security_group_ids"] == [SG1, SG2]
    assert detail["admin_state_up"] is True
    assert "FakeFixture" not in repr(detail)


def test_detail_from_sdk_attribute_names() -> None:
    raw = load_fixture("ports_list.json")[0]
    record = Port(**raw).to_dict()
    assert "binding_profile" in record and "binding:host_id" not in record
    detail = pt.port_detail(record)
    assert detail["binding_host_id"] == "compute-1.example.com"
    assert detail["binding_vif_type"] == "ovs"
    assert detail["security_group_ids"] == [SG1, SG2]
    assert detail["admin_state_up"] is True
    assert detail["fixed_ips"].startswith(f"{SUBNET4}=192.0.2.101")
    assert "FakeFixture" not in repr(detail)


def test_unbound_port_fields() -> None:
    detail = pt.port_detail(load_fixture("ports_list.json")[1])
    assert detail["name"] is None
    assert detail["binding_host_id"] is None
    assert detail["admin_state_up"] is False
    assert detail["security_group_ids"] is None


def test_fixed_ips_tolerates_odd_entries() -> None:
    value = [
        {"ip_address": "192.0.2.5"},
        "junk",
        {"subnet_id": "s"},
        {"subnet_id": "s", "ip_address": "192.0.2.6"},
    ]
    assert pt.port_detail({"fixed_ips": value})["fixed_ips"] == "192.0.2.5,s=192.0.2.6"
    assert pt.port_detail({"fixed_ips": "x"})["fixed_ips"] is None


def test_summary_columns_only() -> None:
    row = pt.port_summary(load_fixture("ports_list.json")[0])
    assert list(row) == list(pt.LIST_COLUMNS)
