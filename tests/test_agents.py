from openstack.network.v2.agent import Agent

from ostack_agent.api import agents as ag
from tests.fake_cloud import load_fixture


def test_detail_from_raw_api_keys() -> None:
    record = load_fixture("network_agents.json")[2]
    detail = ag.agent_detail(record)
    assert list(detail) == list(ag.DETAIL_FIELDS)
    assert "configurations" not in detail
    assert detail["binary"] == "neutron-dhcp-agent"
    assert detail["alive"] is True
    assert detail["admin_state_up"] is False
    assert detail["topic"] == "dhcp_agent"
    assert detail["heartbeat_timestamp"] == "2026-01-15 10:30:09"


def test_detail_from_sdk_attribute_names() -> None:
    raw = load_fixture("network_agents.json")[1]
    record = Agent(**raw).to_dict()
    assert "alive" not in record and "is_alive" in record
    detail = ag.agent_detail(record)
    assert detail["alive"] is False
    assert detail["admin_state_up"] is True
    assert detail["heartbeat_timestamp"] == "2026-01-15 09:12:40"
    assert detail["host"] == "compute-0.example.com"
    assert "configuration" not in detail and "configurations" not in detail


def test_false_booleans_are_kept() -> None:
    detail = ag.agent_detail({"id": "a", "is_alive": False, "is_admin_state_up": False})
    assert detail["alive"] is False and detail["admin_state_up"] is False
    assert ag.agent_detail({"id": "a"})["alive"] is None


def test_summary_columns_only() -> None:
    row = ag.agent_summary(load_fixture("network_agents.json")[0])
    assert list(row) == list(ag.LIST_COLUMNS)


def test_rows_sorted_by_host_then_binary() -> None:
    rows = ag.agent_rows(load_fixture("network_agents.json"))
    assert [(r["host"], r["binary"]) for r in rows] == [
        ("compute-0.example.com", "neutron-openvswitch-agent"),
        ("compute-1.example.com", "neutron-openvswitch-agent"),
        ("ctrl-0.example.com", "neutron-dhcp-agent"),
        ("ctrl-0.example.com", "neutron-l3-agent"),
        ("ctrl-0.example.com", "neutron-metadata-agent"),
    ]
