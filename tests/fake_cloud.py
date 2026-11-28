"""Fixture-backed fake openstacksdk connection (no network, no clouds.yaml)."""

import copy
import json
import os
from typing import Any, Dict, List, Optional

from openstack import exceptions as sdk_exc

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "api")


def load_fixture(name: str) -> Any:
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as handle:
        return json.load(handle)


class FakeCompute:
    """Mimics the compute proxy; write methods only record that they were hit."""

    def __init__(self, servers: List[Dict[str, Any]], detail: Dict[str, Any]) -> None:
        self._servers = servers
        self._detail = detail
        self.calls: List[str] = []
        self.write_calls: List[str] = []
        self.error: Optional[Exception] = None

    def _maybe_fail(self) -> None:
        if self.error is not None:
            raise self.error

    def servers(self, details: bool = True, **_: Any) -> Any:
        self.calls.append("servers")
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
        for server in [self._detail] + self._servers:
            if name_or_id in (server["id"], server["name"]):
                return {"id": server["id"], "name": server["name"]}
        if ignore_missing:
            return None
        raise sdk_exc.NotFoundException("No Server found for " + name_or_id)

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


class FakeConnection:
    def __init__(self) -> None:
        self.compute = FakeCompute(
            load_fixture("servers_list.json"), load_fixture("server_show.json")
        )
        self.session = object()

    def put(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("put must never be reachable")

    def post(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("post must never be reachable")

    def delete(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("delete must never be reachable")
