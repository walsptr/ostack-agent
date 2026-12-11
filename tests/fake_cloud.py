"""Fixture-backed fake openstacksdk connection (no network, no clouds.yaml)."""

import copy
import json
import os
from typing import Any, Dict, List, Optional

from openstack import exceptions as sdk_exc

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "api")


def expected_error_prefix(error: Exception) -> str:
    """What an :class:`ApiError` built from ``error`` starts with: the fixed
    403 message for forbidden errors, else the exception type name."""
    from ostack_agent.api.client import FORBIDDEN_MESSAGE

    if isinstance(error, sdk_exc.ForbiddenException):
        return FORBIDDEN_MESSAGE
    return type(error).__name__


def load_fixture(name: str, directory: str = FIXTURES) -> Any:
    """Load a JSON fixture from ``directory`` (default: tests/fixtures/api)."""
    with open(os.path.join(directory, name), encoding="utf-8") as handle:
        return json.load(handle)


class FakeCompute:
    """Mimics the compute proxy; write methods only record that they were hit."""

    def __init__(
        self,
        servers: List[Dict[str, Any]],
        detail: Dict[str, Any],
        actions: Optional[List[Dict[str, Any]]] = None,
        hypervisors: Optional[List[Dict[str, Any]]] = None,
        services: Optional[List[Dict[str, Any]]] = None,
        flavors: Optional[List[Dict[str, Any]]] = None,
        extra_specs: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self._servers = servers
        self._flavors = flavors or []
        # Extra specs per flavor ID as returned by GET /flavors/{id}/os-extra_specs
        # (flavors with inline extra_specs return those).
        self._extra_specs = extra_specs or {}
        # Optional error raised by fetch_flavor_extra_specs only.
        self.extra_specs_error: Optional[Exception] = None
        self._hypervisors = hypervisors or []
        self._services = services or []
        # Optional override for find_* results (e.g. a record without an ID).
        self.find_result: Optional[Dict[str, Any]] = None
        self._detail = detail
        # Instance actions per server ID (only the detail server has some).
        self._actions: Dict[str, List[Dict[str, Any]]] = {detail["id"]: actions or []}
        self.action_server_ids: List[str] = []
        self.quota: Dict[str, Any] = load_fixture("compute_quota.json")
        self.quota_project_ids: List[str] = []
        self.calls: List[str] = []
        # Keyword arguments of every servers() call.
        self.list_kwargs: List[Dict[str, Any]] = []
        self.write_calls: List[str] = []
        self.error: Optional[Exception] = None

    def _maybe_fail(self) -> None:
        if self.error is not None:
            raise self.error

    def servers(self, details: bool = True, **kwargs: Any) -> Any:
        self.calls.append("servers")
        self.list_kwargs.append(dict(kwargs, details=details))
        self._maybe_fail()
        return iter(copy.deepcopy(self._servers))

    def get_server(self, server_id: str) -> Dict[str, Any]:
        self.calls.append("get_server")
        self._maybe_fail()
        if server_id == self._detail["id"]:
            return copy.deepcopy(self._detail)
        for server in self._servers:
            if server["id"] == server_id:
                return copy.deepcopy(server)
        raise sdk_exc.NotFoundException("No Server found for " + server_id)

    def find_server(self, name_or_id: str, ignore_missing: bool = True) -> Any:
        self.calls.append("find_server")
        self._maybe_fail()
        if self.find_result is not None:
            return copy.deepcopy(self.find_result)
        for server in [self._detail] + self._servers:
            if name_or_id in (server["id"], server["name"]):
                return {"id": server["id"], "name": server["name"]}
        if ignore_missing:
            return None
        raise sdk_exc.NotFoundException("No Server found for " + name_or_id)

    def server_actions(self, server: str, **_: Any) -> Any:
        self.calls.append("server_actions")
        self.action_server_ids.append(server)
        self._maybe_fail()
        known = {self._detail["id"]} | {s["id"] for s in self._servers}
        if server not in known:
            raise sdk_exc.NotFoundException("No Server found for " + server)
        return iter(copy.deepcopy(self._actions.get(server, [])))

    def hypervisors(self, details: bool = False, **_: Any) -> Any:
        self.calls.append("hypervisors")
        self._maybe_fail()
        assert details is True
        return iter(copy.deepcopy(self._hypervisors))

    def get_hypervisor(self, hypervisor: str) -> Dict[str, Any]:
        self.calls.append("get_hypervisor")
        self._maybe_fail()
        for item in self._hypervisors:
            if item["id"] == hypervisor:
                return copy.deepcopy(item)
        raise sdk_exc.NotFoundException("No Hypervisor found for " + hypervisor)

    def find_hypervisor(self, name_or_id: str, ignore_missing: bool = True, **_: Any) -> Any:
        self.calls.append("find_hypervisor")
        self._maybe_fail()
        if self.find_result is not None:
            return copy.deepcopy(self.find_result)
        for item in self._hypervisors:
            if name_or_id in (item["id"], item["hypervisor_hostname"]):
                return {"id": item["id"], "name": item["hypervisor_hostname"]}
        if ignore_missing:
            return None
        raise sdk_exc.NotFoundException("No Hypervisor found for " + name_or_id)

    def flavors(self, details: bool = True, get_extra_specs: bool = False, **_: Any) -> Any:
        self.calls.append("flavors")
        self._maybe_fail()
        assert details is True and get_extra_specs is False
        return iter(copy.deepcopy(self._flavors))

    def get_flavor(self, flavor: str, get_extra_specs: bool = False) -> Dict[str, Any]:
        self.calls.append("get_flavor")
        self._maybe_fail()
        assert get_extra_specs is False
        for item in self._flavors:
            if item["id"] == flavor:
                return copy.deepcopy(item)
        raise sdk_exc.NotFoundException("No Flavor found for " + flavor)

    def find_flavor(
        self, name_or_id: str, ignore_missing: bool = True, get_extra_specs: bool = False, **_: Any
    ) -> Any:
        self.calls.append("find_flavor")
        self._maybe_fail()
        assert ignore_missing is True and get_extra_specs is False
        if self.find_result is not None:
            return copy.deepcopy(self.find_result)
        for item in self._flavors:
            if name_or_id in (item["id"], item["name"]):
                return {"id": item["id"], "name": item["name"]}
        return None

    def fetch_flavor_extra_specs(self, flavor: str) -> Dict[str, Any]:
        self.calls.append("fetch_flavor_extra_specs")
        self._maybe_fail()
        if self.extra_specs_error is not None:
            raise self.extra_specs_error
        for item in self._flavors:
            if item["id"] == flavor:
                specs = self._extra_specs.get(flavor, item.get("extra_specs") or {})
                return {"id": flavor, "extra_specs": copy.deepcopy(specs)}
        raise sdk_exc.NotFoundException("No Flavor found for " + flavor)

    def services(self, **_: Any) -> Any:
        self.calls.append("services")
        self._maybe_fail()
        return iter(copy.deepcopy(self._services))

    def get_quota_set(self, project: str, usage: bool = False, **_: Any) -> Dict[str, Any]:
        self.calls.append("get_quota_set")
        self.quota_project_ids.append(project)
        self._maybe_fail()
        assert usage is True
        return copy.deepcopy(self.quota)

    def _write(self, name: str) -> Any:
        self.write_calls.append(name)
        return None

    def delete_server(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_server")

    def reboot_server(self, *a: Any, **k: Any) -> Any:
        return self._write("reboot_server")

    def create_server(self, *a: Any, **k: Any) -> Any:
        return self._write("create_server")

    def update_server(self, *a: Any, **k: Any) -> Any:
        return self._write("update_server")

    def stop_server(self, *a: Any, **k: Any) -> Any:
        return self._write("stop_server")

    def live_migrate_server(self, *a: Any, **k: Any) -> Any:
        return self._write("live_migrate_server")

    def server_actions_delete(self, *a: Any, **k: Any) -> Any:
        return self._write("server_actions_delete")

    def enable_service(self, *a: Any, **k: Any) -> Any:
        return self._write("enable_service")

    def disable_service(self, *a: Any, **k: Any) -> Any:
        return self._write("disable_service")

    def update_service_forced_down(self, *a: Any, **k: Any) -> Any:
        return self._write("update_service_forced_down")

    def delete_service(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_service")

    def update_quota_set(self, *a: Any, **k: Any) -> Any:
        return self._write("update_quota_set")

    def revert_quota_set(self, *a: Any, **k: Any) -> Any:
        return self._write("revert_quota_set")

    def create_flavor(self, *a: Any, **k: Any) -> Any:
        return self._write("create_flavor")

    def delete_flavor(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_flavor")

    def update_flavor(self, *a: Any, **k: Any) -> Any:
        return self._write("update_flavor")

    def create_flavor_extra_specs(self, *a: Any, **k: Any) -> Any:
        return self._write("create_flavor_extra_specs")

    def create_flavor_extra_specs_property(self, *a: Any, **k: Any) -> Any:
        return self._write("create_flavor_extra_specs_property")

    def update_flavor_extra_specs_property(self, *a: Any, **k: Any) -> Any:
        return self._write("update_flavor_extra_specs_property")

    def delete_flavor_extra_specs_property(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_flavor_extra_specs_property")

    def flavor_add_tenant_access(self, *a: Any, **k: Any) -> Any:
        return self._write("flavor_add_tenant_access")

    def flavor_remove_tenant_access(self, *a: Any, **k: Any) -> Any:
        return self._write("flavor_remove_tenant_access")


class FakeNetwork:
    """Mimics the network proxy; write methods only record that they were hit."""

    def __init__(self, agents: List[Dict[str, Any]], ports: List[Dict[str, Any]]) -> None:
        self._agents = agents
        self._ports = ports
        # Optional override for find_port results (e.g. a record without an ID).
        self.find_result: Optional[Dict[str, Any]] = None
        self.quota: Dict[str, Any] = load_fixture("network_quota.json")
        self.quota_project_ids: List[str] = []
        self.calls: List[str] = []
        # Keyword arguments of every ports() call.
        self.list_kwargs: List[Dict[str, Any]] = []
        self.write_calls: List[str] = []
        self.error: Optional[Exception] = None

    def _maybe_fail(self) -> None:
        if self.error is not None:
            raise self.error

    def agents(self, **_: Any) -> Any:
        self.calls.append("agents")
        self._maybe_fail()
        return iter(copy.deepcopy(self._agents))

    def get_agent(self, agent: str) -> Dict[str, Any]:
        self.calls.append("get_agent")
        self._maybe_fail()
        for item in self._agents:
            if item["id"] == agent:
                return copy.deepcopy(item)
        raise sdk_exc.NotFoundException("No Agent found for " + agent)

    def ports(self, **kwargs: Any) -> Any:
        self.calls.append("ports")
        self.list_kwargs.append(dict(kwargs))
        self._maybe_fail()
        return iter(copy.deepcopy(self._ports))

    def get_port(self, port: str) -> Dict[str, Any]:
        self.calls.append("get_port")
        self._maybe_fail()
        for item in self._ports:
            if item["id"] == port:
                return copy.deepcopy(item)
        raise sdk_exc.NotFoundException("No Port found for " + port)

    def find_port(self, name_or_id: str, ignore_missing: bool = True, **_: Any) -> Any:
        self.calls.append("find_port")
        self._maybe_fail()
        if self.find_result is not None:
            return copy.deepcopy(self.find_result)
        for item in self._ports:
            if name_or_id in (item["id"], item["name"]):
                return {"id": item["id"], "name": item["name"]}
        if ignore_missing:
            return None
        raise sdk_exc.NotFoundException("No Port found for " + name_or_id)

    def get_quota(self, quota: str, details: bool = False) -> Dict[str, Any]:
        self.calls.append("get_quota")
        self.quota_project_ids.append(quota)
        self._maybe_fail()
        assert details is True
        return copy.deepcopy(self.quota)

    def _write(self, name: str) -> Any:
        self.write_calls.append(name)
        return None

    def delete_agent(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_agent")

    def update_agent(self, *a: Any, **k: Any) -> Any:
        return self._write("update_agent")

    def add_router_to_agent(self, *a: Any, **k: Any) -> Any:
        return self._write("add_router_to_agent")

    def remove_router_from_agent(self, *a: Any, **k: Any) -> Any:
        return self._write("remove_router_from_agent")

    def add_dhcp_agent_to_network(self, *a: Any, **k: Any) -> Any:
        return self._write("add_dhcp_agent_to_network")

    def remove_dhcp_agent_from_network(self, *a: Any, **k: Any) -> Any:
        return self._write("remove_dhcp_agent_from_network")

    def create_port(self, *a: Any, **k: Any) -> Any:
        return self._write("create_port")

    def update_port(self, *a: Any, **k: Any) -> Any:
        return self._write("update_port")

    def delete_port(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_port")

    def update_quota(self, *a: Any, **k: Any) -> Any:
        return self._write("update_quota")

    def delete_quota(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_quota")


class FakeBlockStorage:
    """Mimics the block storage proxy; write methods only record that they were hit."""

    def __init__(self, volumes: List[Dict[str, Any]]) -> None:
        self._volumes = volumes
        # Optional override for find_volume results (e.g. a record without an ID).
        self.find_result: Optional[Dict[str, Any]] = None
        # Optional error raised by get_volume only (find_volume still works).
        self.get_error: Optional[Exception] = None
        self.quota: Dict[str, Any] = load_fixture("volume_quota.json")
        self.quota_project_ids: List[str] = []
        self.calls: List[str] = []
        # Keyword arguments of every volumes() call.
        self.list_kwargs: List[Dict[str, Any]] = []
        self.write_calls: List[str] = []
        self.error: Optional[Exception] = None

    def _maybe_fail(self) -> None:
        if self.error is not None:
            raise self.error

    def volumes(self, details: bool = False, **kwargs: Any) -> Any:
        self.calls.append("volumes")
        self.list_kwargs.append(dict(kwargs, details=details))
        self._maybe_fail()
        assert details is True
        return iter(copy.deepcopy(self._volumes))

    def get_volume(self, volume: str) -> Dict[str, Any]:
        self.calls.append("get_volume")
        self._maybe_fail()
        if self.get_error is not None:
            raise self.get_error
        for item in self._volumes:
            if item["id"] == volume:
                return copy.deepcopy(item)
        raise sdk_exc.NotFoundException("No Volume found for " + volume)

    def find_volume(self, name_or_id: str, ignore_missing: bool = True, **_: Any) -> Any:
        self.calls.append("find_volume")
        self._maybe_fail()
        assert ignore_missing is True
        if self.find_result is not None:
            return copy.deepcopy(self.find_result)
        for item in self._volumes:
            if name_or_id in (item["id"], item["name"]):
                return {"id": item["id"], "name": item["name"]}
        return None

    def get_quota_set(self, project: str, usage: bool = False, **_: Any) -> Dict[str, Any]:
        self.calls.append("get_quota_set")
        self.quota_project_ids.append(project)
        self._maybe_fail()
        assert usage is True
        return copy.deepcopy(self.quota)

    def _write(self, name: str) -> Any:
        self.write_calls.append(name)
        return None

    def create_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("create_volume")

    def delete_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_volume")

    def extend_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("extend_volume")

    def set_volume_status(self, *a: Any, **k: Any) -> Any:
        return self._write("set_volume_status")

    def reset_volume_status(self, *a: Any, **k: Any) -> Any:
        return self._write("reset_volume_status")

    def retype_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("retype_volume")

    def attach_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("attach_volume")

    def detach_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("detach_volume")

    def unmanage_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("unmanage_volume")

    def migrate_volume(self, *a: Any, **k: Any) -> Any:
        return self._write("migrate_volume")

    def create_snapshot(self, *a: Any, **k: Any) -> Any:
        return self._write("create_snapshot")

    def create_backup(self, *a: Any, **k: Any) -> Any:
        return self._write("create_backup")

    def update_quota_set(self, *a: Any, **k: Any) -> Any:
        return self._write("update_quota_set")

    def revert_quota_set(self, *a: Any, **k: Any) -> Any:
        return self._write("revert_quota_set")

    def delete_quota_set(self, *a: Any, **k: Any) -> Any:
        return self._write("delete_quota_set")


class _FakeSingleGet:
    """Shared base of the image and identity fakes: one get by ID, write traps."""

    kind = ""
    _WRITES: tuple = ()

    def __init__(self, items: List[Dict[str, Any]]) -> None:
        self._items = items
        # Optional error raised by the get method.
        self.get_error: Optional[Exception] = None
        self.calls: List[str] = []
        self.requested_ids: List[str] = []
        self.write_calls: List[str] = []

    def _get(self, call: str, item_id: str) -> Dict[str, Any]:
        self.calls.append(call)
        self.requested_ids.append(item_id)
        if self.get_error is not None:
            raise self.get_error
        for item in self._items:
            if item["id"] == item_id:
                return copy.deepcopy(item)
        raise sdk_exc.NotFoundException(f"No {self.kind} found for " + item_id)

    def __getattr__(self, name: str) -> Any:
        if name in type(self)._WRITES:
            return lambda *a, **k: self.write_calls.append(name)
        raise AttributeError(name)


class FakeImage(_FakeSingleGet):
    """Mimics the image proxy."""

    kind = "Image"
    _WRITES = (
        "delete_image",
        "upload_image",
        "create_image",
        "update_image",
        "download_image",
        "deactivate_image",
        "add_tag",
        "images",
        "find_image",
    )

    def get_image(self, image: str) -> Dict[str, Any]:
        return self._get("get_image", image)


class FakeIdentity(_FakeSingleGet):
    """Mimics the identity proxy."""

    kind = "Project"
    _WRITES = (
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
    )

    def __init__(self, items: List[Dict[str, Any]], app_credentials: List[Dict[str, Any]]) -> None:
        super().__init__(items)
        self._app_credentials = app_credentials
        self.requested_user_ids: List[str] = []

    def get_project(self, project: str) -> Dict[str, Any]:
        return self._get("get_project", project)

    def get_application_credential(self, user: str, application_credential: str) -> Dict[str, Any]:
        self.calls.append("get_application_credential")
        self.requested_user_ids.append(user)
        self.requested_ids.append(application_credential)
        if self.get_error is not None:
            raise self.get_error
        for item in self._app_credentials:
            if item["id"] == application_credential and item["user_id"] == user:
                return copy.deepcopy(item)
        raise sdk_exc.NotFoundException(
            "No ApplicationCredential found for " + application_credential
        )


# User and application credential of the (fake) token; see FakeAccess.
TOKEN_USER_ID = "9f8e7d6c5b4a39281706f5e4d3c2b1a0"  # noqa: S105  # fictional ID
TOKEN_APP_CREDENTIAL_ID = "a1b2c3d4e5f60718293a4b5c6d7e8f90"  # noqa: S105  # fictional ID


class FakeAccess:
    """Mimics a keystoneauth ``AccessInfoV3`` (only the attributes read)."""

    def __init__(
        self,
        user_id: Any = TOKEN_USER_ID,
        application_credential_id: Any = TOKEN_APP_CREDENTIAL_ID,
        role_names: Any = ("reader",),
    ) -> None:
        self.user_id = user_id
        self.application_credential_id = application_credential_id
        self.role_names = role_names


class FakeAuth:
    """Mimics a keystoneauth identity plugin: ``get_access(session)``."""

    def __init__(self) -> None:
        self.access: Any = FakeAccess()
        self.error: Optional[Exception] = None
        self.calls: List[str] = []

    def get_access(self, session: Any) -> Any:
        self.calls.append("get_access")
        if self.error is not None:
            raise self.error
        return self.access


class FakeSession:
    """Mimics a keystoneauth session; only ``auth`` is read by the facade."""

    def __init__(self) -> None:
        self.auth: Any = FakeAuth()

    def request(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("raw session requests must never be reachable")


class FakeConnection:
    def __init__(self) -> None:
        self.compute = FakeCompute(
            load_fixture("servers_list.json"),
            load_fixture("server_show.json"),
            load_fixture("server_actions.json"),
            load_fixture("hypervisors_list.json"),
            load_fixture("compute_services.json"),
            load_fixture("flavors_list.json"),
            load_fixture("flavor_extra_specs.json"),
        )
        self.network = FakeNetwork(
            load_fixture("network_agents.json"),
            load_fixture("ports_list.json"),
        )
        self.block_storage = FakeBlockStorage(load_fixture("volumes_list.json"))
        self.image = FakeImage(load_fixture("images_list.json"))
        self.identity = FakeIdentity(
            load_fixture("projects_list.json"), load_fixture("application_credentials.json")
        )
        self.session = FakeSession()
        # Project the (fake) token is scoped to.
        self.current_project_id: Any = "0123456789abcdef0123456789abcdef"

    def put(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("put must never be reachable")

    def post(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("post must never be reachable")

    def delete(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("delete must never be reachable")
