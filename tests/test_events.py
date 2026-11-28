from ostack_agent.api.events import (
    FULL_COLUMNS,
    JSON_FIELDS,
    TEXT_COLUMNS,
    action_row,
    action_rows,
)
from tests.fake_cloud import load_fixture


def test_text_columns_are_subset_of_json_fields() -> None:
    assert TEXT_COLUMNS == ("start_time", "action", "request_id", "user_id", "message")
    assert set(TEXT_COLUMNS) <= set(JSON_FIELDS)
    assert set(JSON_FIELDS) == set(TEXT_COLUMNS) | {"project_id"}
    assert FULL_COLUMNS == ("request_id",)


def test_rows_sorted_oldest_first() -> None:
    rows = action_rows(load_fixture("server_actions.json"))
    assert [r["action"] for r in rows] == ["create", "stop", "reboot"]
    assert rows[0]["request_id"] == "req-0c9b8a7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d"


def test_row_selects_only_allowlisted_fields() -> None:
    for row in action_rows(load_fixture("server_actions.json")):
        assert tuple(row) == JSON_FIELDS
    raw = load_fixture("server_actions.json")[0]
    row = action_row(raw)
    for dropped in ("events", "instance_uuid", "updated_at", "adminPass", "traceback"):
        assert dropped not in row
    assert "FakeFixtureDetailsMarker" not in repr(row)
    assert "Traceback" not in repr(row)


def test_missing_and_empty_values_become_none() -> None:
    row = action_row({"action": "create", "message": "", "request_id": "req-x"})
    assert row["message"] is None and row["start_time"] is None
    rows = action_rows([{"action": "b", "start_time": "2026-01-01T00:00:00"}, {"action": "a"}])
    assert [r["action"] for r in rows] == ["a", "b"]


def test_accepts_sdk_resource_dict() -> None:
    from openstack.compute.v2.server_action import ServerAction

    raw = load_fixture("server_actions.json")[0]
    resource = ServerAction(server_id=raw["instance_uuid"], **raw)
    row = action_row(resource.to_dict())
    assert row["request_id"] == raw["request_id"]
    assert row["action"] == "reboot"
    assert row["user_id"] == raw["user_id"]
    assert row["project_id"] == raw["project_id"]
    assert row["start_time"] == raw["start_time"]
    assert tuple(row) == JSON_FIELDS
