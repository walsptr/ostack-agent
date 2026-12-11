"""Read-only HTTP guard on the keystoneauth1 Session (M5.5 R4-e1).

The pure check (``readonly.check_http_request``) is tested with a table; the
installed guard is tested with a real keystoneauth1 ``Session`` and a real
openstacksdk ``Connection`` whose ``requests`` transport is a fake adapter
(no network): a refused request must never reach the adapter.
"""

import json
from typing import Any, Callable, Dict, List, Optional, Tuple

import openstack.config
import openstack.connection
import pytest
import requests
from keystoneauth1 import session as ks_session
from keystoneauth1.identity import v3
from requests.adapters import BaseAdapter
from requests.models import PreparedRequest, Response
from typer.testing import CliRunner

from ostack_agent import cli, readonly
from ostack_agent.api import client
from ostack_agent.api.client import (
    HTTP_GUARD_NOT_INSTALLED,
    ReadOnlyCloud,
    default_connection_factory,
    install_http_guard,
)
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.config import Config
from ostack_agent.readonly import (
    HTTP_GUARD_NO_IDENTITY,
    HTTP_GUARD_REFUSED,
    ReadOnlyViolation,
    check_http_method,
    check_http_request,
    identity_token_target,
)

pytestmark = pytest.mark.filterwarnings("ignore:Support for InfluxDB")

runner = CliRunner()

# The real builder, kept before any test replaces ``openstack.config.get_cloud_region``.
_REAL_GET_CLOUD_REGION = openstack.config.get_cloud_region

KEYSTONE = "https://keystone.example.test:13000"
AUTH_URL = KEYSTONE + "/v3"
TOKEN_URL = KEYSTONE + "/v3/auth/tokens"
TARGET = identity_token_target(AUTH_URL)
PASSWORD = "FakeFixtureGuardPw1"  # noqa: S105 - dummy test credential
TOKEN = "FakeFixtureGuardToken1"  # noqa: S105 - dummy test token

NOVA = "https://nova.example.test:13774/v2.1"
NEUTRON = "https://neutron.example.test:13696"
CINDER = "https://cinder.example.test:13776/v3/p1"
GLANCE = "https://glance.example.test:13292"

SERVICE_URLS = [
    NOVA + "/servers/abc",
    NEUTRON + "/v2.0/networks/n1",
    CINDER + "/volumes/v1",
    GLANCE + "/v2/images/i1",
    KEYSTONE + "/v3/projects/p2",
    KEYSTONE + "/v3/users/u1/application_credentials",
]
WRITE_METHODS = ["POST", "PUT", "PATCH", "DELETE"]


# --------------------------------------------------------------------------
# pure check
# --------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "get", "Get", "HEAD", "head"])
@pytest.mark.parametrize("url", [NOVA + "/servers/detail", TOKEN_URL, "/relative", "", None])
def test_read_methods_pass_for_any_url(method: str, url: Any) -> None:
    check_http_request(method, url, TARGET)


@pytest.mark.parametrize(
    "url",
    [
        TOKEN_URL,
        "HTTPS://KEYSTONE.example.TEST:13000/v3/auth/tokens",
        "https://keystone.example.test:13000/v3/auth/tokens",
    ],
)
@pytest.mark.parametrize("method", ["POST", "post", "Post"])
def test_token_post_passes(method: str, url: str) -> None:
    check_http_request(method, url, TARGET)


def test_default_port_is_normalized() -> None:
    target = identity_token_target("https://keystone.example.test/v3")
    check_http_request("POST", "https://keystone.example.test:443/v3/auth/tokens", target)
    check_http_request("POST", "https://keystone.example.test/v3/auth/tokens", target)
    plain = identity_token_target("http://keystone.example.test:80")
    check_http_request("POST", "http://keystone.example.test/v3/auth/tokens", plain)


TOKEN_POST_DENIED = [
    "https://other.example.test:13000/v3/auth/tokens",
    "http://keystone.example.test:13000/v3/auth/tokens",
    "https://keystone.example.test:5000/v3/auth/tokens",
    "https://keystone.example.test/v3/auth/tokens",
    "https://keystone.example.test:13000/v3/auth/tokens/",
    "https://keystone.example.test:13000/v3/auth/tokens/x",
    "https://keystone.example.test:13000/v3/auth/tokensX",
    "https://keystone.example.test:13000/v3/auth/tokens?nocatalog",
    "https://keystone.example.test:13000/v3/auth/tokens?",
    "https://keystone.example.test:13000/v3/auth/tokens#x",
    "https://keystone.example.test:13000/v3/users/u1/application_credentials",
    "https://keystone.example.test:13000/v3/auth/OS-FEDERATION/identity_providers/x",
    "https://keystone.example.test:13000/v3/auth/tokens/../../projects",
    "https://keystone.example.test:13000/v3/x/../auth/tokens",
    "https://keystone.example.test:13000/v3/auth/%2e%2e/tokens",
    "https://keystone.example.test:13000/v3/auth%2Ftokens",
    "https://keystone.example.test:13000/v3/auth/token%73",
    "https://keystone.example.test:13000//v3/auth/tokens",
    "https://keystone.example.test:13000/V3/auth/tokens",
    "https://user@keystone.example.test:13000/v3/auth/tokens",
    "https://keystone.example.test:13000\\@other.example.test/v3/auth/tokens",
    "https://keystone.example.test:13000/v3/auth/tokens ",
    "https://keystone.example.test:99999/v3/auth/tokens",
    "ftp://keystone.example.test:13000/v3/auth/tokens",
    "/v3/auth/tokens",
    "",
    None,
    b"https://keystone.example.test:13000/v3/auth/tokens",
]


@pytest.mark.parametrize("url", TOKEN_POST_DENIED)
def test_post_elsewhere_is_refused(url: Any) -> None:
    with pytest.raises(ReadOnlyViolation) as excinfo:
        check_http_request("POST", url, TARGET)
    assert str(excinfo.value) == HTTP_GUARD_REFUSED


@pytest.mark.parametrize(
    "method",
    [
        "PUT",
        "PATCH",
        "DELETE",
        "OPTIONS",
        "CONNECT",
        "TRACE",
        "COPY",
        "LINK",
        "delete",
        "",
        " GET",
        "GET ",
        "PO ST",
        "ɡet",
        None,
        1,
        b"GET",
    ],
)
@pytest.mark.parametrize("url", [TOKEN_URL, NOVA + "/servers/abc"])
def test_other_methods_are_refused(method: Any, url: str) -> None:
    with pytest.raises(ReadOnlyViolation) as excinfo:
        check_http_request(method, url, TARGET)
    assert str(excinfo.value) == HTTP_GUARD_REFUSED


@pytest.mark.parametrize(
    "target",
    [None, (), ("https", "keystone.example.test", 13000), ("https", "", 443, "/v3/auth/tokens")],
)
def test_post_refused_without_valid_target(target: Any) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_http_request("POST", TOKEN_URL, target)


def test_refusal_never_echoes_method_or_url() -> None:
    url = NOVA + "/servers/secret-id-123?token=" + TOKEN
    with pytest.raises(ReadOnlyViolation) as excinfo:
        check_http_request("DELETE", url, TARGET)
    text = str(excinfo.value)
    assert "DELETE" not in text and "secret-id-123" not in text and TOKEN not in text
    assert "nova" not in text


@pytest.mark.parametrize(
    ("auth_url", "expected"),
    [
        (AUTH_URL, ("https", "keystone.example.test", 13000, "/v3/auth/tokens")),
        (AUTH_URL + "/", ("https", "keystone.example.test", 13000, "/v3/auth/tokens")),
        (KEYSTONE, ("https", "keystone.example.test", 13000, "/v3/auth/tokens")),
        (KEYSTONE + "/", ("https", "keystone.example.test", 13000, "/v3/auth/tokens")),
        (KEYSTONE + "/v2.0", ("https", "keystone.example.test", 13000, "/v3/auth/tokens")),
        (
            "HTTPS://Keystone.Example.TEST/identity/v3",
            ("https", "keystone.example.test", 443, "/identity/v3/auth/tokens"),
        ),
        ("http://192.0.2.10:5000", ("http", "192.0.2.10", 5000, "/v3/auth/tokens")),
        ("http://[2001:db8::1]:5000/v3", ("http", "2001:db8::1", 5000, "/v3/auth/tokens")),
    ],
)
def test_identity_token_target(auth_url: str, expected: Tuple[str, str, int, str]) -> None:
    assert identity_token_target(auth_url) == expected


@pytest.mark.parametrize(
    "auth_url",
    [
        None,
        "",
        1,
        "keystone.example.test:5000",
        "ftp://keystone.example.test/v3",
        "https:///v3",
        "https://keystone.example.test:5000/v3?x=1",
        "https://keystone.example.test:5000/v3#x",
        "https://keystone.example.test:5000/%763",
        "https://user:pw@keystone.example.test:5000/v3",
        "https://keystone.example.test:5000/a/../v3",
        "https://keystone.example.test:5000/a//v3",
        "https://keystone.example.test:5000/./v3",
        "https://keystone.example.test:notaport/v3",
        "https://keystone.example.test:5000/v3\n",
    ],
)
def test_identity_token_target_fails_closed(auth_url: Any) -> None:
    with pytest.raises(ReadOnlyViolation) as excinfo:
        identity_token_target(auth_url)
    assert str(excinfo.value) == HTTP_GUARD_NO_IDENTITY


def test_check_http_method_still_exists() -> None:
    check_http_method("GET")
    with pytest.raises(ReadOnlyViolation):
        check_http_method("POST")


# --------------------------------------------------------------------------
# fake transport
# --------------------------------------------------------------------------


def _catalog() -> List[Dict[str, Any]]:
    services = [
        ("compute", NOVA),
        ("network", NEUTRON),
        ("block-storage", CINDER),
        ("volumev3", CINDER),
        ("image", GLANCE),
        ("identity", KEYSTONE),
    ]
    return [
        {
            "type": kind,
            "name": kind,
            "id": kind,
            "endpoints": [
                {
                    "interface": "public",
                    "region": "regionOne",
                    "region_id": "regionOne",
                    "url": url,
                    "id": kind + "-public",
                }
            ],
        }
        for kind, url in services
    ]


def _token_body() -> Dict[str, Any]:
    domain = {"id": "default", "name": "Default"}
    return {
        "token": {
            "methods": ["password"],
            "expires_at": "2999-01-01T00:00:00.000000Z",
            "issued_at": "2020-01-01T00:00:00.000000Z",
            "user": {"id": "u1", "name": "reader", "domain": domain},
            "project": {"id": "p1", "name": "demo", "domain": domain},
            "roles": [{"id": "r1", "name": "reader"}],
            "catalog": _catalog(),
        }
    }


def _version(href: str, version_id: str) -> Dict[str, Any]:
    return {"id": version_id, "status": "CURRENT", "links": [{"rel": "self", "href": href}]}


def _get_body(url: str) -> Dict[str, Any]:
    path = url.split("?", 1)[0].rstrip("/")
    if path == AUTH_URL:
        return {"version": _version(AUTH_URL + "/", "v3.14")}
    if path == KEYSTONE:
        return {"versions": {"values": [_version(AUTH_URL + "/", "v3.14")]}}
    if path == GLANCE:
        return {"versions": [_version(GLANCE + "/v2/", "v2.9")]}
    if path.endswith("/servers/detail"):
        return {"servers": []}
    if path.endswith("/v2.0/ports"):
        return {"ports": []}
    if path.endswith("/volumes/detail"):
        return {"volumes": []}
    return {}


class FakeTransport(BaseAdapter):
    """``requests`` transport adapter: records every request it receives."""

    def __init__(self, redirect_auth_to: Optional[str] = None) -> None:
        super().__init__()
        self.seen: List[Tuple[str, str]] = []
        self.redirect_auth_to = redirect_auth_to

    def send(self, request: PreparedRequest, **kwargs: Any) -> Response:  # type: ignore[override]
        method = str(request.method)
        url = str(request.url)
        self.seen.append((method, url))
        response = Response()
        response.request = request
        response.url = url
        response.headers["Content-Type"] = "application/json"
        if method == "POST" and url == TOKEN_URL:
            if self.redirect_auth_to is not None:
                response.status_code = 307
                response.headers["Location"] = self.redirect_auth_to
                body: Dict[str, Any] = {}
            else:
                response.status_code = 201
                response.headers["X-Subject-Token"] = TOKEN
                body = _token_body()
        elif method in ("GET", "HEAD"):
            response.status_code = 200
            body = _get_body(url)
        else:
            response.status_code = 204
            body = {}
        response._content = json.dumps(body).encode("utf-8")
        return response

    def close(self) -> None:
        pass

    def writes(self) -> List[Tuple[str, str]]:
        return [(m, u) for m, u in self.seen if m not in ("GET", "HEAD")]


def _mount(session: ks_session.Session, transport: FakeTransport) -> None:
    session.session.mount("https://", transport)
    session.session.mount("http://", transport)


def _ks_session(transport: FakeTransport, auth_url: str = AUTH_URL) -> ks_session.Session:
    auth = v3.Password(
        auth_url=auth_url,
        username="reader",
        password=PASSWORD,
        project_name="demo",
        user_domain_name="Default",
        project_domain_name="Default",
    )
    session = ks_session.Session(auth=auth)
    _mount(session, transport)
    return session


# --------------------------------------------------------------------------
# real keystoneauth1 Session
# --------------------------------------------------------------------------


def test_get_and_token_post_reach_transport() -> None:
    transport = FakeTransport()
    session = _ks_session(transport)
    install_http_guard(session)
    response = session.get("/servers/detail", endpoint_filter={"service_type": "compute"})
    assert response.json() == {"servers": []}
    assert ("POST", TOKEN_URL) in transport.seen
    assert ("GET", NOVA + "/servers/detail") in transport.seen
    assert transport.writes() == [("POST", TOKEN_URL)]


@pytest.mark.parametrize("method", WRITE_METHODS)
@pytest.mark.parametrize("url", SERVICE_URLS)
def test_writes_never_reach_transport(method: str, url: str) -> None:
    transport = FakeTransport()
    session = _ks_session(transport)
    install_http_guard(session)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        session.request(url, method, json={"x": 1})
    assert str(excinfo.value) == HTTP_GUARD_REFUSED
    # The token request is the only non-read request that left the process.
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert all(u != url for _m, u in transport.seen)


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"])
def test_unauthenticated_writes_never_reach_transport(method: str) -> None:
    transport = FakeTransport()
    session = _ks_session(transport)
    install_http_guard(session)
    with pytest.raises(ReadOnlyViolation):
        session.request(NOVA + "/servers", method, authenticated=False)
    assert transport.seen == []


def test_endpoint_filter_write_is_refused_after_auth() -> None:
    transport = FakeTransport()
    session = _ks_session(transport)
    install_http_guard(session)
    with pytest.raises(ReadOnlyViolation):
        session.delete("/servers/abc", endpoint_filter={"service_type": "compute"})
    assert transport.writes() == [("POST", TOKEN_URL)]


def test_token_post_with_query_is_refused() -> None:
    transport = FakeTransport()
    session = _ks_session(transport)
    install_http_guard(session)
    with pytest.raises(ReadOnlyViolation):
        session.post(TOKEN_URL, authenticated=False, params={"nocatalog": "1"})
    assert transport.seen == []


def test_redirected_token_post_is_refused() -> None:
    transport = FakeTransport(redirect_auth_to="https://other.example.test/v3/auth/tokens")
    session = _ks_session(transport)
    install_http_guard(session)
    with pytest.raises(ReadOnlyViolation):
        session.get(NOVA + "/servers/detail")
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert all("other.example.test" not in u for _m, u in transport.seen)


def test_guard_installed_before_first_request() -> None:
    transport = FakeTransport()
    session = _ks_session(transport)
    install_http_guard(session)
    assert transport.seen == []


class _NoAuthUrl:
    pass


@pytest.mark.parametrize("auth", [None, _NoAuthUrl()])
def test_install_fails_closed_without_auth_url(auth: Any) -> None:
    session = ks_session.Session(auth=auth)
    transport = FakeTransport()
    _mount(session, transport)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        install_http_guard(session)
    assert str(excinfo.value) == HTTP_GUARD_NO_IDENTITY
    assert transport.seen == []


def test_install_fails_closed_without_requests_transport() -> None:
    class _Session:
        auth = v3.Password(auth_url=AUTH_URL, username="reader", password=PASSWORD)
        session = object()

    with pytest.raises(ReadOnlyViolation) as excinfo:
        install_http_guard(_Session())
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED


def test_install_fails_closed_when_send_cannot_be_replaced() -> None:
    class _FrozenTransport(requests.Session):
        def __setattr__(self, name: str, value: Any) -> None:
            if name == "send":
                raise AttributeError(name)
            super().__setattr__(name, value)

    session = ks_session.Session(
        auth=v3.Password(auth_url=AUTH_URL, username="reader", password=PASSWORD),
        session=_FrozenTransport(),
    )
    with pytest.raises(ReadOnlyViolation) as excinfo:
        install_http_guard(session)
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED


# --------------------------------------------------------------------------
# real openstacksdk Connection through default_connection_factory
# --------------------------------------------------------------------------


def _region_builder(transport: FakeTransport, auth_url: str = AUTH_URL) -> Callable[..., Any]:
    def _get_cloud_region(**kwargs: Any) -> Any:
        assert kwargs == {"cloud": "lab-reader", "region_name": "regionOne"}
        region = _REAL_GET_CLOUD_REGION(
            load_yaml_config=False,
            load_envvars=False,
            auth_type="password",
            auth={
                "auth_url": auth_url,
                "username": "reader",
                "password": PASSWORD,
                "project_name": "demo",
                "user_domain_name": "Default",
                "project_domain_name": "Default",
            },
            region_name="regionOne",
        )
        _mount(region.get_session(), transport)
        return region

    return _get_cloud_region


@pytest.fixture
def sdk_transport(monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
    transport = FakeTransport()
    monkeypatch.setattr(openstack.config, "get_cloud_region", _region_builder(transport))
    return transport


def _connect() -> Any:
    return default_connection_factory(Config(cloud="lab-reader", region="regionOne"))()


def test_factory_connection_uses_guarded_session(sdk_transport: FakeTransport) -> None:
    conn = _connect()
    assert sdk_transport.seen == []
    with pytest.raises(ReadOnlyViolation):
        conn.session.request(NOVA + "/servers", "POST", authenticated=False)
    assert sdk_transport.seen == []


def test_factory_sdk_read_passes(sdk_transport: FakeTransport) -> None:
    conn = _connect()
    assert list(conn.compute.servers()) == []
    assert ("GET", NOVA + "/servers/detail") in sdk_transport.seen
    assert sdk_transport.writes() == [("POST", TOKEN_URL)]


SDK_WRITES: List[Tuple[str, Callable[[Any], Any]]] = [
    ("compute.delete_server", lambda c: c.compute.delete_server("abc")),
    ("compute.create_server", lambda c: c.compute.create_server(name="x", flavor_id="f")),
    ("compute.update_server", lambda c: c.compute.update_server("abc", name="y")),
    ("network.delete_network", lambda c: c.network.delete_network("n1")),
    ("network.create_network", lambda c: c.network.create_network(name="n")),
    ("network.update_port", lambda c: c.network.update_port("p1", name="y")),
    ("block_storage.delete_volume", lambda c: c.block_storage.delete_volume("v1")),
    ("block_storage.create_volume", lambda c: c.block_storage.create_volume(size=1)),
    ("image.delete_image", lambda c: c.image.delete_image("i1")),
    ("identity.delete_project", lambda c: c.identity.delete_project("p2")),
    ("identity.create_project", lambda c: c.identity.create_project(name="p")),
]


@pytest.mark.parametrize(("name", "call"), SDK_WRITES, ids=[name for name, _ in SDK_WRITES])
def test_factory_sdk_writes_never_sent(
    sdk_transport: FakeTransport, name: str, call: Callable[[Any], Any]
) -> None:
    conn = _connect()
    with pytest.raises(ReadOnlyViolation) as excinfo:
        call(conn)
    assert str(excinfo.value) == HTTP_GUARD_REFUSED
    assert sdk_transport.writes() == [("POST", TOKEN_URL)]


def test_factory_fails_closed_on_bad_auth_url(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = FakeTransport()
    builder = _region_builder(transport, auth_url=AUTH_URL + "?x=1")
    monkeypatch.setattr(openstack.config, "get_cloud_region", builder)
    created: List[Any] = []
    monkeypatch.setattr(openstack.connection, "Connection", lambda **kw: created.append(kw))
    with pytest.raises(ReadOnlyViolation) as excinfo:
        _connect()
    assert str(excinfo.value) == HTTP_GUARD_NO_IDENTITY
    assert created == []
    assert transport.seen == []


def test_factory_refuses_connection_with_other_session(
    sdk_transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _OtherConnection:
        def __init__(self, **kwargs: Any) -> None:
            self.session = ks_session.Session()

    monkeypatch.setattr(openstack.connection, "Connection", _OtherConnection)
    with pytest.raises(ReadOnlyViolation) as excinfo:
        _connect()
    assert str(excinfo.value) == HTTP_GUARD_NOT_INSTALLED


def test_factory_is_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: List[Any] = []
    monkeypatch.setattr(openstack.config, "get_cloud_region", lambda **kw: calls.append(kw))
    default_connection_factory(Config(cloud="lab-reader", region="regionOne"))
    assert calls == []


def test_violation_propagates_through_facade(sdk_transport: FakeTransport) -> None:
    cloud = ReadOnlyCloud(
        default_connection_factory(Config(cloud="lab-reader", region="regionOne"))
    )
    assert cloud.compute.servers() == []
    assert sdk_transport.writes() == [("POST", TOKEN_URL)]


# --------------------------------------------------------------------------
# CLI: fixed message, exit 1, no traceback
# --------------------------------------------------------------------------


@pytest.fixture
def cli_config(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\nregion: regionOne\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    monkeypatch.setattr(cli, "connection_factory", default_connection_factory)


def _assert_fixed_failure(result: Any, message: str) -> None:
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {message}\n"
    assert "Traceback" not in result.output
    assert not isinstance(result.exception, ReadOnlyViolation)


def test_cli_info_server_read_works(cli_config: None, sdk_transport: FakeTransport) -> None:
    result = runner.invoke(app, ["info", "server"])
    assert result.exit_code == 0, result.output
    assert sdk_transport.writes() == [("POST", TOKEN_URL)]


@pytest.mark.parametrize(
    ("argv", "path", "query"),
    [
        (["info", "server", "--all-projects"], NOVA + "/servers/detail", "all_tenants="),
        (["info", "volume", "--all-projects"], CINDER + "/volumes/detail", "all_tenants="),
        (["info", "port", "--all-projects"], NEUTRON + "/v2.0/ports", None),
        (["info", "port"], NEUTRON + "/v2.0/ports", "project_id=p1"),
    ],
)
def test_cli_info_list_modes_use_the_guarded_session(
    cli_config: None, sdk_transport: FakeTransport, argv: List[str], path: str, query: Any
) -> None:
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.output
    reads = [u for m, u in sdk_transport.seen if m == "GET" and u.split("?", 1)[0] == path]
    assert len(reads) == 1
    if query is None:
        assert "?" not in reads[0]
    else:
        assert query in reads[0].split("?", 1)[1]
    assert sdk_transport.writes() == [("POST", TOKEN_URL)]


def test_cli_refused_redirect_is_fixed_error(
    cli_config: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = "https://other.example.test/v3/auth/tokens"
    transport = FakeTransport(redirect_auth_to=other)
    monkeypatch.setattr(openstack.config, "get_cloud_region", _region_builder(transport))
    result = runner.invoke(app, ["info", "server"])
    _assert_fixed_failure(result, HTTP_GUARD_REFUSED)
    assert all("other.example.test" not in u for _m, u in transport.seen)
    assert "other.example.test" not in result.output


def test_cli_fails_closed_without_identity(
    cli_config: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = FakeTransport()
    builder = _region_builder(transport, auth_url="ftp://keystone.example.test/v3")
    monkeypatch.setattr(openstack.config, "get_cloud_region", builder)
    result = runner.invoke(app, ["info", "server"])
    _assert_fixed_failure(result, HTTP_GUARD_NO_IDENTITY)
    assert transport.seen == []


def test_cli_write_through_session_is_fixed_error(
    cli_config: None, sdk_transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A (hypothetical) facade bug that sends a write ends in the fixed line."""
    real_factory = default_connection_factory

    class _WritingCompute:
        def __init__(self, conn: Any) -> None:
            self._conn = conn

        def servers(self, **kwargs: Any) -> Any:
            self._conn.session.delete(NOVA + "/servers/abc")
            return []

    class _Conn:
        def __init__(self, conn: Any) -> None:
            self.compute = _WritingCompute(conn)

    def _factory(cfg: Config) -> Callable[[], Any]:
        connect = real_factory(cfg)
        return lambda: _Conn(connect())

    monkeypatch.setattr(cli, "connection_factory", _factory)
    result = runner.invoke(app, ["info", "server"])
    _assert_fixed_failure(result, HTTP_GUARD_REFUSED)
    assert sdk_transport.writes() == [("POST", TOKEN_URL)]


def test_client_module_reexports() -> None:
    assert client.install_http_guard is install_http_guard
    assert readonly.KEYSTONE_AUTH_PATH == "/v3/auth/tokens"
