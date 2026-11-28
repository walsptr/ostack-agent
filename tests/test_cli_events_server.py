import json
from typing import Any, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api.events import JSON_FIELDS
from ostack_agent.cli import ERROR_EXIT, NOT_IMPLEMENTED_EXIT, app
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection

runner = CliRunner()

SHOW_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
OTHER_ID = "856d90df-eaf4-44c0-abb6-43b2cb86b324"
REQ_CREATE = "req-0c9b8a7d-6e5f-4a3b-8c2d-1e0f9a8b7c6d"
REQ_STOP = "req-9f8e7d6c-5b4a-4392-8170-6f5e4d3c2b1a"
REQ_REBOOT = "req-5d0e6c1a-7b2f-4e3d-9a8c-1f2e3d4c5b6a"
SECRETS = ["FakeFixtureEvtPw7", "FakeFixtureMsgPw5", "FakeFixtureActPass6"]


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    return fake


def _clean(text: str) -> None:
    for secret in SECRETS:
        assert secret not in text
    for marker in ("adminPass", "Traceback", "traceback", "FakeFixtureDetailsMarker", "hostId"):
        assert marker not in text


def test_text_output_sorted_with_full_request_ids(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["events", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == ["start_time", "action", "request_id", "user_id", "message"]
    assert len(lines) == 4
    assert [line.split()[1] for line in lines[1:]] == ["create", "stop", "reboot"]
    assert lines[1].split()[2] == REQ_CREATE
    assert lines[2].split()[2] == REQ_STOP
    assert lines[3].split()[2] == REQ_REBOOT
    assert lines[1].split()[0] == "2026-01-15T10:20:11.000000"
    assert lines[1].rstrip().endswith("-")  # null message
    assert "rabbit://nova:***@ctrl-0.example.com" in lines[2]
    assert result.stderr == ""
    _clean(result.output)
    assert conn.compute.calls == ["find_server", "server_actions"]
    assert conn.compute.action_server_ids == [SHOW_ID]
    assert conn.compute.write_calls == []


def test_resolves_name_to_id(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["events", "server", "web-01"])
    assert result.exit_code == 0, result.output
    assert conn.compute.action_server_ids == [SHOW_ID]
    assert REQ_REBOOT in result.stdout


def test_json_output(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["events", "server", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert [r["request_id"] for r in rows] == [REQ_CREATE, REQ_STOP, REQ_REBOOT]
    for row in rows:
        assert tuple(row) == JSON_FIELDS
    assert rows[0]["project_id"] == "3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e"
    assert rows[0]["message"] is None
    assert "nova:***@" in rows[1]["message"]
    _clean(result.output)
    assert conn.compute.write_calls == []


def test_no_actions(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["events", "server", OTHER_ID])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "(no actions)"
    assert json.loads(runner.invoke(app, ["events", "server", OTHER_ID, "--json"]).stdout) == []


def test_truncation_keeps_newest(conn: FakeConnection) -> None:
    base = conn.compute._actions[SHOW_ID][1]
    conn.compute._actions[SHOW_ID] = [
        dict(
            base, start_time=f"2026-01-15T10:{i // 60:02d}:{i % 60:02d}", request_id=f"req-{i:04d}"
        )
        for i in reversed(range(100))
    ]
    result = runner.invoke(app, ["events", "server", SHOW_ID])
    lines = result.stdout.splitlines()
    assert len(lines) == DEFAULT_MAX_LINES
    assert lines[0].split()[0] == "start_time"
    hidden = 100 - (DEFAULT_MAX_LINES - 2)
    assert lines[1] == f"... {hidden} earlier"
    assert lines[2].split()[2] == f"req-{hidden:04d}"
    assert lines[-1].split()[2] == "req-0099"
    json_rows = json.loads(runner.invoke(app, ["events", "server", SHOW_ID, "--json"]).stdout)
    assert len(json_rows) == 100


def test_long_request_id_not_cut(conn: FakeConnection) -> None:
    long_req = "req-" + "a" * 70
    conn.compute._actions[SHOW_ID][0]["request_id"] = long_req
    result = runner.invoke(app, ["events", "server", SHOW_ID])
    assert long_req in result.stdout.split()


def test_not_found(conn: FakeConnection) -> None:
    result = runner.invoke(app, ["events", "server", "00000000-0000-0000-0000-00000000dead"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "server not found" in result.stderr
    assert "server_actions" not in conn.compute.calls


def test_actions_not_found_maps_to_server_not_found(conn: FakeConnection) -> None:
    # find_server resolves the server, but listing its actions returns 404
    # (e.g. deleted in between).
    def missing(server: str, **_: Any) -> Any:
        raise sdk_exc.NotFoundException("No Server found for " + server)

    conn.compute.server_actions = missing  # type: ignore[method-assign]
    result = runner.invoke(app, ["events", "server", SHOW_ID])
    assert result.exit_code == ERROR_EXIT
    assert "server not found" in result.stderr


@pytest.mark.parametrize(
    "bad",
    [
        "-rf",
        "--json",
        "a/b",
        "../os-hypervisors",
        "..",
        ".",
        "a b",
        "x\ty",
        "a?b",
        "a#b",
        "a%2f",
        "x" * 256,
    ],
)
def test_invalid_id_rejected_without_api_call(conn: FakeConnection, bad: str) -> None:
    result = runner.invoke(app, ["events", "server", "--", bad])
    assert result.exit_code == ERROR_EXIT, result.output
    assert result.exit_code != NOT_IMPLEMENTED_EXIT
    assert result.stdout == ""
    assert "invalid ID" in result.stderr
    assert conn.compute.calls == []


@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.HttpException("failed https://admin:FakeFixtureSecret9@keystone.example.com/v3"),
        ksa_exc.Unauthorized(
            "X-Auth-Token: gAAAAAFakeFixtureTokenValue0123456789abcdef password=FakeFixtureSecret9"
        ),
    ],
)
def test_api_error_short_and_redacted(conn: FakeConnection, error: Exception) -> None:
    conn.compute.error = error
    result = runner.invoke(app, ["events", "server", SHOW_ID])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureSecret9" not in result.output
    assert "FakeFixtureTokenValue" not in result.output
    assert len(result.stderr.splitlines()) == 1


def test_cloud_not_set(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    called: List[int] = []
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: called.append(1) or (lambda: None))
    result = runner.invoke(app, ["events", "server", SHOW_ID])
    assert result.exit_code == ERROR_EXIT
    assert "cloud is not set" in result.stderr
    assert called == []


def test_help_mentions_request_id() -> None:
    result = runner.invoke(app, ["events", "server", "--help"])
    assert result.exit_code == 0
    assert "request_id" in result.output
