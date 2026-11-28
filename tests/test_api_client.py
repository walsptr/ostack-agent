from typing import Any, List, Tuple

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc

from ostack_agent.api import client
from ostack_agent.api.client import (
    ApiError,
    CloudNotConfigured,
    NotFound,
    ReadOnlyCloud,
    ReadOnlyCompute,
    default_connection_factory,
    require_cloud,
    to_dict,
)
from ostack_agent.config import Config
from ostack_agent.readonly import ReadOnlyViolation
from tests.fake_cloud import FakeConnection

SHOW_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"

WRITE_METHODS = [
    "delete_server",
    "reboot_server",
    "create_server",
    "update_server",
    "stop_server",
    "live_migrate_server",
    "rebuild_server",
    "resize_server",
    "set_server_metadata",
    "create_server_interface",
    "get_server_console_output",
    "server_actions_delete",
    "get_server_action",
    "abort_server_live_migration",
    "session",
    "_proxy2",
]


def _cloud() -> Tuple[ReadOnlyCloud, FakeConnection]:
    conn = FakeConnection()
    return ReadOnlyCloud(lambda: conn), conn


@pytest.mark.parametrize("name", WRITE_METHODS)
def test_compute_write_methods_rejected(name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud.compute, name)
    assert conn.compute.write_calls == []


@pytest.mark.parametrize(
    "name", ["session", "put", "post", "delete", "patch", "network", "identity", "_factory2"]
)
def test_cloud_non_allowlisted_attributes_rejected(name: str) -> None:
    cloud, _ = _cloud()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud, name)


def test_violation_message_does_not_echo_name() -> None:
    cloud, _ = _cloud()
    with pytest.raises(ReadOnlyViolation) as info:
        cloud.compute.delete_server  # noqa: B018
    assert "delete_server" not in str(info.value)


def test_facades_are_immutable() -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        cloud.compute = conn.compute  # type: ignore[misc]
    with pytest.raises(ReadOnlyViolation):
        cloud.compute.delete_server = lambda: None  # type: ignore[attr-defined]


def test_dunder_lookup_is_attribute_error() -> None:
    cloud, _ = _cloud()
    assert not hasattr(cloud, "__wrapped__")


def test_no_generic_passthrough_public_surface() -> None:
    public = {n for n in dir(ReadOnlyCompute) if not n.startswith("_")}
    assert public == {"servers", "get_server", "find_server", "server_actions"}
    assert {n for n in dir(ReadOnlyCloud) if not n.startswith("_")} == {"compute"}


def test_connection_is_lazy() -> None:
    calls: List[int] = []

    def factory() -> Any:
        calls.append(1)
        return FakeConnection()

    cloud = ReadOnlyCloud(factory)
    assert calls == []
    cloud.compute.servers()
    cloud.compute.servers()
    assert calls == [1]


def test_servers_returns_dicts() -> None:
    cloud, conn = _cloud()
    rows = cloud.compute.servers()
    assert len(rows) == 4
    assert all(isinstance(r, dict) for r in rows)
    assert conn.compute.calls == ["servers"]


def test_get_server_and_not_found() -> None:
    cloud, _ = _cloud()
    assert cloud.compute.get_server(SHOW_ID)["name"] == "web-01"
    with pytest.raises(NotFound):
        cloud.compute.get_server("00000000-0000-0000-0000-00000000dead")


def test_find_server_by_name_and_missing() -> None:
    cloud, _ = _cloud()
    assert cloud.compute.find_server("web-01")["id"] == SHOW_ID
    assert cloud.compute.find_server("nope") is None


def test_sdk_errors_become_short_redacted_api_error() -> None:
    cloud, conn = _cloud()
    conn.compute.error = sdk_exc.HttpException(
        "boom via https://admin:FakeFixtureSecret9@keystone.example.com:5000/v3\n" + "x" * 500
    )
    with pytest.raises(ApiError) as info:
        cloud.compute.servers()
    text = str(info.value)
    assert "FakeFixtureSecret9" not in text
    assert "\n" not in text
    assert len(text) < 260


def test_keystoneauth_errors_wrapped() -> None:
    cloud, conn = _cloud()
    conn.compute.error = ksa_exc.ConnectFailure("unable to connect")
    with pytest.raises(ApiError):
        cloud.compute.get_server(SHOW_ID)


def test_factory_errors_wrapped() -> None:
    def factory() -> Any:
        raise sdk_exc.ConfigException("cloud not found in clouds.yaml")

    with pytest.raises(ApiError):
        ReadOnlyCloud(factory).compute  # noqa: B018


def test_to_dict_accepts_sdk_resource() -> None:
    from openstack.compute.v2.server import Server

    data = to_dict(Server(id=SHOW_ID, name="web-01"))
    assert data["id"] == SHOW_ID
    with pytest.raises(ApiError):
        to_dict(object())


def test_require_cloud() -> None:
    with pytest.raises(CloudNotConfigured):
        require_cloud(Config())
    assert require_cloud(Config(cloud="lab-reader")) == "lab-reader"


def test_default_factory_requires_cloud_and_is_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(CloudNotConfigured):
        default_connection_factory(Config())

    import openstack

    seen = {}

    def fake_connect(**kwargs: Any) -> str:
        seen.update(kwargs)
        return "conn"

    monkeypatch.setattr(openstack, "connect", fake_connect)
    factory = default_connection_factory(Config(cloud="lab-reader", region="regionOne"))
    assert seen == {}
    assert factory() == "conn"
    assert seen == {"cloud": "lab-reader", "region_name": "regionOne"}


def test_module_exports_violation_from_readonly() -> None:
    assert client.ReadOnlyViolation is ReadOnlyViolation


def test_server_actions_returns_dicts_and_passes_id() -> None:
    cloud, conn = _cloud()
    rows = cloud.compute.server_actions(SHOW_ID)
    assert len(rows) == 3 and all(isinstance(r, dict) for r in rows)
    assert conn.compute.action_server_ids == [SHOW_ID]
    assert conn.compute.write_calls == []


def test_server_actions_not_found() -> None:
    cloud, _ = _cloud()
    with pytest.raises(NotFound):
        cloud.compute.server_actions("00000000-0000-0000-0000-00000000dead")


def test_server_actions_errors_wrapped_and_redacted() -> None:
    cloud, conn = _cloud()
    conn.compute.error = ksa_exc.Unauthorized("password=FakeFixtureSecret9 rejected")
    with pytest.raises(ApiError) as info:
        cloud.compute.server_actions(SHOW_ID)
    assert "FakeFixtureSecret9" not in str(info.value)
