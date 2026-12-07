import ast
import os
from typing import Any, Dict, List

import pytest

from ostack_agent.api import names
from ostack_agent.api.client import ApiError, NotFound
from ostack_agent.api.names import (
    MAX_LIST_ITEMS,
    MAX_VOLUME_LOOKUPS,
    NameResolver,
    cap_items,
    clean_name,
    label,
)
from ostack_agent.readonly import ReadOnlyViolation


class Lookup:
    """Fake read method: counts calls, returns records or raises."""

    def __init__(self, records: Dict[str, Any], error: Any = None) -> None:
        self.records = records
        self.error = error
        self.calls: List[str] = []

    def __call__(self, resource_id: str) -> Any:
        self.calls.append(resource_id)
        if self.error is not None:
            raise self.error
        if resource_id not in self.records:
            raise NotFound("volume not found")
        return self.records[resource_id]


def test_label() -> None:
    assert label("data-01", "v1") == "data-01 (v1)"
    assert label(None, "v1") == "v1"
    assert label("", "v1") == "v1"


def test_name_and_cache() -> None:
    lookup = Lookup({"v1": {"id": "v1", "name": "data-01"}})
    resolver = NameResolver(lookup)
    assert resolver.name("v1") == "data-01"
    assert resolver.name("v1") == "data-01"
    assert lookup.calls == ["v1"]
    assert resolver.lookups == 1


def test_names_skips_unresolved_and_caches_failures() -> None:
    lookup = Lookup({"v1": {"name": "data-01"}, "v2": {"name": ""}})
    resolver = NameResolver(lookup)
    assert resolver.names(["v1", "v2", "missing", "v1", "missing"]) == {"v1": "data-01"}
    assert lookup.calls == ["v1", "v2", "missing"]


@pytest.mark.parametrize(
    "error",
    [ApiError("HTTP 403 Forbidden"), NotFound("volume not found"), ApiError("timeout")],
)
def test_failed_lookup_gives_no_name(error: Exception) -> None:
    lookup = Lookup({}, error=error)
    resolver = NameResolver(lookup)
    assert resolver.name("v1") is None
    assert resolver.name("v1") is None
    assert lookup.calls == ["v1"]


def test_read_only_violation_propagates() -> None:
    resolver = NameResolver(Lookup({}, error=ReadOnlyViolation("block_storage: denied")))
    with pytest.raises(ReadOnlyViolation):
        resolver.name("v1")


def test_limit_caps_lookups() -> None:
    ids = [f"v{i}" for i in range(30)]
    lookup = Lookup({i: {"name": f"name-{i}"} for i in ids})
    resolver = NameResolver(lookup, limit=MAX_VOLUME_LOOKUPS)
    found = resolver.names(ids)
    assert MAX_VOLUME_LOOKUPS == 20
    assert len(lookup.calls) == 20
    assert list(found) == ids[:20]
    # Cached IDs still resolve after the cap without a new call.
    assert resolver.name("v0") == "name-v0"
    assert len(lookup.calls) == 20


def test_accept_rejects_without_lookup() -> None:
    lookup = Lookup({"a/b": {"name": "x"}})
    resolver = NameResolver(lookup, accept=lambda value: "/" not in value)
    assert resolver.name("a/b") is None
    assert lookup.calls == []


def test_clean_name() -> None:
    assert clean_name(None) is None
    assert clean_name("") is None
    assert clean_name("  \n ") is None
    assert clean_name("a\nb\tc\x1b[31m") == "a b c [31m"
    cleaned = clean_name("vol password=FakeFixtureNamePw7\nx")
    assert cleaned is not None and "FakeFixtureNamePw7" not in cleaned
    assert "\n" not in cleaned
    assert len(clean_name("x" * 500) or "") == names.MAX_NAME_LEN


def test_no_agent_module_imports() -> None:
    path = os.path.join(os.path.dirname(names.__file__), "names.py")
    with open(path, encoding="utf-8") as handle:
        tree = ast.parse(handle.read())
    imported: List[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
    forbidden = (
        "ostack_agent.agent_cli",
        "ostack_agent.agent_app",
        "ostack_agent.agent",
        "ostack_agent.providers",
        "ostack_agent.tui",
        "ostack_agent.export",
    )
    for module in imported:
        assert not any(module == bad or module.startswith(bad + ".") for bad in forbidden)


def test_cap_items() -> None:
    assert cap_items([]) == []
    assert cap_items(["a", "b", "c"], limit=3) == ["a", "b", "c"]
    assert cap_items(["a", "b", "c", "d"], limit=3) == ["a", "b", "... 2 more"]
    items = [str(i) for i in range(MAX_LIST_ITEMS + 1)]
    capped = cap_items(items)
    assert len(capped) == MAX_LIST_ITEMS and capped[-1] == "... 2 more"
    # A copy, never the caller's list.
    small = ["a"]
    assert cap_items(small) is not small
