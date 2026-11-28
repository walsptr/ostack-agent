import json

from ostack_agent.output import (
    DEFAULT_MAX_LINES,
    MAX_VALUE_LEN,
    format_value,
    render_json,
    render_list,
    render_record,
)


def test_format_value_basics() -> None:
    assert format_value(None) == "-"
    assert format_value("") == "-"
    assert format_value([]) == "-"
    assert format_value(True) == "true"
    assert format_value(3) == "3"
    assert format_value({"code": 500, "message": "boom"}) == "code=500 message=boom"
    assert format_value(["a", "b"]) == "a,b"


def test_format_value_single_line_no_control_chars() -> None:
    out = format_value("line1\nline2\r\n\tx\x1b[31mred\x00")
    assert "\n" not in out and "\r" not in out and "\x1b" not in out and "\x00" not in out
    assert out.startswith("line1 line2 x")


def test_render_record_selected_fields_only() -> None:
    record = {"id": "abc", "name": "web", "adminPass": "FakeFixtureAdminPass1", "extra": "x"}
    out = render_record(record, ["id", "name", "missing"])
    assert out.splitlines() == ["id: abc", "name: web", "missing: -"]


def test_render_record_redacts_values() -> None:
    record = {
        "fault": {"message": "via rabbit://nova:FakeFixturePw42@ctrl.example.com:5672/"},
        "password": "FakeFixtureTopPw",
    }
    out = render_record(record, ["fault", "password"])
    assert "FakeFixturePw42" not in out
    assert "FakeFixtureTopPw" not in out
    assert "nova:***@ctrl.example.com" in out


def test_render_record_redacts_before_truncation() -> None:
    # The secret straddles the truncation point; it must still be masked.
    msg = "x" * (MAX_VALUE_LEN - 40) + " rabbit://nova:FakeFixtureLongPw@ctrl.example.com/"
    out = render_record({"m": msg}, ["m"])
    assert "FakeFixture" not in out
    assert len(out) <= len("m: ") + MAX_VALUE_LEN


def test_render_record_line_limit() -> None:
    fields = [f"f{i}" for i in range(100)]
    out = render_record({f: "v" for f in fields}, fields).splitlines()
    assert len(out) == DEFAULT_MAX_LINES
    assert out[-1] == "... 61 more"


def test_render_list_table() -> None:
    rows = [{"id": "1", "name": "a", "x": "hidden"}, {"id": "22", "name": None}]
    out = render_list(rows, ["id", "name"]).splitlines()
    assert out == ["id  name", "1   a", "22  -"]


def test_render_list_empty() -> None:
    assert render_list([], ["id"]) == "(none)"
    assert render_list([], ["id"], empty="(no servers)") == "(no servers)"


def test_render_list_limit_and_more_line() -> None:
    rows = [{"id": str(i)} for i in range(100)]
    out = render_list(rows, ["id"]).splitlines()
    assert len(out) == DEFAULT_MAX_LINES
    assert out[0] == "id"
    assert out[-1] == f"... {100 - (DEFAULT_MAX_LINES - 2)} more"
    assert out[1] == "0"


def test_render_list_exact_fit_has_no_more_line() -> None:
    rows = [{"id": str(i)} for i in range(DEFAULT_MAX_LINES - 1)]
    out = render_list(rows, ["id"]).splitlines()
    assert len(out) == DEFAULT_MAX_LINES
    assert "more" not in out[-1]


def test_render_list_redacts() -> None:
    rows = [{"name": "token=FakeFixtureTok123", "password": "FakeFixturePw"}]
    out = render_list(rows, ["name", "password"])
    assert "FakeFixtureTok123" not in out
    assert "FakeFixturePw" not in out


def test_render_list_cell_single_line() -> None:
    out = render_list([{"name": "a\nb"}], ["name"]).splitlines()
    assert out == ["name", "a b"]


def test_render_json_valid_unlimited_and_redacted() -> None:
    data = [{"id": str(i), "adminPass": "FakeFixtureAdminPass1"} for i in range(100)]
    data[0]["msg"] = "rabbit://nova:FakeFixturePw42@ctrl.example.com/"
    out = render_json(data)
    parsed = json.loads(out)
    assert len(parsed) == 100
    assert "FakeFixture" not in out
    assert parsed[0]["adminPass"] == "***"


class _Leaky:
    def __str__(self) -> str:
        return (
            "conn rabbit://nova:FakeFixtureObjPw@ctrl.example.com:5672/ password=FakeFixtureObjPw2"
        )


def test_render_json_redacts_non_json_objects() -> None:
    out = render_json({"obj": _Leaky(), "items": [_Leaky()]})
    parsed = json.loads(out)
    assert "FakeFixtureObjPw" not in out
    assert "nova:***@ctrl.example.com" in parsed["obj"]
