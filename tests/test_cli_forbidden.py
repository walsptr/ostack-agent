"""HTTP 403 from the OpenStack API: one fixed, clear line (R3-11)."""

import json
import os
import re
import warnings
from pathlib import Path
from typing import Any, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli, osc
from ostack_agent.api import quotas as qt
from ostack_agent.api.client import FORBIDDEN_MESSAGE, ApiError, Forbidden, NotFound, _api_error
from ostack_agent.cli import ERROR_EXIT, app
from tests.fake_cloud import FakeConnection

runner = CliRunner()

SERVER_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
HV_ID = "a3d9e7c2-6b4f-4e1a-9d8c-2b3a4c5d6e71"
AGENT_ID = "2a3b4c5d-6e7f-4a8b-9c0d-1e2f3a4b5c62"
LEAK_MARKER = "FakeFixtureTok403"
POLICY = "os_compute_api:os-hypervisors:list"
DENIED = f"Policy doesn't allow {POLICY} to be performed. token={LEAK_MARKER}"


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    return fake


# --- client mapping ---------------------------------------------------------


def _http(message: str, status: int) -> Exception:
    # ``http_status`` is deprecated in newer openstacksdk (it still sets
    # ``status_code``); keep the warning out of the test output.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return sdk_exc.HttpException(message, http_status=status)


@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException(DENIED),
        ksa_exc.Forbidden(DENIED),
        _http(DENIED, 403),
    ],
)
def test_403_maps_to_fixed_message(error: Exception) -> None:
    mapped = _api_error(error)
    assert isinstance(mapped, Forbidden)
    assert isinstance(mapped, ApiError)
    assert not isinstance(mapped, NotFound)
    assert str(mapped) == FORBIDDEN_MESSAGE
    assert LEAK_MARKER not in str(mapped)
    assert POLICY not in str(mapped)


@pytest.mark.parametrize(
    "error, prefix",
    [
        (_http(f"boom token={LEAK_MARKER}", 500), "HttpException: "),
        (ksa_exc.InternalServerError(f"boom token={LEAK_MARKER}"), "InternalServerError: "),
        (ksa_exc.ConnectFailure(f"unreachable password={LEAK_MARKER}"), "ConnectFailure: "),
        (_http("x" * 1000, 404), "HttpException: "),
    ],
)
def test_other_errors_keep_old_behaviour(error: Exception, prefix: str) -> None:
    mapped = _api_error(error)
    assert type(mapped) is ApiError
    assert str(mapped).startswith(prefix)
    assert LEAK_MARKER not in str(mapped)
    assert len(str(mapped)) <= len(prefix) + 200


@pytest.mark.parametrize(
    "banned",
    ["admin credential", "allowlist", "policy override", "/permissions", "sudo", "clouds.yaml"],
)
def test_message_never_suggests_widening_access(banned: str) -> None:
    assert banned not in FORBIDDEN_MESSAGE.lower()


def test_message_is_short_single_line() -> None:
    assert FORBIDDEN_MESSAGE.startswith("403: ")
    assert "\n" not in FORBIDDEN_MESSAGE
    assert len(FORBIDDEN_MESSAGE) <= qt.MAX_ERROR_LEN


# --- R4-e7a: role-neutral text ---------------------------------------------

BOTH_MESSAGES = [FORBIDDEN_MESSAGE, osc.FORBIDDEN_MESSAGE]
README = Path(__file__).resolve().parent.parent / "README.md"


@pytest.mark.parametrize("message", BOTH_MESSAGES, ids=["api", "osc"])
def test_message_names_no_role(message: str) -> None:
    # The credential may hold any role (reader, member or admin).
    assert not re.search(r"reader|admin", message, re.IGNORECASE)
    assert message.startswith("403: ")
    assert "\n" not in message
    assert len(message) <= qt.MAX_ERROR_LEN
    assert len(message) <= osc.MAX_ERROR_LEN


@pytest.mark.parametrize("message", BOTH_MESSAGES, ids=["api", "osc"])
def test_message_is_final_and_suggests_no_wider_access(message: str) -> None:
    lowered = message.lower()
    assert "final, not retried" in lowered
    assert "current credential" in lowered
    for banned in (
        "ask ",
        "operator",
        "grant",
        "widen",
        "permission",
        "role",
        "another credential",
        "other credential",
        "allowlist",
        "sudo",
    ):
        assert banned not in lowered, banned


def test_api_and_osc_messages_are_identical() -> None:
    assert FORBIDDEN_MESSAGE == osc.FORBIDDEN_MESSAGE
    assert FORBIDDEN_MESSAGE == (
        "403: policy denies this for the current credential (final, not retried)"
    )


def test_readme_403_examples_match_the_constant() -> None:
    text = README.read_text(encoding="utf-8")
    assert f"ostack: {FORBIDDEN_MESSAGE}\n" in text
    assert f"`{osc.FORBIDDEN_MESSAGE}`" in text
    for line in text.splitlines():
        for quoted in re.findall(r"403: (?:policy denies|not allowed by policy)[^`\n]*", line):
            assert quoted == FORBIDDEN_MESSAGE, quoted


# --- CLI --------------------------------------------------------------------


@pytest.mark.parametrize(
    "service, args",
    [
        ("compute", ["info", "hypervisor"]),
        ("compute", ["info", "hypervisor", HV_ID]),
        ("compute", ["info", "service"]),
        ("compute", ["info", "server", SERVER_ID]),
        ("compute", ["events", "server", SERVER_ID]),
        ("network", ["info", "agent", AGENT_ID]),
        ("network", ["info", "port"]),
        ("block_storage", ["info", "volume"]),
    ],
)
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_cli_prints_one_fixed_line(
    conn: FakeConnection, service: str, args: List[str], json_flag: List[str]
) -> None:
    getattr(conn, service).error = sdk_exc.ForbiddenException(DENIED)
    result = runner.invoke(app, args + json_flag)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {FORBIDDEN_MESSAGE}\n"
    assert LEAK_MARKER not in result.output
    assert POLICY not in result.output


def test_quota_one_service_forbidden(conn: FakeConnection) -> None:
    conn.network.error = ksa_exc.Forbidden(DENIED)
    result = runner.invoke(app, ["info", "quota"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split() for line in lines if qt.UNAVAILABLE in line] == [
        ["network", qt.UNAVAILABLE, "-", "-", "-"]
    ]
    assert lines[-1] == f"network: {FORBIDDEN_MESSAGE}"
    assert LEAK_MARKER not in result.output

    data = json.loads(runner.invoke(app, ["info", "quota", "--json"]).stdout)
    failed = [row for row in data if row["service"] == "network"]
    assert [row["error"] for row in failed] == [FORBIDDEN_MESSAGE]


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_quota_all_services_forbidden(conn: FakeConnection, json_flag: List[str]) -> None:
    for service in ("compute", "network", "block_storage"):
        getattr(conn, service).error = sdk_exc.ForbiddenException(DENIED)
    result = runner.invoke(app, ["info", "quota"] + json_flag)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr.startswith(f"ostack: quota unavailable; compute: {FORBIDDEN_MESSAGE}")
    assert len(result.stderr.splitlines()) == 1
    assert LEAK_MARKER not in result.output


def test_readme_shows_the_fixed_403_line() -> None:
    readme = os.path.join(os.path.dirname(os.path.dirname(__file__)), "README.md")
    with open(readme, encoding="utf-8") as handle:
        text = handle.read()
    assert f"ostack: {FORBIDDEN_MESSAGE}" in text
    assert "ostack: ForbiddenException" not in text
