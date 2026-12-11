"""`ostack info credential`: the facade reads, the pure shaper and the CLI."""

import datetime
import json
import pathlib
from typing import Any, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api import credentials as cr
from ostack_agent.api.client import (
    FORBIDDEN_MESSAGE,
    ApiError,
    Forbidden,
    NotFound,
    ReadOnlyCloud,
)
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.readonly import ReadOnlyViolation
from tests.fake_cloud import (
    TOKEN_APP_CREDENTIAL_ID,
    TOKEN_USER_ID,
    FakeAccess,
    FakeConnection,
)
from tests.test_agent_cli import _imported_modules

runner = CliRunner()

UTC = datetime.timezone.utc
# Fixture credential expires 2027-01-15T08:30:00Z.
NOW = datetime.datetime(2027, 1, 12, 4, 20, 0, tzinfo=UTC)
SECRET = "FakeFixtureAppCredSecret7"  # noqa: S105  # fictional fixture secret
HIDDEN = (
    SECRET,
    "secret",
    "roles",
    "/v2.1/servers",
    "compute",
    "GET",
    "description",
    "fictional",
    "project_id",
    "0123456789abcdef0123456789abcdef",
    "user_id",
    TOKEN_USER_ID,
    "keystone.example.com",
    "unrestricted",
)


def _at(*args: int) -> datetime.datetime:
    return datetime.datetime(*args, tzinfo=UTC)


# --- facade -----------------------------------------------------------------


def _cloud() -> Any:
    conn = FakeConnection()
    return ReadOnlyCloud(lambda: conn), conn


def test_current_application_credential_returns_ids_only() -> None:
    cloud, conn = _cloud()
    assert cloud.current_application_credential() == (TOKEN_USER_ID, TOKEN_APP_CREDENTIAL_ID)
    assert conn.session.auth.calls == ["get_access"]
    assert conn.identity.calls == []


@pytest.mark.parametrize(
    "user_id,cred_id,expected",
    [
        (" u1 ", " c1 ", ("u1", "c1")),
        (TOKEN_USER_ID, None, (TOKEN_USER_ID, None)),
        (TOKEN_USER_ID, "", (TOKEN_USER_ID, None)),
        (None, "c1", (None, "c1")),
        (123, ["c1"], (None, None)),
    ],
)
def test_current_application_credential_shapes(user_id: Any, cred_id: Any, expected: Any) -> None:
    cloud, conn = _cloud()
    conn.session.auth.access = FakeAccess(user_id, cred_id)
    assert cloud.current_application_credential() == expected


def test_current_application_credential_old_keystoneauth_token_body() -> None:
    class OldAccess:
        user_id = TOKEN_USER_ID

        def __init__(self) -> None:
            self._data = {"token": {"application_credential": {"id": "c-old"}}}

        @property
        def application_credential(self) -> Any:
            raise KeyError("application_credential")

    cloud, conn = _cloud()
    conn.session.auth.access = OldAccess()
    assert cloud.current_application_credential() == (TOKEN_USER_ID, "c-old")


def test_current_application_credential_property_key_error() -> None:
    class Access:
        user_id = TOKEN_USER_ID
        _data = {"token": {"user": {}}}

        @property
        def application_credential_id(self) -> Any:
            raise KeyError("application_credential")

    cloud, conn = _cloud()
    conn.session.auth.access = Access()
    assert cloud.current_application_credential() == (TOKEN_USER_ID, None)


def test_current_application_credential_without_auth_plugin() -> None:
    cloud, conn = _cloud()
    conn.session.auth = None
    assert cloud.current_application_credential() == (None, None)


@pytest.mark.parametrize(
    "error",
    [
        ksa_exc.Unauthorized("password=FakeFixtureSecret8 rejected"),
        sdk_exc.ConfigException("token=FakeFixtureSecret8"),
    ],
)
def test_current_application_credential_errors_wrapped_and_redacted(error: Exception) -> None:
    cloud, conn = _cloud()
    conn.session.auth.error = error
    with pytest.raises(ApiError) as info:
        cloud.current_application_credential()
    assert "FakeFixtureSecret8" not in str(info.value)


def test_get_application_credential_one_get() -> None:
    cloud, conn = _cloud()
    record = cloud.identity.get_application_credential(TOKEN_USER_ID, TOKEN_APP_CREDENTIAL_ID)
    assert record["name"] == "ostack-agent-reader"
    assert conn.identity.calls == ["get_application_credential"]
    assert conn.identity.requested_user_ids == [TOKEN_USER_ID]
    assert conn.identity.requested_ids == [TOKEN_APP_CREDENTIAL_ID]
    assert conn.identity.write_calls == []


def test_get_application_credential_not_found() -> None:
    cloud, _ = _cloud()
    with pytest.raises(NotFound) as info:
        cloud.identity.get_application_credential(TOKEN_USER_ID, "dead")
    assert str(info.value) == "application credential not found"


def test_get_application_credential_forbidden() -> None:
    cloud, conn = _cloud()
    conn.identity.get_error = sdk_exc.ForbiddenException("policy token=FakeFixtureSecret8")
    with pytest.raises(Forbidden) as info:
        cloud.identity.get_application_credential(TOKEN_USER_ID, TOKEN_APP_CREDENTIAL_ID)
    assert str(info.value) == FORBIDDEN_MESSAGE


@pytest.mark.parametrize(
    "name",
    [
        "application_credentials",
        "create_application_credential",
        "delete_application_credential",
        "find_application_credential",
        "session",
    ],
)
def test_identity_has_no_other_credential_methods(name: str) -> None:
    cloud, conn = _cloud()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud.identity, name)
    assert conn.identity.write_calls == []


@pytest.mark.parametrize("name", ["session", "auth", "access", "token", "_access"])
def test_cloud_does_not_expose_auth(name: str) -> None:
    cloud, _ = _cloud()
    cloud.current_application_credential()
    with pytest.raises(ReadOnlyViolation):
        getattr(cloud, name)


# --- pure shaper ------------------------------------------------------------


def test_credentials_module_is_pure() -> None:
    path = pathlib.Path(cr.__file__)
    names = _imported_modules(path)
    assert names <= {
        "datetime",
        "math",
        "re",
        "typing",
        "typing.Any",
        "typing.Callable",
        "typing.Dict",
        "typing.Iterable",
        "typing.Mapping",
        "typing.Optional",
        "typing.Tuple",
    }


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2027-01-15T08:30:00.000000", "2027-01-15T08:30:00Z"),
        ("2027-01-15T08:30:00", "2027-01-15T08:30:00Z"),
        ("2027-01-15T08:30:00.5", "2027-01-15T08:30:00Z"),
        ("2027-01-15 08:30:00", "2027-01-15T08:30:00Z"),
        ("2027-01-15T08:30:00Z", "2027-01-15T08:30:00Z"),
        ("2027-01-15T08:30:00.123456+00:00", "2027-01-15T08:30:00Z"),
        ("2027-01-15T15:30:00+07:00", "2027-01-15T08:30:00Z"),
        ("2027-01-15T03:00:00-0530", "2027-01-15T08:30:00Z"),
        (" 2027-01-15T08:30:00 ", "2027-01-15T08:30:00Z"),
    ],
)
def test_expires_at_normalized(value: str, expected: str) -> None:
    view = cr.credential_view({"expires_at": value}, lambda: NOW)
    assert view["expires_at"] == expected
    assert view["expires_in"] == "3d 4h"
    assert view["expires_in_seconds"] == 3 * 86400 + 4 * 3600 + 10 * 60


def test_expires_never() -> None:
    view = cr.credential_view({"id": "c1", "expires_at": None}, lambda: NOW)
    assert (view["expires_at"], view["expires_in"], view["expires_in_seconds"]) == (
        "never",
        "-",
        None,
    )
    assert cr.credential_view({"id": "c1"}, lambda: NOW)["expires_at"] == "never"


@pytest.mark.parametrize(
    "value",
    [
        "2027-02-30T00:00:00",
        "2027-13-01T00:00:00",
        "2027-01-15T25:00:00",
        "2027-01-15",
        "tomorrow",
        "",
        "2027-01-15T08:30:00+25:00",
        "2027-01-15T08:30:00 password=FakeFixtureSecret8",
        "2" * 100,
        "9999-12-31T23:59:59-01:00",
        "0001-01-01T00:00:00+01:00",
        1735689600,
        1735689600.5,
        ["2027-01-15T08:30:00"],
        {"at": "2027-01-15T08:30:00"},
        True,
        False,
    ],
)
def test_expires_unknown(value: Any) -> None:
    view = cr.credential_view({"expires_at": value}, lambda: NOW)
    assert (view["expires_at"], view["expires_in"], view["expires_in_seconds"]) == (
        "unknown",
        "-",
        None,
    )


def test_expires_far_year() -> None:
    view = cr.credential_view({"expires_at": "9999-12-31T23:59:59"}, lambda: NOW)
    assert view["expires_at"] == "9999-12-31T23:59:59Z"
    seconds = view["expires_in_seconds"]
    assert seconds > 0
    assert view["expires_in"] == f"{seconds // 86400}d {seconds % 86400 // 3600}h"


@pytest.mark.parametrize(
    "now,text,seconds",
    [
        (_at(2027, 1, 15, 8, 30, 0), "expired", 0),
        (_at(2027, 1, 15, 8, 30, 1), "expired", -1),
        (_at(2027, 1, 20, 0, 0, 0), "expired", -(4 * 86400 + 15 * 3600 + 30 * 60)),
        (_at(2027, 1, 15, 8, 29, 59), "1s", 1),
        (_at(2027, 1, 15, 8, 0, 0), "30m", 1800),
        (_at(2027, 1, 15, 3, 20, 0), "5h 10m", 5 * 3600 + 600),
        (_at(2027, 1, 14, 8, 30, 1), "23h 59m", 86399),
        (_at(2027, 1, 14, 8, 30, 0), "1d 0h", 86400),
        (datetime.datetime(2027, 1, 15, 8, 29, 59, 500000, tzinfo=UTC), "expired", 0),
        (datetime.datetime(2027, 1, 15, 8, 30, 0, 500000, tzinfo=UTC), "expired", -1),
        # Naive clock values are UTC; aware ones in another zone are converted.
        (datetime.datetime(2027, 1, 15, 3, 20, 0), "5h 10m", 5 * 3600 + 600),
        (
            datetime.datetime(
                2027, 1, 15, 10, 20, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7))
            ),
            "5h 10m",
            5 * 3600 + 600,
        ),
    ],
)
def test_expires_in_boundaries(now: datetime.datetime, text: str, seconds: int) -> None:
    view = cr.credential_view({"expires_at": "2027-01-15T08:30:00.000000"}, lambda: now)
    assert view["expires_in"] == text
    assert view["expires_in_seconds"] == seconds


def test_view_only_allowlisted_keys() -> None:
    record = {
        "id": " c1 ",
        "name": "n1",
        "secret": SECRET,
        "roles": [{"name": "reader"}],
        "expires_at": None,
    }
    view = cr.credential_view(record, lambda: NOW)
    assert list(view) == list(cr.JSON_FIELDS)
    assert view["id"] == "c1" and view["name"] == "n1"
    assert SECRET not in json.dumps(view)


@pytest.mark.parametrize("value", [None, 7, ["x"], "", "   "])
def test_view_id_name_non_text(value: Any) -> None:
    view = cr.credential_view({"id": value, "name": value}, lambda: NOW)
    assert view["id"] is None and view["name"] is None


def test_default_clock_is_aware_utc() -> None:
    now = cr.utc_now()
    assert now.utcoffset() == datetime.timedelta(0)


# --- CLI --------------------------------------------------------------------


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    monkeypatch.setattr(cli, "credential_now_fn", lambda: NOW)
    return fake


def _invoke(args: List[str]) -> Any:
    return runner.invoke(app, args)


def _hidden(text: str) -> None:
    for needle in HIDDEN:
        assert needle not in text, needle


def test_credential_is_info_resource() -> None:
    assert "credential" in cli.INFO_RESOURCES
    result = _invoke(["info", "--help"])
    assert "credential" in result.stdout


def test_credential_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "credential"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        f"id: {TOKEN_APP_CREDENTIAL_ID}",
        "name: ostack-agent-reader",
        "expires_at: 2027-01-15T08:30:00Z",
        "expires_in: 3d 4h",
        "role: reader",
        "access_rules: 1",
    ]
    assert result.stderr == ""
    _hidden(result.output)
    assert conn.identity.calls == ["get_application_credential"]
    assert conn.identity.requested_user_ids == [TOKEN_USER_ID]
    assert conn.identity.write_calls == []


def test_credential_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "credential", "--json"])
    assert result.exit_code == 0, result.output
    assert len(result.stdout.strip().splitlines()) == 1
    data = json.loads(result.stdout)
    assert data == {
        "id": TOKEN_APP_CREDENTIAL_ID,
        "name": "ostack-agent-reader",
        "expires_at": "2027-01-15T08:30:00Z",
        "expires_in": "3d 4h",
        "expires_in_seconds": 3 * 86400 + 4 * 3600 + 10 * 60,
        "role": "reader",
        "access_rules": 1,
    }
    assert list(data) == list(cr.JSON_FIELDS)
    _hidden(result.output)


def test_credential_json_expired_and_never(conn: FakeConnection) -> None:
    item = conn.identity._app_credentials[0]
    item["expires_at"] = "2027-01-12T04:19:00"
    data = json.loads(_invoke(["info", "credential", "--json"]).stdout)
    assert data["expires_in"] == "expired" and data["expires_in_seconds"] == -60
    item["expires_at"] = None
    data = json.loads(_invoke(["info", "credential", "--json"]).stdout)
    assert data["expires_at"] == "never" and data["expires_in_seconds"] is None
    item["expires_at"] = "not-a-date password=FakeFixtureSecret8"
    result = _invoke(["info", "credential"])
    assert "expires_at: unknown" in result.stdout and "expires_in: -" in result.stdout
    assert "FakeFixtureSecret8" not in result.output and "not-a-date" not in result.output


def test_credential_name_redacted(conn: FakeConnection) -> None:
    conn.identity._app_credentials[0]["name"] = "token=FakeFixtureSecret8"
    for args in (["info", "credential"], ["info", "credential", "--json"]):
        result = _invoke(args)
        assert result.exit_code == 0
        assert "FakeFixtureSecret8" not in result.output


@pytest.mark.parametrize("ref", [TOKEN_APP_CREDENTIAL_ID, "some-name-FakeEcho1"])
def test_credential_rejects_id(conn: FakeConnection, ref: str) -> None:
    result = _invoke(["info", "credential", ref])
    assert result.exit_code == ERROR_EXIT
    assert ref not in result.output
    assert result.stderr.startswith("ostack: info credential takes no ID")
    assert conn.session.auth.calls == [] and conn.identity.calls == []


@pytest.mark.parametrize("cred_id", [None, ""])
def test_credential_not_application_credential(conn: FakeConnection, cred_id: Any) -> None:
    conn.session.auth.access = FakeAccess(TOKEN_USER_ID, cred_id)
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == (
        "ostack: the current cloud credential is not an application credential"
    )
    assert result.stdout == ""
    assert conn.identity.calls == []


def test_credential_missing_user_id(conn: FakeConnection) -> None:
    conn.session.auth.access = FakeAccess(None, TOKEN_APP_CREDENTIAL_ID)
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert conn.identity.calls == []


def test_credential_invalid_ids_from_token(conn: FakeConnection) -> None:
    conn.session.auth.access = FakeAccess("../users", "x/y")
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert "x/y" not in result.output and "../users" not in result.output
    assert conn.identity.calls == []


def test_credential_forbidden(conn: FakeConnection) -> None:
    conn.identity.get_error = sdk_exc.ForbiddenException("policy token=FakeFixtureSecret8")
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == f"ostack: {FORBIDDEN_MESSAGE}"


def test_credential_not_found(conn: FakeConnection) -> None:
    conn.identity._app_credentials[0]["id"] = "other"
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == "ostack: application credential not found"


@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.HttpException(
            "failed https://admin:FakeFixtureSecret8@keystone.example.com/v3 " + "x" * 400
        ),
        ksa_exc.ConnectFailure("password=FakeFixtureSecret8 " + "y" * 400),
    ],
)
def test_credential_other_errors_redacted_and_short(conn: FakeConnection, error: Exception) -> None:
    conn.identity.get_error = error
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert "FakeFixtureSecret8" not in result.output
    message = result.stderr.strip()[len("ostack: ") :]
    assert len(message) <= 200 + len(type(error).__name__) + 2


def test_credential_token_error(conn: FakeConnection) -> None:
    conn.session.auth.error = ksa_exc.Unauthorized("password=FakeFixtureSecret8 rejected")
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert "FakeFixtureSecret8" not in result.output
    assert conn.identity.calls == []


# --- role class and access rules (R4-e5a) ----------------------------------

LEAKMARK = "LEAKMARK-planted-rule"


@pytest.mark.parametrize(
    "names,expected",
    [
        ((), "unknown"),
        (("admin",), "admin"),
        (("admin", "member", "reader"), "admin"),
        (("admin", "reader"), "admin"),
        (("member",), "member"),
        (("_member_",), "member"),
        (("member", "reader"), "member"),
        (("_member_", "reader"), "member"),
        (("reader",), "reader"),
        (("reader", "load-balancer_observer"), "reader"),
        (("Admin",), "unknown"),
        (("ADMIN", "Reader", "Member"), "unknown"),
        ((" admin ",), "unknown"),
        (("admin2", "readers", "member_"), "unknown"),
        (("heat_stack_owner", "swiftoperator"), "unknown"),
        (("password=FakeFixtureSecret8",), "unknown"),
        ((None, 1, ["admin"]), "unknown"),
        ([b"admin"], "unknown"),
        (iter(["reader"]), "reader"),
    ],
)
def test_role_class_table(names: Any, expected: str) -> None:
    assert cr.role_class(names) == expected


def test_role_classes_constant() -> None:
    assert cr.ROLE_CLASSES == ("admin", "member", "reader", "unknown")


@pytest.mark.parametrize(
    "record,expected",
    [
        ({}, 0),
        ({"access_rules": None}, 0),
        ({"access_rules": []}, 0),
        ({"access_rules": [{"path": "/x"}]}, 1),
        ({"access_rules": [{}, {}, {}]}, 3),
        ({"access_rules": "rules"}, None),
        ({"access_rules": {"path": "/x"}}, None),
        ({"access_rules": ({"path": "/x"},)}, None),
        ({"access_rules": 2}, None),
        ({"access_rules": True}, None),
        ({"access_rules": False}, None),
    ],
)
def test_access_rules_count(record: Any, expected: Any) -> None:
    assert cr.access_rules_count(record) == expected
    assert cr.credential_view(record, lambda: NOW)["access_rules"] == expected


def test_view_role_from_names_and_default() -> None:
    assert cr.credential_view({}, lambda: NOW)["role"] == "unknown"
    assert cr.credential_view({}, lambda: NOW, ("admin", "reader"))["role"] == "admin"


def test_view_never_leaks_access_rule_content() -> None:
    record = {
        "access_rules": [
            {"path": f"/{LEAKMARK}/path", "method": "GET", "service": f"{LEAKMARK}-service"},
            {"id": f"{LEAKMARK}-id", "path": "/v2.1/servers/*", "service": "compute"},
        ],
        "roles": [{"name": f"{LEAKMARK}-role"}],
    }
    view = cr.credential_view(record, lambda: NOW, (f"{LEAKMARK}-name",))
    assert view["access_rules"] == 2 and view["role"] == "unknown"
    assert LEAKMARK not in json.dumps(view)


@pytest.mark.parametrize(
    "names,role",
    [
        (("admin", "member", "reader"), "admin"),
        (("_member_",), "member"),
        (("reader",), "reader"),
        ((), "unknown"),
        (None, "unknown"),
        ((f"{LEAKMARK}-name",), "unknown"),
    ],
)
def test_credential_cli_role(conn: FakeConnection, names: Any, role: str) -> None:
    conn.session.auth.access = FakeAccess(role_names=names)
    text = _invoke(["info", "credential"])
    assert text.exit_code == 0, text.output
    assert f"role: {role}" in text.stdout.splitlines()
    data = json.loads(_invoke(["info", "credential", "--json"]).stdout)
    assert data["role"] == role
    for output in (text.output, json.dumps(data)):
        assert LEAKMARK not in output
        if role != "admin":
            assert "admin" not in output


@pytest.mark.parametrize(
    "rules,shown,value",
    [
        (None, "0", 0),
        ([], "0", 0),
        ([{"path": f"/{LEAKMARK}", "method": "GET", "service": f"{LEAKMARK}-svc"}] * 3, "3", 3),
        (f"{LEAKMARK}-odd", "-", None),
        ({"path": f"/{LEAKMARK}"}, "-", None),
    ],
)
def test_credential_cli_access_rules(
    conn: FakeConnection, rules: Any, shown: str, value: Any
) -> None:
    conn.identity._app_credentials[0]["access_rules"] = rules
    text = _invoke(["info", "credential"])
    assert f"access_rules: {shown}" in text.stdout.splitlines()
    data = json.loads(_invoke(["info", "credential", "--json"]).stdout)
    assert data["access_rules"] == value
    assert LEAKMARK not in text.output and LEAKMARK not in json.dumps(data)


def test_credential_cli_access_rules_missing_key(conn: FakeConnection) -> None:
    del conn.identity._app_credentials[0]["access_rules"]
    data = json.loads(_invoke(["info", "credential", "--json"]).stdout)
    assert data["access_rules"] == 0


def test_credential_cli_no_auth_plugin_for_roles_is_unknown(
    conn: FakeConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ReadOnlyCloud, "current_role_names", lambda self: ())
    data = json.loads(_invoke(["info", "credential", "--json"]).stdout)
    assert data["role"] == "unknown"


def test_credential_cli_role_read_error_is_the_api_error_path(
    conn: FakeConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(self: Any) -> Any:
        raise ApiError("role read failed password=FakeFixtureSecret8")

    monkeypatch.setattr(ReadOnlyCloud, "current_role_names", fail)
    result = _invoke(["info", "credential"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureSecret8" not in result.output


def test_credential_cli_makes_no_extra_api_call(conn: FakeConnection) -> None:
    conn.session.auth.access = FakeAccess(role_names=("admin",))
    assert _invoke(["info", "credential"]).exit_code == 0
    assert conn.identity.calls == ["get_application_credential"]
    assert set(conn.session.auth.calls) == {"get_access"}
    assert conn.identity.write_calls == []
