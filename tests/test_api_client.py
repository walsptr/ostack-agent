from typing import Any, List, Tuple

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc

from ostack_agent.api import client
from ostack_agent.api.client import (
    FORBIDDEN_MESSAGE,
    ApiError,
    CloudNotConfigured,
    Forbidden,
    NotFound,
    ReadOnlyBlockStorage,
    ReadOnlyCloud,
    ReadOnlyCompute,
    ReadOnlyIdentity,
    ReadOnlyImage,
    ReadOnlyNetwork,
    default_connection_factory,
    require_cloud,
    to_dict,
)
from ostack_agent.config import Config
from ostack_agent.readonly import ReadOnlyViolation
from tests.fake_cloud import FakeConnection, expected_error_prefix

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
    "enable_service",
    "disable_service",
    "update_service_forced_down",
    "delete_service",
    "get_hypervisor_uptime",
    "find_service",
    "get_service",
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
    "name",
    ["session", "put", "post", "delete", "patch", "key_manager", "volume", "_factory2"],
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
    assert public == {
        "servers",
        "get_server",
        "find_server",
        "server_actions",
        "hypervisors",
        "get_hypervisor",
        "find_hypervisor",
        "services",
        "get_quota_set",
        "flavors",
        "get_flavor",
        "find_flavor",
        "get_flavor_extra_specs",
    }
    assert {n for n in dir(ReadOnlyCloud) if not n.startswith("_")} == {
        "compute",
        "network",
        "block_storage",
        "image",
        "identity",
        "current_project_id",
        "current_application_credential",
        "current_role_names",
        "close",
    }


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

    import openstack.config
    import openstack.connection

    from ostack_agent.api import client as client_module

    events: List[Any] = []

    class _Region:
        def __init__(self) -> None:
            self.session = object()

        def get_session(self) -> Any:
            return self.session

    region = _Region()

    def fake_region(**kwargs: Any) -> Any:
        events.append(("region", kwargs))
        return region

    class _Conn:
        def __init__(self, config: Any) -> None:
            events.append(("connection", config))
            self.session = config.get_session()

    monkeypatch.setattr(openstack.config, "get_cloud_region", fake_region)
    monkeypatch.setattr(openstack.connection, "Connection", _Conn)
    monkeypatch.setattr(
        client_module, "install_http_guard", lambda session: events.append(("guard", session))
    )
    factory = default_connection_factory(Config(cloud="lab-reader", region="regionOne"))
    assert events == []
    conn = factory()
    assert isinstance(conn, _Conn)
    assert events == [
        ("region", {"cloud": "lab-reader", "region_name": "regionOne"}),
        ("guard", region.session),
        ("connection", region),
    ]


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


HV_ID = "a3d9e7c2-6b4f-4e1a-9d8c-2b3a4c5d6e71"


def test_hypervisors_returns_dicts_with_details() -> None:
    cloud, conn = _cloud()
    rows = cloud.compute.hypervisors()
    assert len(rows) == 3 and all(isinstance(r, dict) for r in rows)
    assert conn.compute.calls == ["hypervisors"]


def test_get_and_find_hypervisor() -> None:
    cloud, _ = _cloud()
    assert cloud.compute.get_hypervisor(HV_ID)["hypervisor_hostname"] == "compute-0.example.com"
    assert cloud.compute.find_hypervisor("compute-0.example.com")["id"] == HV_ID
    assert cloud.compute.find_hypervisor("nope") is None
    with pytest.raises(NotFound) as info:
        cloud.compute.get_hypervisor("00000000-0000-0000-0000-00000000dead")
    assert str(info.value) == "hypervisor not found"


def test_services_returns_dicts() -> None:
    cloud, conn = _cloud()
    rows = cloud.compute.services()
    assert len(rows) == 5 and all(isinstance(r, dict) for r in rows)
    assert conn.compute.calls == ["services"]
    assert conn.compute.write_calls == []


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.hypervisors(),
        lambda c: c.get_hypervisor(HV_ID),
        lambda c: c.find_hypervisor(HV_ID),
        lambda c: c.services(),
    ],
)
def test_compute_read_errors_wrapped_and_redacted(call: Any) -> None:
    cloud, conn = _cloud()
    conn.compute.error = sdk_exc.ForbiddenException("policy denied token=FakeFixtureSecret9")
    with pytest.raises(ApiError) as info:
        call(cloud.compute)
    assert not isinstance(info.value, NotFound)
    assert "FakeFixtureSecret9" not in str(info.value)
    assert isinstance(info.value, Forbidden)
    assert str(info.value) == FORBIDDEN_MESSAGE


def test_to_dict_silences_sdk_deprecated_field_warnings() -> None:
    import warnings

    from openstack.compute.v2.hypervisor import Hypervisor

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        resource = Hypervisor(id=HV_ID, vcpus=4, memory_mb=1024)
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        data = to_dict(resource)
    assert data["vcpus"] == 4 and data["memory_size"] == 1024


def test_hypervisor_proxy_calls_silence_sdk_deprecation_warnings() -> None:
    import warnings

    cloud, conn = _cloud()
    original = conn.compute.hypervisors

    def noisy(details: bool = False) -> Any:
        warnings.warn("field deprecated", DeprecationWarning, stacklevel=1)
        return original(details=details)

    conn.compute.hypervisors = noisy  # type: ignore[method-assign]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert len(cloud.compute.hypervisors()) == 3


# --- network ----------------------------------------------------------------

AGENT_ID = "1f2e3d4c-5b6a-4978-8a9b-0c1d2e3f4a51"
PORT_ID = "6e7f8a9b-0c1d-4e2f-9a3b-5c6d7e8f9a01"

NETWORK_WRITE_METHODS = [
    "delete_agent",
    "update_agent",
    "add_router_to_agent",
    "remove_router_from_agent",
    "add_dhcp_agent_to_network",
    "remove_dhcp_agent_from_network",
    "create_port",
    "update_port",
    "delete_port",
    "find_agent",
    "networks",
    "session",
    "_proxy2",
]


@pytest.mark.parametrize("name", NETWORK_WRITE_METHODS)
def test_network_write_methods_rejected(name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud.network, name)
    assert conn.network.write_calls == []


def test_network_public_surface() -> None:
    public = {n for n in dir(ReadOnlyNetwork) if not n.startswith("_")}
    assert public == {"agents", "get_agent", "ports", "get_port", "find_port", "get_quota"}


def test_network_facade_is_immutable() -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        cloud.network = conn.network  # type: ignore[misc]
    with pytest.raises(ReadOnlyViolation):
        cloud.network.delete_port = lambda: None  # type: ignore[attr-defined]


def test_connection_shared_between_compute_and_network() -> None:
    calls: List[int] = []

    def factory() -> Any:
        calls.append(1)
        return FakeConnection()

    cloud = ReadOnlyCloud(factory)
    assert calls == []
    cloud.network.agents()
    cloud.compute.services()
    cloud.network.ports()
    assert calls == [1]


def test_network_reads_return_dicts() -> None:
    cloud, conn = _cloud()
    agents = cloud.network.agents()
    ports = cloud.network.ports()
    assert len(agents) == 5 and all(isinstance(r, dict) for r in agents)
    assert len(ports) == 3 and all(isinstance(r, dict) for r in ports)
    assert cloud.network.get_agent(AGENT_ID)["host"] == "compute-1.example.com"
    assert cloud.network.get_port(PORT_ID)["name"] == "web-01-port"
    assert cloud.network.find_port("web-01-port")["id"] == PORT_ID
    assert cloud.network.find_port("nope") is None
    assert conn.network.write_calls == []
    assert conn.compute.calls == []


def test_network_not_found_messages() -> None:
    cloud, _ = _cloud()
    with pytest.raises(NotFound) as info:
        cloud.network.get_agent("00000000-0000-0000-0000-00000000dead")
    assert str(info.value) == "agent not found"
    with pytest.raises(NotFound) as info:
        cloud.network.get_port("00000000-0000-0000-0000-00000000dead")
    assert str(info.value) == "port not found"


@pytest.mark.parametrize(
    "call",
    [
        lambda n: n.agents(),
        lambda n: n.get_agent(AGENT_ID),
        lambda n: n.ports(),
        lambda n: n.get_port(PORT_ID),
        lambda n: n.find_port(PORT_ID),
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("policy denied token=FakeFixtureSecret9"),
        ksa_exc.Unauthorized("password=FakeFixtureSecret9 rejected"),
    ],
)
def test_network_read_errors_wrapped_and_redacted(call: Any, error: Exception) -> None:
    cloud, conn = _cloud()
    conn.network.error = error
    with pytest.raises(ApiError) as info:
        call(cloud.network)
    assert not isinstance(info.value, NotFound)
    assert "FakeFixtureSecret9" not in str(info.value)
    assert str(info.value).startswith(expected_error_prefix(error))


def test_network_factory_errors_wrapped() -> None:
    def factory() -> Any:
        raise sdk_exc.ConfigException("cloud not found in clouds.yaml")

    with pytest.raises(ApiError):
        ReadOnlyCloud(factory).network  # noqa: B018


# --- block storage ----------------------------------------------------------

VOLUME_ID = "5c6d7e8f-9a0b-4c1d-8e2f-3a4b5c6d7e02"

BLOCK_STORAGE_WRITE_METHODS = [
    "delete_volume",
    "create_volume",
    "extend_volume",
    "set_volume_status",
    "reset_volume_status",
    "retype_volume",
    "attach_volume",
    "detach_volume",
    "unmanage_volume",
    "migrate_volume",
    "create_snapshot",
    "create_backup",
    "snapshots",
    "backups",
    "get_pools",
    "session",
    "_proxy2",
]


@pytest.mark.parametrize("name", BLOCK_STORAGE_WRITE_METHODS)
def test_block_storage_write_methods_rejected(name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud.block_storage, name)
    assert conn.block_storage.write_calls == []


def test_block_storage_public_surface() -> None:
    public = {n for n in dir(ReadOnlyBlockStorage) if not n.startswith("_")}
    assert public == {"volumes", "get_volume", "find_volume", "get_quota_set"}


def test_block_storage_facade_is_immutable() -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        cloud.block_storage = conn.block_storage  # type: ignore[misc]
    with pytest.raises(ReadOnlyViolation):
        cloud.block_storage.delete_volume = lambda: None  # type: ignore[attr-defined]
    with pytest.raises(ReadOnlyViolation):
        cloud.block_storage._proxy = conn.block_storage  # type: ignore[misc]


def test_connection_shared_between_compute_network_and_block_storage() -> None:
    calls: List[int] = []

    def factory() -> Any:
        calls.append(1)
        return FakeConnection()

    cloud = ReadOnlyCloud(factory)
    assert calls == []
    cloud.block_storage.volumes()
    cloud.compute.services()
    cloud.network.ports()
    cloud.block_storage.find_volume("data-01")
    assert calls == [1]


def test_block_storage_reads_return_dicts() -> None:
    cloud, conn = _cloud()
    volumes = cloud.block_storage.volumes()
    assert len(volumes) == 3 and all(isinstance(r, dict) for r in volumes)
    assert cloud.block_storage.get_volume(VOLUME_ID)["name"] == "web-01-root"
    assert cloud.block_storage.find_volume("web-01-root")["id"] == VOLUME_ID
    assert cloud.block_storage.find_volume("nope") is None
    assert conn.block_storage.calls == [
        "volumes",
        "get_volume",
        "find_volume",
        "find_volume",
    ]
    assert conn.block_storage.write_calls == []
    assert conn.compute.calls == [] and conn.network.calls == []


def test_block_storage_not_found_message() -> None:
    cloud, _ = _cloud()
    with pytest.raises(NotFound) as info:
        cloud.block_storage.get_volume("00000000-0000-0000-0000-00000000dead")
    assert str(info.value) == "volume not found"


def test_find_volume_not_found_exception_is_none() -> None:
    cloud, conn = _cloud()
    conn.block_storage.error = sdk_exc.NotFoundException("missing")
    assert cloud.block_storage.find_volume("x") is None


@pytest.mark.parametrize(
    "call",
    [
        lambda b: b.volumes(),
        lambda b: b.get_volume(VOLUME_ID),
        lambda b: b.find_volume(VOLUME_ID),
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("policy denied token=FakeFixtureSecret9"),
        ksa_exc.Unauthorized("password=FakeFixtureSecret9 rejected"),
    ],
)
def test_block_storage_read_errors_wrapped_and_redacted(call: Any, error: Exception) -> None:
    cloud, conn = _cloud()
    conn.block_storage.error = error
    with pytest.raises(ApiError) as info:
        call(cloud.block_storage)
    assert not isinstance(info.value, NotFound)
    assert "FakeFixtureSecret9" not in str(info.value)
    assert str(info.value).startswith(expected_error_prefix(error))


def test_block_storage_factory_errors_wrapped() -> None:
    def factory() -> Any:
        raise sdk_exc.ConfigException("cloud not found in clouds.yaml")

    with pytest.raises(ApiError):
        ReadOnlyCloud(factory).block_storage  # noqa: B018


# --- quotas -----------------------------------------------------------------

PROJECT_ID = "0123456789abcdef0123456789abcdef"

QUOTA_WRITE_METHODS = [
    ("compute", "update_quota_set"),
    ("compute", "revert_quota_set"),
    ("compute", "set_quota_set"),
    ("compute", "set_quotas"),
    ("compute", "get_quota_set_defaults"),
    ("network", "update_quota"),
    ("network", "delete_quota"),
    ("network", "set_quota"),
    ("network", "quotas"),
    ("network", "get_quota_default"),
    ("block_storage", "update_quota_set"),
    ("block_storage", "revert_quota_set"),
    ("block_storage", "delete_quota_set"),
    ("block_storage", "set_quota_set"),
    ("block_storage", "get_quota_set_defaults"),
]


@pytest.mark.parametrize("facade,name", QUOTA_WRITE_METHODS)
def test_quota_write_methods_rejected(facade: str, name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        getattr(getattr(cloud, facade), name)
    assert conn.compute.write_calls == []
    assert conn.network.write_calls == []
    assert conn.block_storage.write_calls == []


@pytest.mark.parametrize(
    "name", ["connection", "_conn", "_connection", "_factory", "conn", "project_id"]
)
def test_cloud_connection_not_exposed(name: str) -> None:
    # The mangled slot `_ReadOnlyCloud__conn` stays reachable by design:
    # Python has no true privacy; this guards against accidental access only.
    cloud, _ = _cloud()
    cloud.current_project_id()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud, name)


def test_quota_reads_return_dicts_and_pass_project() -> None:
    cloud, conn = _cloud()
    compute = cloud.compute.get_quota_set(PROJECT_ID)
    network = cloud.network.get_quota(PROJECT_ID)
    volume = cloud.block_storage.get_quota_set(PROJECT_ID)
    assert compute["cores"]["limit"] == 20
    assert network["port"]["used"] == 37
    assert volume["gigabytes"]["in_use"] == 35
    assert conn.compute.quota_project_ids == [PROJECT_ID]
    assert conn.network.quota_project_ids == [PROJECT_ID]
    assert conn.block_storage.quota_project_ids == [PROJECT_ID]
    assert conn.compute.write_calls == []
    assert conn.network.write_calls == []
    assert conn.block_storage.write_calls == []


@pytest.mark.parametrize(
    "facade,call,message",
    [
        ("compute", lambda f: f.get_quota_set(PROJECT_ID), "compute quota not found"),
        ("network", lambda f: f.get_quota(PROJECT_ID), "network quota not found"),
        ("block_storage", lambda f: f.get_quota_set(PROJECT_ID), "volume quota not found"),
    ],
)
def test_quota_not_found(facade: str, call: Any, message: str) -> None:
    cloud, conn = _cloud()
    getattr(conn, facade).error = sdk_exc.NotFoundException("token=FakeFixtureSecret8")
    with pytest.raises(NotFound) as info:
        call(getattr(cloud, facade))
    assert str(info.value) == message


@pytest.mark.parametrize(
    "facade,call",
    [
        ("compute", lambda f: f.get_quota_set(PROJECT_ID)),
        ("network", lambda f: f.get_quota(PROJECT_ID)),
        ("block_storage", lambda f: f.get_quota_set(PROJECT_ID)),
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("policy denied token=FakeFixtureSecret8"),
        ksa_exc.EndpointNotFound("no endpoint password=FakeFixtureSecret8"),
    ],
)
def test_quota_errors_wrapped_and_redacted(facade: str, call: Any, error: Exception) -> None:
    cloud, conn = _cloud()
    getattr(conn, facade).error = error
    with pytest.raises(ApiError) as info:
        call(getattr(cloud, facade))
    assert not isinstance(info.value, NotFound)
    assert "FakeFixtureSecret8" not in str(info.value)
    assert str(info.value).startswith(expected_error_prefix(error))


@pytest.mark.parametrize(
    "value,expected",
    [
        (PROJECT_ID, PROJECT_ID),
        (" " + PROJECT_ID + " ", PROJECT_ID),
        (None, None),
        ("", None),
        ("  ", None),
    ],
)
def test_current_project_id(value: Any, expected: Any) -> None:
    cloud, conn = _cloud()
    conn.current_project_id = value
    assert cloud.current_project_id() == expected


def test_current_project_id_errors_wrapped_and_redacted() -> None:
    class FailingConnection(FakeConnection):
        @property  # type: ignore[override]
        def current_project_id(self) -> Any:
            raise ksa_exc.Unauthorized("password=FakeFixtureSecret8 rejected")

        @current_project_id.setter
        def current_project_id(self, value: Any) -> None:
            pass

    conn = FailingConnection()
    cloud = ReadOnlyCloud(lambda: conn)
    with pytest.raises(ApiError) as info:
        cloud.current_project_id()
    assert "FakeFixtureSecret8" not in str(info.value)


FLAVOR_DENIED_METHODS = [
    "create_flavor",
    "delete_flavor",
    "update_flavor",
    "create_flavor_extra_specs",
    "create_flavor_extra_specs_property",
    "update_flavor_extra_specs_property",
    "delete_flavor_extra_specs_property",
    "get_flavor_extra_specs_property",
    "flavor_add_tenant_access",
    "flavor_remove_tenant_access",
    "get_flavor_access",
    "fetch_flavor_extra_specs",
]
SMALL_ID = "1a2b3c4d-0000-4000-8000-000000000001"
GPU_ID = "1a2b3c4d-0000-4000-8000-000000000002"


@pytest.mark.parametrize("name", FLAVOR_DENIED_METHODS)
def test_flavor_write_and_non_allowlisted_methods_rejected(name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud.compute, name)
    assert conn.compute.write_calls == []
    assert conn.compute.calls == []


def test_flavor_reads_return_dicts() -> None:
    cloud, conn = _cloud()
    rows = cloud.compute.flavors()
    assert len(rows) == 3 and all(isinstance(r, dict) for r in rows)
    assert cloud.compute.get_flavor(GPU_ID)["name"] == "gpu.large"
    assert cloud.compute.find_flavor("m1.small") == {"id": SMALL_ID, "name": "m1.small"}
    assert cloud.compute.find_flavor("nope") is None
    assert cloud.compute.get_flavor_extra_specs(SMALL_ID) == {
        "hw:mem_page_size": "large",
        "quota:cpu_shares": "1024",
    }
    assert conn.compute.calls == [
        "flavors",
        "get_flavor",
        "find_flavor",
        "find_flavor",
        "fetch_flavor_extra_specs",
    ]
    assert conn.compute.write_calls == []


def test_flavor_extra_specs_from_sdk_resource() -> None:
    from openstack.compute.v2.flavor import Flavor

    cloud, conn = _cloud()
    conn.compute.fetch_flavor_extra_specs = lambda _id: Flavor(  # type: ignore[method-assign]
        id=SMALL_ID, extra_specs={"hw:cpu_policy": "dedicated"}
    )
    assert cloud.compute.get_flavor_extra_specs(SMALL_ID) == {"hw:cpu_policy": "dedicated"}


def test_flavor_extra_specs_non_dict_is_empty() -> None:
    cloud, conn = _cloud()
    conn.compute.fetch_flavor_extra_specs = lambda _id: {  # type: ignore[method-assign]
        "id": SMALL_ID,
        "extra_specs": None,
    }
    assert cloud.compute.get_flavor_extra_specs(SMALL_ID) == {}


def test_flavor_not_found_messages() -> None:
    cloud, _ = _cloud()
    missing = "00000000-0000-0000-0000-00000000dead"
    with pytest.raises(NotFound) as info:
        cloud.compute.get_flavor(missing)
    assert str(info.value) == "flavor not found"
    with pytest.raises(NotFound) as info:
        cloud.compute.get_flavor_extra_specs(missing)
    assert str(info.value) == "flavor not found"


def test_find_flavor_not_found_exception_is_none() -> None:
    cloud, conn = _cloud()
    conn.compute.error = sdk_exc.NotFoundException("gone")
    assert cloud.compute.find_flavor("m1.small") is None


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.flavors(),
        lambda c: c.get_flavor(SMALL_ID),
        lambda c: c.find_flavor("m1.small"),
        lambda c: c.get_flavor_extra_specs(SMALL_ID),
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("policy denied token=FakeFixtureSecret9"),
        ksa_exc.ConnectFailure("unable to connect password=FakeFixtureSecret9"),
    ],
)
def test_flavor_read_errors_wrapped_and_redacted(call: Any, error: Exception) -> None:
    cloud, conn = _cloud()
    conn.compute.error = error
    with pytest.raises(ApiError) as info:
        call(cloud.compute)
    assert not isinstance(info.value, NotFound)
    assert "FakeFixtureSecret9" not in str(info.value)
    assert str(info.value).startswith(expected_error_prefix(error))


# --- image and identity -----------------------------------------------------

IMAGE_ID = "ef2ce75d-5018-4cb6-8239-a6acf1a8eed2"
OWNER_PROJECT_ID = "3f1c9a7e5b2d4c6f8a0e1b3d5f7a9c2e"

IMAGE_DENIED = [
    "delete_image",
    "upload_image",
    "create_image",
    "update_image",
    "download_image",
    "deactivate_image",
    "add_tag",
    "images",
    "find_image",
    "session",
    "_proxy2",
]

IDENTITY_DENIED = [
    "update_project",
    "delete_project",
    "create_project",
    "users",
    "get_user",
    "credentials",
    "application_credentials",
    "create_application_credential",
    "delete_application_credential",
    "find_application_credential",
    "projects",
    "find_project",
    "session",
    "_proxy2",
]


@pytest.mark.parametrize("name", IMAGE_DENIED)
def test_image_non_allowlisted_attributes_rejected(name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation) as info:
        getattr(cloud.image, name)
    assert name not in str(info.value)
    assert conn.image.write_calls == [] and conn.image.calls == []


@pytest.mark.parametrize("name", IDENTITY_DENIED)
def test_identity_non_allowlisted_attributes_rejected(name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation) as info:
        getattr(cloud.identity, name)
    assert name not in str(info.value)
    assert conn.identity.write_calls == [] and conn.identity.calls == []


def test_image_and_identity_public_surface() -> None:
    assert {n for n in dir(ReadOnlyImage) if not n.startswith("_")} == {"get_image"}
    assert {n for n in dir(ReadOnlyIdentity) if not n.startswith("_")} == {
        "get_project",
        "get_application_credential",
    }
    assert ReadOnlyImage.__slots__ == ("_proxy",)
    assert ReadOnlyIdentity.__slots__ == ("_proxy",)


def test_image_and_identity_facades_are_immutable() -> None:
    cloud, conn = _cloud()
    for facade, proxy in (("image", conn.image), ("identity", conn.identity)):
        with pytest.raises(ReadOnlyViolation):
            setattr(cloud, facade, proxy)
        with pytest.raises(ReadOnlyViolation):
            getattr(cloud, facade)._proxy = proxy
        with pytest.raises(ReadOnlyViolation):
            getattr(cloud, facade).get_name = lambda: None


def test_image_and_identity_share_the_lazy_connection() -> None:
    calls: List[int] = []

    def factory() -> Any:
        calls.append(1)
        return FakeConnection()

    cloud = ReadOnlyCloud(factory)
    assert calls == []
    cloud.image.get_image(IMAGE_ID)
    cloud.identity.get_project(OWNER_PROJECT_ID)
    cloud.compute.servers()
    assert calls == [1]
    assert cloud.image is cloud.image and cloud.identity is cloud.identity


def test_image_and_identity_reads_return_dicts() -> None:
    cloud, conn = _cloud()
    assert cloud.image.get_image(IMAGE_ID)["name"] == "rhel-9.4-guest"
    assert cloud.identity.get_project(OWNER_PROJECT_ID)["name"] == "web-team"
    assert conn.image.calls == ["get_image"] and conn.image.requested_ids == [IMAGE_ID]
    assert conn.identity.calls == ["get_project"]
    assert conn.identity.requested_ids == [OWNER_PROJECT_ID]
    assert conn.image.write_calls == [] and conn.identity.write_calls == []
    assert conn.compute.calls == [] and conn.block_storage.calls == []


def test_image_and_identity_not_found_messages() -> None:
    cloud, _ = _cloud()
    with pytest.raises(NotFound) as info:
        cloud.image.get_image("00000000-0000-0000-0000-00000000dead")
    assert str(info.value) == "image not found"
    with pytest.raises(NotFound) as info:
        cloud.identity.get_project("00000000000000000000000000000dead")
    assert str(info.value) == "project not found"


@pytest.mark.parametrize(
    "facade,call",
    [
        ("image", lambda c: c.image.get_image(IMAGE_ID)),
        ("identity", lambda c: c.identity.get_project(OWNER_PROJECT_ID)),
    ],
)
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("policy denied token=FakeFixtureSecret9"),
        sdk_exc.HttpException("failed https://admin:FakeFixtureSecret9@keystone.example.com/v3"),
        ksa_exc.Unauthorized("password=FakeFixtureSecret9 rejected"),
    ],
)
def test_image_and_identity_errors_wrapped_and_redacted(
    facade: str, call: Any, error: Exception
) -> None:
    cloud, conn = _cloud()
    getattr(conn, facade).get_error = error
    with pytest.raises(ApiError) as info:
        call(cloud)
    assert not isinstance(info.value, NotFound)
    assert "FakeFixtureSecret9" not in str(info.value)
    assert str(info.value).startswith(expected_error_prefix(error))


@pytest.mark.parametrize("facade", ["image", "identity"])
def test_image_and_identity_factory_errors_wrapped(facade: str) -> None:
    def factory() -> Any:
        raise sdk_exc.ConfigException("cloud not found in clouds.yaml")

    with pytest.raises(ApiError):
        getattr(ReadOnlyCloud(factory), facade)
