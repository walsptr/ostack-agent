"""`ReadOnlyCloud.current_role_names` (R4-e2c): role names of the token only."""

from typing import Any

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc

from ostack_agent.api.client import ApiError, ReadOnlyCloud
from tests.fake_cloud import FakeConnection


class Access:
    """keystoneauth ``AccessInfoV3`` stand-in with ``role_names``."""

    def __init__(self, role_names: Any) -> None:
        self.role_names = role_names


def _cloud(access: Any = None) -> Any:
    conn = FakeConnection()
    if access is not None:
        conn.session.auth.access = access
    return ReadOnlyCloud(lambda: conn), conn


def test_role_names_sorted_unique_stripped() -> None:
    cloud, conn = _cloud(Access(["reader", " member ", "reader", "admin"]))
    assert cloud.current_role_names() == ("admin", "member", "reader")
    assert conn.session.auth.calls == ["get_access"]
    assert conn.identity.calls == []
    assert conn.compute.calls == []


def test_role_names_tuple_type() -> None:
    cloud, _ = _cloud(Access(("reader",)))
    result = cloud.current_role_names()
    assert isinstance(result, tuple) and result == ("reader",)


def test_role_names_empty() -> None:
    cloud, _ = _cloud(Access([]))
    assert cloud.current_role_names() == ()


@pytest.mark.parametrize(
    "names, expected",
    [
        ([None, 7, ["admin"], {"name": "admin"}, b"admin", "", "  ", "reader"], ("reader",)),
        ([1, 2], ()),
    ],
)
def test_role_names_non_strings_ignored(names: Any, expected: Any) -> None:
    cloud, _ = _cloud(Access(names))
    assert cloud.current_role_names() == expected


def test_role_names_fallback_to_token_body() -> None:
    class OldAccess:
        def __init__(self) -> None:
            self._data = {
                "token": {
                    "roles": [
                        {"id": "r1", "name": "member"},
                        {"id": "r2", "name": "admin"},
                        {"id": "r3"},
                        {"id": "r4", "name": 5},
                        "admin-as-string",
                    ]
                }
            }

    cloud, _ = _cloud(OldAccess())
    assert cloud.current_role_names() == ("admin", "member")


def test_role_names_property_error_falls_back() -> None:
    class Access2:
        _data = {"token": {"roles": [{"name": "reader"}]}}

        @property
        def role_names(self) -> Any:
            raise KeyError("token")

    cloud, _ = _cloud(Access2())
    assert cloud.current_role_names() == ("reader",)


@pytest.mark.parametrize(
    "data",
    [None, {}, {"token": None}, {"token": {"roles": "admin"}}, {"token": {"roles": None}}],
)
def test_role_names_odd_token_body(data: Any) -> None:
    class Access3:
        role_names = "admin"  # not a list: ignored

        def __init__(self) -> None:
            self._data = data

    cloud, _ = _cloud(Access3())
    assert cloud.current_role_names() == ()


def test_role_names_without_auth_plugin() -> None:
    cloud, conn = _cloud()
    conn.session.auth = None
    assert cloud.current_role_names() == ()


@pytest.mark.parametrize(
    "error",
    [
        ksa_exc.Unauthorized("password=FakeFixtureSecret9 rejected"),
        sdk_exc.ConfigException("token=FakeFixtureSecret9"),
    ],
)
def test_role_names_errors_wrapped_and_redacted(error: Exception) -> None:
    cloud, conn = _cloud()
    conn.session.auth.error = error
    with pytest.raises(ApiError) as info:
        cloud.current_role_names()
    assert "FakeFixtureSecret9" not in str(info.value)


def test_role_names_factory_error_wrapped() -> None:
    def factory() -> Any:
        raise sdk_exc.ConfigException("cloud lab-reader: token=FakeFixtureSecret9")

    with pytest.raises(ApiError) as info:
        ReadOnlyCloud(factory).current_role_names()
    assert "FakeFixtureSecret9" not in str(info.value)


def test_role_names_never_expose_access_object() -> None:
    access = Access(["reader"])
    cloud, _ = _cloud(access)
    result = cloud.current_role_names()
    assert all(type(name) is str for name in result)
    assert access not in result
