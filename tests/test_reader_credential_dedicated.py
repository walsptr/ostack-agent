"""Tests for ``create-reader-credential.sh --dedicated-user PROJECT``.

The harness of ``test_reader_credential_script`` is reused (fake ``openstack``,
``sudo``, ``getent`` and ``id`` first in PATH). On top of it a fake ``python3``
runs the identity code of the script with the real interpreter, with a fake
``openstack`` package (an in-memory Keystone kept in ``FAKE_STATE``) first on
``sys.path``. The fake records every Keystone call; a password is only ever
recorded as its SHA-256 digest and length.
"""

import ast
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess  # nosec B404 - test runs a local interpreter with fixed argv
import sys

import pytest
import yaml

from tests.test_reader_credential_script import (
    _FAKE_COMMON,
    AUTH_URL,
    CRED_ID,
    EXAMPLE_RULES,
    OTHER_CLOUD,
    RAW,
    SUDO_PREFIX,
    Env,
    _assert_no_secret_leak,
    _assert_revoke_output,
    _assert_runuser_form,
    _clouds_doc,
    _split_heredoc,
    _write_exec,
)

pytestmark = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)

_REST, _WRITER = _split_heredoc(RAW, "EOF")
SHELL, IDENTITY_PART = _split_heredoc(_REST, "PYEOF")
IDENTITY_CODE = IDENTITY_PART + "\n"

PROJECT = "ostack-ro"
PROJECT_ID = "1" * 32
OTHER_PROJECT_ID = "2" * 32
ADMIN_PROJECT_ID = "3" * 32
DOMAIN = "default"
READER_ID = "role-reader"
MEMBER_ID = "role-member"
ADMIN_ID = "role-admin"
USER = "ostack-agent"
NEW_USER_ID = "9" * 32
OLD_USER_ID = "8" * 32
CRED_NAME = "ostack-agent-reader"
PASSWORD_LEN = 64  # secrets.token_urlsafe(48)
WRITES = ("POST", "PUT", "PATCH", "DELETE")

# --- fakes --------------------------------------------------------------------

FAKE_PYTHON3 = """
args = sys.argv[1:]
log({"cmd": "python3", "argv": args, "env": dict(os.environ)})
if len(args) < 3 or args[:2] != ["-I", "-c"]:
    sys.exit(9)
if flag("identity_sigterm"):
    import signal
    os.kill(os.getpid(), signal.SIGTERM)
if flag("identity_exit"):
    sys.exit(int(value("identity_exit", "1")))
sys.path.insert(0, os.path.join(STATE, "sdk"))
sys.argv = ["-c"] + args[3:]
exec(compile(args[2], "<identity>", "exec"), {"__name__": "__main__"})
"""

FAKE_SDK = r"""
import copy
import hashlib
import json
import os

STATE = os.environ["FAKE_STATE"]
KEYSTONE = os.path.join(STATE, "keystone.json")


def _log(entry):
    entry = dict(entry, cmd="sdk")
    with open(os.path.join(STATE, "log"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _flag(name):
    return os.path.exists(os.path.join(STATE, name))


def _value(name):
    with open(os.path.join(STATE, name), encoding="utf-8") as fh:
        return fh.read().strip()


def _load():
    with open(KEYSTONE, encoding="utf-8") as fh:
        return json.load(fh)


def _save(ks):
    with open(KEYSTONE, "w", encoding="utf-8") as fh:
        json.dump(ks, fh)


def _digest(password):
    return {"sha256": hashlib.sha256(password.encode()).hexdigest(), "len": len(password)}


def _public(user):
    return {k: v for k, v in user.items() if k != "password"}


class Response:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


class Adapter:
    def __init__(self, who, user_id=None, project_id=None):
        self.who = who
        self.user_id = user_id
        self.project_id = project_id

    def get(self, url, **kw):
        return self._request("GET", url, **kw)

    def post(self, url, **kw):
        return self._request("POST", url, **kw)

    def patch(self, url, **kw):
        return self._request("PATCH", url, **kw)

    def put(self, url, **kw):
        return self._request("PUT", url, **kw)

    def delete(self, url, **kw):
        return self._request("DELETE", url, **kw)

    def _request(self, method, url, raise_exc=True, params=None, json=None):
        body = copy.deepcopy(json)
        if body and isinstance(body.get("user"), dict) and "password" in body["user"]:
            body["user"]["password"] = _digest(body["user"]["password"])
        _log({"argv": [self.who, method, url], "params": params, "json": body})
        if raise_exc is not False:
            return Response(599, {})
        fails = os.path.join(STATE, "http_fail")
        if os.path.exists(fails):
            with open(fails, encoding="utf-8") as fh:
                for line in fh.read().splitlines():
                    if line and (method + " " + url).startswith(line):
                        return Response(500, {})
        ks = _load()
        resp = self._route(ks, method, url.strip("/").split("/"), params or {}, json)
        _save(ks)
        return resp

    def _route(self, ks, method, parts, params, data):
        admin = self.who == "admin"
        if method == "GET" and parts == ["projects"]:
            found = [p for p in ks["projects"] if p["name"] == params.get("name")]
            return Response(200, {"projects": found})
        if method == "GET" and len(parts) == 2 and parts[0] == "projects":
            for project in ks["projects"]:
                if project["id"] == parts[1]:
                    return Response(200, {"project": project})
            return Response(404, {})
        if method == "GET" and parts == ["roles"]:
            found = [r for r in ks["roles"] if r["name"] == params.get("name")]
            return Response(200, {"roles": found})
        if method == "GET" and parts == ["users"] and admin:
            found = [
                _public(u)
                for u in ks["users"]
                if u["name"] == params.get("name") and u["domain_id"] == params.get("domain_id")
            ]
            return Response(200, {"users": found})
        if method == "POST" and parts == ["users"] and admin:
            user = dict(data["user"], id=_value("new_user_id"))
            ks["users"].append(user)
            return Response(201, {"user": _public(user)})
        if method == "PATCH" and len(parts) == 2 and parts[0] == "users" and admin:
            for user in ks["users"]:
                if user["id"] == parts[1]:
                    user["password"] = _digest(data["user"]["password"])
                    return Response(200, {"user": _public(user)})
            return Response(404, {})
        if method == "GET" and parts == ["role_assignments"] and admin:
            uid = params.get("user.id")
            found = [a for a in ks["assignments"] if a.get("user", {}).get("id") == uid]
            return Response(200, {"role_assignments": found})
        if method == "GET" and len(parts) == 3 and parts[::2] == ["users", "groups"] and admin:
            return Response(200, {"groups": ks["groups"].get(parts[1], [])})
        if (
            method == "PUT"
            and len(parts) == 6
            and parts[::2] == ["projects", "users", "roles"]
            and admin
        ):
            ks["assignments"].append(
                {
                    "user": {"id": parts[3]},
                    "role": {"id": parts[5]},
                    "scope": {"project": {"id": parts[1]}},
                }
            )
            return Response(204)
        if len(parts) >= 3 and parts[0] == "users" and parts[2] == "application_credentials":
            uid = parts[1]
            if method == "GET" and len(parts) == 3 and admin:
                found = [
                    c
                    for c in ks["creds"]
                    if c["user_id"] == uid and c["name"] == params.get("name")
                ]
                return Response(200, {"application_credentials": found})
            if method == "POST" and len(parts) == 3:
                if self.who != "user" or self.user_id != uid:
                    return Response(403, {})
                # Like Keystone: every role of the credential must be a role
                # of the token, i.e. directly assigned on the token's project.
                scope = {"project": {"id": self.project_id}}
                assigned = {
                    a["role"]["id"]
                    for a in ks["assignments"]
                    if a.get("user", {}).get("id") == uid and a.get("scope") == scope
                }
                wanted = data["application_credential"].get("roles") or []
                if not wanted or any(r.get("id") not in assigned for r in wanted):
                    return Response(403, {})
                cred = dict(data["application_credential"], id=_value("cred_id"), user_id=uid)
                ks["creds"].append(cred)
                made = dict(cred, secret=_value("secret"))
                return Response(201, {"application_credential": made})
            if method == "DELETE" and len(parts) == 4 and admin:
                before = len(ks["creds"])
                ks["creds"] = [
                    c for c in ks["creds"] if not (c["user_id"] == uid and c["id"] == parts[3])
                ]
                return Response(204 if len(ks["creds"]) < before else 404)
        return Response(404, {})


class Connection:
    def __init__(self, who, user_id=None, project_id=None):
        self.identity = Adapter(who, user_id, project_id)

    def connect_as(self, **kwargs):
        logged = dict(kwargs)
        password = logged.pop("password", None) or ""
        logged["password"] = _digest(password)
        _log({"argv": ["connect_as"], "kwargs": logged})
        if _flag("auth_fail"):
            raise RuntimeError("authentication failed with password " + password)
        for user in _load()["users"]:
            if user["id"] == kwargs.get("user_id") and user.get("password") == _digest(password):
                return Connection("user", user["id"], kwargs.get("project_id"))
        raise RuntimeError("authentication failed")


class ConfigException(Exception):  # like openstack.exceptions.ConfigException
    pass


def connect(**kwargs):
    # The OS_* environment the sdk would read (the real one consults OS_CLOUD
    # and, without clouds.yaml, fails with ConfigException).
    env = {k: v for k, v in os.environ.items() if k.startswith("OS_")}
    _log({"argv": ["connect"], "kwargs": kwargs, "env": env})
    if "OS_CLOUD" in env or "OS_CLOUD_NAME" in env:
        raise ConfigException("Cloud " + env.get("OS_CLOUD", "") + " was not found.")
    if _flag("config_fail"):
        raise ConfigException("config problem")
    if _flag("connect_fail"):
        raise RuntimeError("cannot connect")
    return Connection("admin")
"""


def _keystone():
    return {
        "projects": [
            {"id": PROJECT_ID, "name": PROJECT, "domain_id": DOMAIN},
            {"id": OTHER_PROJECT_ID, "name": "other", "domain_id": DOMAIN},
            {"id": ADMIN_PROJECT_ID, "name": "admin", "domain_id": DOMAIN},
        ],
        "roles": [
            {"id": READER_ID, "name": "reader", "domain_id": None},
            {"id": MEMBER_ID, "name": "member", "domain_id": None},
            {"id": ADMIN_ID, "name": "admin", "domain_id": None},
        ],
        "users": [],
        "assignments": [],
        "groups": {},
        "creds": [],
    }


def _assignment(role=READER_ID, project=PROJECT_ID, user=OLD_USER_ID, **extra):
    item = {"user": {"id": user}, "role": {"id": role}, "scope": {"project": {"id": project}}}
    item.update(extra)
    return item


class DedicatedEnv(Env):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        _write_exec(self.bin / "python3", f"#!{sys.executable}\n{_FAKE_COMMON}{FAKE_PYTHON3}")
        pkg = self.state / "sdk" / "openstack"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text(FAKE_SDK, encoding="utf-8")
        self.set("new_user_id", NEW_USER_ID)
        self.save_keystone(_keystone())

    def keystone(self):
        return json.loads((self.state / "keystone.json").read_text(encoding="utf-8"))

    def save_keystone(self, ks):
        (self.state / "keystone.json").write_text(json.dumps(ks), encoding="utf-8")

    def add_user(self, enabled=True, assignments=(), groups=()):
        ks = self.keystone()
        ks["users"].append(
            {
                "id": OLD_USER_ID,
                "name": USER,
                "domain_id": DOMAIN,
                "enabled": enabled,
                "default_project_id": PROJECT_ID,
            }
        )
        ks["assignments"].extend(assignments)
        if groups:
            ks["groups"][OLD_USER_ID] = list(groups)
        self.save_keystone(ks)

    def sdk(self):
        return [e for e in self.log() if e["cmd"] == "sdk"]

    def rest(self):
        """(who, method, url) of every Keystone REST call."""
        return [tuple(e["argv"]) for e in self.sdk() if len(e["argv"]) == 3]

    def writes(self):
        return [call for call in self.rest() if call[1] in WRITES]

    def modes(self):
        return [argv[3] for argv in self.calls("python3") if len(argv) > 3]


@pytest.fixture
def denv(tmp_path):
    return DedicatedEnv(tmp_path)


def _password_digest(env):
    users = [u for u in env.keystone()["users"] if "password" in u]
    assert len(users) == 1
    return users[0]["password"]


def _assert_no_password_leak(env, result):
    digest = _password_digest(env)
    assert digest["len"] == PASSWORD_LEN
    texts = [result.stdout, result.stderr]
    for dirpath, _dirs, filenames in os.walk(env.tmp):
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            with open(path, "rb") as fh:
                texts.append(fh.read().decode("utf-8", "replace"))
    size = digest["len"]
    for text in texts:
        for run in re.findall(rf"[A-Za-z0-9_-]{{{size},}}", text):
            for start in range(len(run) - size + 1):
                window = run[start : start + size].encode()
                assert hashlib.sha256(window).hexdigest() != digest["sha256"]


def _sdk_entry(env, method, url):
    found = [e for e in env.sdk() if e["argv"][1:] == [method, url]]
    assert len(found) == 1, (method, url, env.rest())
    return found[0]


def _expires(result):
    line = result.stdout.splitlines()[1]
    assert line.startswith("expires: ") and line.endswith(" UTC")
    return line[len("expires: ") : -len(" UTC")]


def _assert_success(env, result, user_id):
    assert result.returncode == 0, result.stdout + result.stderr
    expires = _expires(result)
    assert result.stdout.splitlines() == [
        f"credential: {CRED_NAME}",
        f"expires: {expires} UTC",
        f"clouds.yaml: {env.clouds}",
    ]
    assert stat.S_IMODE(env.clouds.stat().st_mode) == 0o600
    entry = yaml.safe_load(env.clouds.read_text(encoding="utf-8"))["clouds"]["overcloud-reader"]
    assert entry["auth"] == {
        "auth_url": AUTH_URL,
        "application_credential_id": CRED_ID,
        "application_credential_secret": env.secret,
    }
    # The operator's openstack CLI is never called on this path.
    assert env.calls("openstack") == []
    assert env.modes() == ["create"]
    post = _sdk_entry(env, "POST", f"/users/{user_id}/application_credentials")
    assert post["argv"][0] == "user"
    cred = post["json"]["application_credential"]
    assert cred["name"] == CRED_NAME
    assert cred["description"] == "ostack-agent read-only"
    assert cred["expires_at"] == expires
    assert cred["roles"] == [{"id": READER_ID}]
    assert cred["unrestricted"] is False
    patch = _sdk_entry(env, "PATCH", f"/users/{user_id}")
    assert patch["argv"][0] == "admin"
    assert patch["json"]["user"]["password"]["len"] == PASSWORD_LEN
    auth = [e for e in env.sdk() if e["argv"] == ["connect_as"]]
    assert len(auth) == 1
    assert auth[0]["kwargs"]["user_id"] == user_id
    assert auth[0]["kwargs"]["project_id"] == PROJECT_ID
    assert auth[0]["kwargs"]["user_domain_id"] == DOMAIN
    assert auth[0]["kwargs"]["project_domain_id"] == DOMAIN
    _assert_no_secret_leak(env, result)
    _assert_no_password_leak(env, result)
    return cred


# --- success --------------------------------------------------------------------


def test_new_user_success(denv):
    result = denv.run("--dedicated-user", PROJECT)
    cred = _assert_success(denv, result, NEW_USER_ID)
    assert "access_rules" not in cred
    user = _sdk_entry(denv, "POST", "/users")["json"]["user"]
    assert user == {
        "name": USER,
        "domain_id": DOMAIN,
        "default_project_id": PROJECT_ID,
        "enabled": True,
        "description": "ostack-agent read-only service user",
    }
    assert denv.writes() == [
        ("admin", "POST", "/users"),
        ("admin", "PUT", f"/projects/{PROJECT_ID}/users/{NEW_USER_ID}/roles/{READER_ID}"),
        ("admin", "PATCH", f"/users/{NEW_USER_ID}"),
        ("user", "POST", f"/users/{NEW_USER_ID}/application_credentials"),
    ]
    connect = [e for e in denv.sdk() if e["argv"] == ["connect"]]
    assert [{k: v for k, v in e.items() if k != "env"} for e in connect] == [
        {"cmd": "sdk", "argv": ["connect"], "kwargs": {"load_yaml_config": False}}
    ]
    assert denv.keystone()["assignments"] == [_assignment(user=NEW_USER_ID)]


def test_python3_argv_env_and_writer(denv):
    result = denv.run(
        "--dedicated-user", PROJECT, "--expires-in-days", "5", env={"OS_PASSWORD": "admin-pw"}
    )
    assert result.returncode == 0, result.stderr
    calls = denv.calls("python3")
    assert len(calls) == 1
    expires = _expires(result)
    assert calls[0] == [
        "-I",
        "-c",
        IDENTITY_CODE,
        "create",
        PROJECT,
        USER,
        CRED_NAME,
        "reader",
        "ostack-agent read-only",
        expires,
        "",
    ]
    # The identity block runs as the operator (never through sudo), with the
    # operator's OS_* environment for admin auth.
    py_env = [e["env"] for e in denv.log() if e["cmd"] == "python3"][0]
    assert py_env["OS_AUTH_URL"] == AUTH_URL
    home = str(denv.home)
    writer = [a for a in denv.calls("sudo") if "-c" in a]
    assert len(writer) == 1
    assert writer[0][: len(SUDO_PREFIX)] == SUDO_PREFIX
    assert writer[0][len(SUDO_PREFIX) :][:3] == [
        f"HOME={home}",
        "PATH=/usr/bin:/bin",
        home + "/venv/bin/python",
    ]
    assert writer[0][-6:] == ["write", home, "overcloud-reader", AUTH_URL, "", "public"]
    for argv in denv.calls("sudo"):
        assert IDENTITY_CODE not in argv
        assert "admin-pw" not in json.dumps(argv)
    _assert_no_secret_leak(denv, result)
    _assert_no_password_leak(denv, result)


def test_project_by_id(denv):
    result = denv.run("--dedicated-user", PROJECT_ID)
    _assert_success(denv, result, NEW_USER_ID)
    assert ("admin", "GET", f"/projects/{PROJECT_ID}") in denv.rest()


def test_reuse_user_with_reader_on_project(denv):
    denv.add_user(assignments=[_assignment()])
    result = denv.run("--dedicated-user", PROJECT)
    _assert_success(denv, result, OLD_USER_ID)
    assert denv.writes() == [
        ("admin", "PATCH", f"/users/{OLD_USER_ID}"),
        ("user", "POST", f"/users/{OLD_USER_ID}/application_credentials"),
    ]
    assert ("admin", "GET", "/role_assignments") in denv.rest()
    assert ("admin", "GET", f"/users/{OLD_USER_ID}/groups") in denv.rest()


def test_reuse_user_without_roles_gets_reader(denv):
    denv.add_user()
    result = denv.run("--dedicated-user", PROJECT)
    _assert_success(denv, result, OLD_USER_ID)
    assert denv.writes() == [
        ("admin", "PUT", f"/projects/{PROJECT_ID}/users/{OLD_USER_ID}/roles/{READER_ID}"),
        ("admin", "PATCH", f"/users/{OLD_USER_ID}"),
        ("user", "POST", f"/users/{OLD_USER_ID}/application_credentials"),
    ]


def test_access_rules_forwarded_unchanged(denv):
    expected = json.loads(EXAMPLE_RULES.read_text(encoding="utf-8"))
    result = denv.run("--dedicated-user", PROJECT, "--access-rules", str(EXAMPLE_RULES))
    cred = _assert_success(denv, result, NEW_USER_ID)
    assert cred["access_rules"] == expected
    argv = denv.calls("python3")[0]
    assert argv[-1] == json.dumps(expected, separators=(",", ":"))
    # The rules are validated (as the agent user) before any Keystone call.
    cmds = [e["cmd"] for e in denv.log()]
    validator = [
        i for i, e in enumerate(denv.log()) if e["cmd"] == "sudo" and e["argv"][-1] == "rules"
    ]
    assert len(validator) == 1
    assert validator[0] < cmds.index("python3")


# --- refusals (nothing written) ---------------------------------------------------

EXISTS_LINE = (
    "create-reader-credential: identity: credential ostack-agent-reader of user "
    "ostack-agent already exists; remove it first with --revoke --dedicated-user"
)
HINT_LINE = (
    "create-reader-credential: create failed; credential ostack-agent-reader of user "
    "ostack-agent may exist: check 'openstack application credential list --user "
    "ostack-agent' and run this script with --revoke --dedicated-user PROJECT"
)


def _assert_stopped(env, result, message):
    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stderr
    assert env.writes() == []
    assert not any(e["argv"] == ["connect_as"] for e in env.sdk())
    assert not env.clouds.exists()
    # One identity error only: the writer at the end of the pipeline got no
    # input, wrote nothing and printed nothing.
    assert len(re.findall(r"^create-reader-credential: identity: ", result.stderr, re.M)) == 1
    assert "writer:" not in result.stderr
    assert "not valid JSON" not in result.stderr
    assert env.modes() == ["create"]
    assert result.stdout == ""
    assert env.secret not in result.stderr


@pytest.mark.parametrize(
    "assignments,groups",
    [
        ([_assignment(role=MEMBER_ID)], ()),
        ([_assignment(), _assignment(role=MEMBER_ID)], ()),
        ([_assignment(project=OTHER_PROJECT_ID)], ()),
        ([_assignment(), _assignment(project=ADMIN_PROJECT_ID)], ()),
        (
            [
                {
                    "user": {"id": OLD_USER_ID},
                    "role": {"id": READER_ID},
                    "scope": {"domain": {"id": DOMAIN}},
                }
            ],
            (),
        ),
        (
            [
                {
                    "user": {"id": OLD_USER_ID},
                    "role": {"id": READER_ID},
                    "scope": {"system": {"all": True}},
                }
            ],
            (),
        ),
        (
            [
                _assignment(
                    scope={
                        "project": {"id": PROJECT_ID},
                        "OS-INHERIT:inherited_to": "projects",
                    }
                )
            ],
            (),
        ),
        ([_assignment(group={"id": "g1"})], ()),
        ([], ({"id": "g1", "name": "admins"},)),
        ([_assignment()], ({"id": "g1", "name": "readers"},)),
    ],
    ids=[
        "member-on-project",
        "reader-and-member",
        "reader-elsewhere",
        "reader-and-admin-project",
        "domain-scope",
        "system-scope",
        "inherited",
        "group-assignment",
        "group-member",
        "reader-and-group",
    ],
)
def test_reuse_refused(denv, assignments, groups):
    denv.add_user(assignments=assignments, groups=groups)
    before = denv.keystone()
    result = denv.run("--dedicated-user", PROJECT)
    _assert_stopped(denv, result, "user ostack-agent has other roles or groups")
    assert denv.keystone() == before


def test_disabled_user_refused(denv):
    denv.add_user(enabled=False, assignments=[_assignment()])
    result = denv.run("--dedicated-user", PROJECT)
    _assert_stopped(denv, result, "user ostack-agent is disabled")


def test_project_missing(denv):
    result = denv.run("--dedicated-user", "no-such-project")
    _assert_stopped(denv, result, "project not found")


def test_project_ambiguous(denv):
    ks = denv.keystone()
    ks["projects"].append({"id": "4" * 32, "name": PROJECT, "domain_id": "other-domain"})
    denv.save_keystone(ks)
    result = denv.run("--dedicated-user", PROJECT)
    _assert_stopped(denv, result, "project name is ambiguous; use the project ID")


def test_existing_credential_stops(denv):
    denv.add_user(assignments=[_assignment()])
    ks = denv.keystone()
    ks["creds"].append({"id": "old-cred", "name": CRED_NAME, "user_id": OLD_USER_ID})
    denv.save_keystone(ks)
    before = denv.keystone()
    result = denv.run("--dedicated-user", PROJECT)
    _assert_stopped(denv, result, "--revoke --dedicated-user")
    assert result.stderr.splitlines() == [EXISTS_LINE]
    assert "create failed" not in result.stderr
    assert "may exist" not in result.stderr
    assert denv.keystone() == before
    assert not [e for e in denv.sdk() if len(e["argv"]) == 3 and e["argv"][1] in WRITES]


def test_existing_credential_admin_stops_with_one_error(denv):
    denv.add_user(assignments=[_assignment()])
    ks = denv.keystone()
    ks["creds"].append({"id": "old-cred", "name": CRED_NAME, "user_id": OLD_USER_ID})
    denv.save_keystone(ks)
    before = denv.keystone()
    result = denv.run("--role", "admin", "--accept-admin-risk", "--dedicated-user", PROJECT)
    _assert_stopped(denv, result, "--revoke --dedicated-user")
    # The fixed --role admin warning comes before the create; after it only
    # the one identity error line.
    lines = result.stderr.splitlines()
    assert lines[-1] == EXISTS_LINE
    assert all(line.startswith("create-reader-credential: WARNING: ") for line in lines[:-1])
    assert "create failed" not in result.stderr
    assert "may exist" not in result.stderr
    assert denv.keystone() == before
    assert not [e for e in denv.sdk() if len(e["argv"]) == 3 and e["argv"][1] in WRITES]


def test_similar_credential_name_is_not_a_match(denv):
    denv.add_user(assignments=[_assignment()])
    ks = denv.keystone()
    ks["creds"].append({"id": "old-cred", "name": CRED_NAME + "-old", "user_id": OLD_USER_ID})
    denv.save_keystone(ks)
    result = denv.run("--dedicated-user", PROJECT)
    _assert_success(denv, result, OLD_USER_ID)


def test_reader_role_missing(denv):
    ks = denv.keystone()
    ks["roles"] = [r for r in ks["roles"] if r["name"] != "reader"]
    denv.save_keystone(ks)
    result = denv.run("--dedicated-user", PROJECT)
    _assert_stopped(denv, result, "role reader not found")


# --- failures and cleanup ----------------------------------------------------------


def _assert_unknown_state(env, result):
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout == ""
    assert "--revoke --dedicated-user PROJECT" in result.stderr
    assert "'openstack application credential list --user ostack-agent'" in result.stderr
    assert env.modes() == ["create"]
    assert not [c for c in env.rest() if c[1] == "DELETE"]
    # One error line from the identity block and the hint; the writer, given
    # no input, prints nothing.
    assert len(re.findall(r"^create-reader-credential: identity: ", result.stderr, re.M)) == 1
    assert "writer:" not in result.stderr
    assert "not valid JSON" not in result.stderr
    _assert_no_secret_leak(env, result)


def test_credential_create_failure_never_deletes(denv):
    denv.set("http_fail", f"POST /users/{NEW_USER_ID}/application_credentials")
    result = denv.run("--dedicated-user", PROJECT)
    _assert_unknown_state(denv, result)
    assert "cannot create the application credential" in result.stderr
    assert not denv.clouds.exists()
    _assert_no_password_leak(denv, result)


@pytest.mark.parametrize(
    "fail,message",
    [
        (f"PATCH /users/{NEW_USER_ID}", "cannot set the password of user ostack-agent"),
        (
            f"POST /users/{NEW_USER_ID}/application_credentials",
            "cannot create the application credential",
        ),
    ],
    ids=["after-grant", "after-grant-and-password"],
)
def test_failure_after_grant_keeps_unknown_state_hint(denv, fail, message):
    denv.set("http_fail", fail)
    result = denv.run("--dedicated-user", PROJECT)
    _assert_unknown_state(denv, result)
    # The role was granted before the failure: the state is unknown.
    _sdk_entry(denv, "PUT", f"/projects/{PROJECT_ID}/users/{NEW_USER_ID}/roles/{READER_ID}")
    assert result.stderr.splitlines() == [
        "create-reader-credential: identity: " + message,
        HINT_LINE,
    ]
    _sdk_entry(denv, "PATCH", f"/users/{NEW_USER_ID}")
    if "PATCH" not in fail:
        # Keystone kept the new password: it never shows up in the output.
        _assert_no_password_leak(denv, result)


@pytest.mark.parametrize("how", ["sigterm", "exit-2", "exit-4", "exit-1"])
def test_identity_other_status_keeps_unknown_state_hint(denv, how):
    if how == "sigterm":
        denv.set("identity_sigterm")
    else:
        denv.set("identity_exit", how.split("-")[1])
    result = denv.run("--dedicated-user", PROJECT)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout == ""
    assert result.stderr.splitlines() == [HINT_LINE]
    assert denv.writes() == []
    assert not denv.clouds.exists()


def test_non_dedicated_create_status_3_keeps_unknown_state_hint(denv):
    # Status 3 is only special for the identity block, never for openstack.
    denv.set("create_fail")
    denv.set("create_fail_code", "3")
    result = denv.run()
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout == ""
    assert "create failed; credential ostack-agent-reader may exist" in result.stderr
    assert "'openstack application credential list'" in result.stderr
    assert not denv.clouds.exists()


def test_auth_failure_message_is_static(denv):
    denv.set("auth_fail")
    result = denv.run("--dedicated-user", PROJECT)
    _assert_unknown_state(denv, result)
    assert "cannot authenticate as user ostack-agent" in result.stderr
    assert "authentication failed" not in result.stderr
    _assert_no_password_leak(denv, result)


def test_connect_failure(denv):
    denv.set("connect_fail")
    result = denv.run("--dedicated-user", PROJECT)
    _assert_unknown_state(denv, result)
    assert "unexpected error (RuntimeError)" in result.stderr
    assert "cannot connect" not in result.stderr
    assert denv.rest() == []


def test_config_exception_is_one_static_message(denv):
    denv.set("config_fail")
    result = denv.run("--dedicated-user", PROJECT)
    _assert_unknown_state(denv, result)
    assert "create-reader-credential: identity: unexpected error (ConfigException)\n" in (
        result.stderr
    )
    assert "config problem" not in result.stderr
    assert not denv.clouds.exists()


# --- standard overcloudrc (OS_CLOUD set, no clouds.yaml) ------------------------------

OVERCLOUDRC = {
    "OS_CLOUD": "overcloud",
    "OS_CLOUD_NAME": "overcloud",
    "OS_USERNAME": "admin",
    "OS_PASSWORD": "admin-pw",
    "OS_PROJECT_NAME": "admin",
    "OS_USER_DOMAIN_NAME": "Default",
    "OS_PROJECT_DOMAIN_NAME": "Default",
    "OS_IDENTITY_API_VERSION": "3",
    "OS_REGION_NAME": "regionOne",
}


def _assert_connect_env(env, count):
    """Every connect saw the OS_* auth variables unchanged and no OS_CLOUD."""
    seen = [e["env"] for e in env.sdk() if e["argv"] == ["connect"]]
    assert len(seen) == count
    expected = {k: v for k, v in OVERCLOUDRC.items() if k not in ("OS_CLOUD", "OS_CLOUD_NAME")}
    expected["OS_AUTH_URL"] = AUTH_URL
    for item in seen:
        assert item == expected
    # The identity process itself was started with the operator's environment.
    for py_env in [e["env"] for e in env.log() if e["cmd"] == "python3"]:
        assert py_env["OS_CLOUD"] == "overcloud"


def test_overcloudrc_create_succeeds(denv):
    result = denv.run("--dedicated-user", PROJECT, env=OVERCLOUDRC)
    _assert_success(denv, result, NEW_USER_ID)
    assert result.stderr == ""
    _assert_connect_env(denv, 1)
    assert sorted(os.listdir(denv.cfg)) == ["clouds.yaml"]
    assert not (denv.tmp / ".config").exists()
    assert "admin-pw" not in result.stdout + result.stderr


def test_overcloudrc_cleanup_delete_succeeds(denv, tmp_path):
    denv.clouds.symlink_to(tmp_path / "missing.yaml")
    result = denv.run("--dedicated-user", PROJECT, env=OVERCLOUDRC)
    assert result.returncode == 1
    assert "credential deleted" in result.stderr
    assert denv.modes() == ["create", "delete"]
    assert denv.keystone()["creds"] == []
    _assert_connect_env(denv, 2)
    assert "admin-pw" not in result.stdout + result.stderr
    _assert_no_secret_leak(denv, result)


def test_overcloudrc_revoke_succeeds(denv):
    _seed_revoke(denv)
    result = denv.run("--revoke", "--dedicated-user", PROJECT, env=OVERCLOUDRC)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    _assert_revoke_calls(denv)
    _assert_connect_env(denv, 1)
    _assert_revoke_output(denv, result)


def _run_identity_fake_sdk(env, code, *args):
    """Run identity code through the fake python3 (fake sdk on sys.path)."""
    full = {"PATH": "/usr/bin:/bin", "FAKE_STATE": str(env.state), "OS_AUTH_URL": AUTH_URL}
    full.update(OVERCLOUDRC)
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(env.bin / "python3"), "-I", "-c", code, *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=full,
    )


def test_identity_without_os_cloud_drop_fails_like_the_lab(denv):
    """Negative control: without dropping OS_CLOUD the fake sdk fails."""
    needle = "        os.environ.pop(key, None)\n"
    broken = IDENTITY_CODE.replace(needle, "        pass\n", 1)
    assert broken != IDENTITY_CODE
    args = ("revoke", PROJECT, USER, CRED_NAME)
    result = _run_identity_fake_sdk(denv, broken, *args)
    assert result.returncode == 1
    assert (
        result.stderr == "create-reader-credential: identity: unexpected error (ConfigException)\n"
    )
    result = _run_identity_fake_sdk(denv, IDENTITY_CODE, *args)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout == ""


def test_writer_failure_deletes_new_credential(denv, tmp_path):
    denv.clouds.symlink_to(tmp_path / "missing.yaml")
    result = denv.run("--dedicated-user", PROJECT)
    assert result.returncode == 1, result.stdout + result.stderr
    assert result.stdout == ""
    assert "credential deleted" in result.stderr
    assert denv.modes() == ["create", "delete"]
    assert denv.calls("python3")[1] == [
        "-I",
        "-c",
        IDENTITY_CODE,
        "delete",
        PROJECT,
        USER,
        CRED_NAME,
    ]
    deletes = [c for c in denv.rest() if c[1] == "DELETE"]
    assert deletes == [
        ("admin", "DELETE", f"/users/{NEW_USER_ID}/application_credentials/{CRED_ID}")
    ]
    assert denv.keystone()["creds"] == []
    assert denv.calls("openstack") == []
    _assert_no_secret_leak(denv, result)
    _assert_no_password_leak(denv, result)


def test_writer_failure_delete_failure_message(denv, tmp_path):
    denv.clouds.symlink_to(tmp_path / "missing.yaml")
    denv.set("http_fail", "DELETE ")
    result = denv.run("--dedicated-user", PROJECT)
    assert result.returncode == 1
    assert (
        "could not delete credential ostack-agent-reader; "
        "run this script with --revoke --dedicated-user PROJECT"
    ) in result.stderr
    assert len(denv.keystone()["creds"]) == 1
    _assert_no_secret_leak(denv, result)


# --- --revoke --dedicated-user ------------------------------------------------------

KEYSTONE_CRED_ID = "c" * 32
OPERATOR_CRED = {"id": "d" * 32, "name": CRED_NAME, "user_id": "operator-id"}
AGENT_ENTRY = {"auth": {"application_credential_id": CRED_ID}}


def _seed_revoke(env, creds=((KEYSTONE_CRED_ID, CRED_NAME),), user=True):
    """User ostack-agent with reader, its credentials and an operator credential."""
    if user:
        env.add_user(assignments=[_assignment()])
    ks = env.keystone()
    for cred_id, name in creds:
        ks["creds"].append({"id": cred_id, "name": name, "user_id": OLD_USER_ID})
    ks["creds"].append(dict(OPERATOR_CRED))
    env.save_keystone(ks)
    # The operator's own credential of the same name (seen by the fake CLI).
    env.set("names", CRED_NAME)
    _clouds_doc(env, {"other": OTHER_CLOUD, "overcloud-reader": AGENT_ENTRY})


def _assert_revoke_calls(env):
    """Only GET and admin DELETE of credentials; nothing else is changed."""
    assert env.modes() == ["revoke"]
    for who, method, url in env.rest():
        assert who == "admin"
        assert method in ("GET", "DELETE"), (method, url)
        if method == "DELETE":
            assert re.match(rf"^/users/{OLD_USER_ID}/application_credentials/[0-9a-z]+$", url)
    assert not any(e["argv"] == ["connect_as"] for e in env.sdk())
    # The operator's openstack CLI is never called on this path.
    assert env.calls("openstack") == []


def _deletes(env):
    return [c for c in env.rest() if c[1] == "DELETE"]


@pytest.mark.parametrize(
    "args",
    [["--revoke", "--dedicated-user", PROJECT], ["--dedicated-user", PROJECT, "--revoke"]],
    ids=["revoke-first", "dedicated-first"],
)
def test_revoke_dedicated_deletes_and_removes_entry(denv, args):
    _seed_revoke(denv)
    before = denv.keystone()
    result = denv.run(*args)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == ""
    _assert_revoke_output(denv, result)
    _assert_revoke_calls(denv)
    assert _deletes(denv) == [
        ("admin", "DELETE", f"/users/{OLD_USER_ID}/application_credentials/{KEYSTONE_CRED_ID}")
    ]
    ks = denv.keystone()
    # Only the agent user's credential is gone: user, assignments, groups and
    # the operator's credential of the same name are kept.
    assert ks["creds"] == [OPERATOR_CRED]
    assert ks["users"] == before["users"]
    assert ks["assignments"] == before["assignments"]
    assert ks["groups"] == before["groups"]
    doc = yaml.safe_load(denv.clouds.read_text(encoding="utf-8"))
    assert doc == {"clouds": {"other": OTHER_CLOUD}}
    assert stat.S_IMODE(denv.clouds.stat().st_mode) == 0o600
    assert sorted(os.listdir(denv.cfg)) == ["clouds.yaml"]


def test_dedicated_sudo_calls_use_runuser(denv):
    result = denv.run("--dedicated-user", PROJECT)
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_runuser_form(denv.calls("sudo"), str(denv.home))


def test_revoke_dedicated_sudo_calls_use_runuser(denv):
    _seed_revoke(denv)
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 0, result.stdout + result.stderr
    _assert_runuser_form(denv.calls("sudo"), str(denv.home))


def test_revoke_dedicated_argv_and_writer(denv):
    _seed_revoke(denv)
    result = denv.run("--revoke", "--dedicated-user", PROJECT, env={"OS_PASSWORD": "admin-pw"})
    assert result.returncode == 0, result.stderr
    assert denv.calls("python3") == [
        ["-I", "-c", IDENTITY_CODE, "revoke", PROJECT, USER, CRED_NAME]
    ]
    py_env = [e["env"] for e in denv.log() if e["cmd"] == "python3"][0]
    assert py_env["OS_AUTH_URL"] == AUTH_URL
    connect = [e for e in denv.sdk() if e["argv"] == ["connect"]]
    assert [{k: v for k, v in e.items() if k != "env"} for e in connect] == [
        {"cmd": "sdk", "argv": ["connect"], "kwargs": {"load_yaml_config": False}}
    ]
    home = str(denv.home)
    writer = [a for a in denv.calls("sudo") if "-c" in a]
    assert len(writer) == 1
    assert writer[0][: len(SUDO_PREFIX)] == SUDO_PREFIX
    assert writer[0][-3:] == ["remove", home, "overcloud-reader"]
    for argv in denv.calls("sudo"):
        assert IDENTITY_CODE not in argv
        assert PROJECT not in argv
        assert "admin-pw" not in json.dumps(argv)
    _assert_no_secret_leak(denv, result)


def test_revoke_dedicated_project_by_id(denv):
    _seed_revoke(denv)
    result = denv.run("--revoke", "--dedicated-user", PROJECT_ID)
    assert result.returncode == 0, result.stderr
    assert len(_deletes(denv)) == 1
    _assert_revoke_output(denv, result)


def test_revoke_dedicated_deletes_every_exact_match(denv):
    second = "e" * 32
    _seed_revoke(
        denv,
        creds=(
            (KEYSTONE_CRED_ID, CRED_NAME),
            (second, CRED_NAME),
            ("f" * 32, CRED_NAME + "-old"),
        ),
    )
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 0, result.stderr
    assert sorted(c[2] for c in _deletes(denv)) == sorted(
        f"/users/{OLD_USER_ID}/application_credentials/{cid}" for cid in (KEYSTONE_CRED_ID, second)
    )
    names = sorted(c["id"] for c in denv.keystone()["creds"])
    assert names == sorted(["f" * 32, OPERATOR_CRED["id"]])
    _assert_revoke_calls(denv)


def test_revoke_dedicated_twice_is_idempotent(denv):
    _seed_revoke(denv)
    first = denv.run("--dedicated-user", PROJECT, "--revoke")
    assert first.returncode == 0, first.stderr
    st = denv.clouds.stat()
    content = denv.clouds.read_bytes()
    (denv.state / "log").unlink()
    second = denv.run("--dedicated-user", PROJECT, "--revoke")
    assert second.returncode == 0, second.stderr
    assert _deletes(denv) == []
    _assert_revoke_calls(denv)
    after = denv.clouds.stat()
    assert (after.st_ino, after.st_mtime_ns) == (st.st_ino, st.st_mtime_ns)
    assert denv.clouds.read_bytes() == content
    _assert_revoke_output(denv, second)


def test_revoke_dedicated_user_missing_is_ok(denv):
    _seed_revoke(denv, creds=(), user=False)
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 0, result.stderr
    assert _deletes(denv) == []
    assert ("admin", "GET", "/users") in denv.rest()
    _assert_revoke_calls(denv)
    assert yaml.safe_load(denv.clouds.read_text(encoding="utf-8")) == {
        "clouds": {"other": OTHER_CLOUD}
    }
    _assert_revoke_output(denv, result)


def test_revoke_dedicated_credential_missing_is_ok(denv):
    _seed_revoke(denv, creds=(("f" * 32, CRED_NAME + "-old"),))
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 0, result.stderr
    assert _deletes(denv) == []
    _assert_revoke_calls(denv)
    _assert_revoke_output(denv, result)


@pytest.mark.parametrize("ambiguous", [False, True], ids=["missing", "ambiguous"])
def test_revoke_dedicated_project_problem_still_removes_entry(denv, ambiguous):
    _seed_revoke(denv)
    project = PROJECT
    if ambiguous:
        ks = denv.keystone()
        ks["projects"].append({"id": "4" * 32, "name": PROJECT, "domain_id": "other-domain"})
        denv.save_keystone(ks)
        message = "project name is ambiguous; use the project ID"
    else:
        project = "no-such-project"
        message = "project not found"
    before = denv.keystone()
    result = denv.run("--revoke", "--dedicated-user", project)
    assert result.returncode == 1
    assert message in result.stderr
    assert "could not revoke credential ostack-agent-reader of user ostack-agent" in result.stderr
    assert project not in result.stderr
    assert denv.keystone() == before
    assert _deletes(denv) == []
    _assert_revoke_calls(denv)
    assert yaml.safe_load(denv.clouds.read_text(encoding="utf-8")) == {
        "clouds": {"other": OTHER_CLOUD}
    }
    _assert_revoke_output(denv, result)


@pytest.mark.parametrize(
    "fail",
    [f"DELETE /users/{OLD_USER_ID}/application_credentials", "GET /users", "GET /projects"],
    ids=["delete", "list-users", "list-projects"],
)
def test_revoke_dedicated_keystone_failure_still_removes_entry(denv, fail):
    _seed_revoke(denv)
    denv.set("http_fail", fail)
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 1
    assert "could not revoke credential ostack-agent-reader of user ostack-agent" in result.stderr
    assert "create-reader-credential: identity: cannot " in result.stderr
    assert len([c for c in denv.keystone()["creds"] if c["user_id"] == OLD_USER_ID]) == 1
    _assert_revoke_calls(denv)
    assert yaml.safe_load(denv.clouds.read_text(encoding="utf-8")) == {
        "clouds": {"other": OTHER_CLOUD}
    }
    _assert_revoke_output(denv, result)


def test_revoke_dedicated_connect_failure_static(denv):
    _seed_revoke(denv)
    denv.set("connect_fail")
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 1
    assert "unexpected error (RuntimeError)" in result.stderr
    assert "cannot connect" not in result.stderr
    assert denv.rest() == []
    assert yaml.safe_load(denv.clouds.read_text(encoding="utf-8")) == {
        "clouds": {"other": OTHER_CLOUD}
    }
    _assert_revoke_output(denv, result)


@pytest.mark.parametrize("dangling", [False, True])
def test_revoke_dedicated_writer_failure_still_deletes(denv, tmp_path, dangling):
    _seed_revoke(denv)
    denv.clouds.unlink()
    outside = tmp_path / "outside.yaml"
    content = yaml.safe_dump({"clouds": {"overcloud-reader": {"auth": {}}}})
    if not dangling:
        outside.write_text(content, encoding="utf-8")
    denv.clouds.symlink_to(outside)
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 1
    assert "symlink" in result.stderr
    assert "could not remove cloud overcloud-reader" in result.stderr
    assert len(_deletes(denv)) == 1
    assert denv.clouds.is_symlink()
    if not dangling:
        assert outside.read_text(encoding="utf-8") == content
    _assert_revoke_calls(denv)
    _assert_revoke_output(denv, result)


def test_revoke_dedicated_both_fail(denv, tmp_path):
    _seed_revoke(denv)
    denv.clouds.unlink()
    denv.clouds.symlink_to(tmp_path / "missing.yaml")
    result = denv.run("--revoke", "--dedicated-user", "no-such-project")
    assert result.returncode == 1
    assert "could not revoke credential" in result.stderr
    assert "could not remove cloud" in result.stderr
    _assert_revoke_output(denv, result)


def test_revoke_dedicated_untrusted_python3(denv):
    loose = denv.tmp / "loose"
    loose.mkdir()
    shutil.copy2(denv.bin / "python3", loose / "python3")
    loose.chmod(0o777)
    result = denv.run("--revoke", "--dedicated-user", PROJECT, env={"PATH": f"{loose}:{denv.path}"})
    assert result.returncode == 1
    assert "untrusted python3" in result.stderr
    assert denv.log() == []


def test_revoke_dedicated_requires_auth_url(denv):
    result = denv.run("--revoke", "--dedicated-user", PROJECT, drop=("OS_AUTH_URL",))
    assert result.returncode == 2
    assert denv.calls("python3") == []
    assert denv.calls("sudo") == []


def test_plain_revoke_unchanged_with_python3_present(denv):
    _seed_revoke(denv)
    result = denv.run("--revoke")
    assert result.returncode == 0, result.stderr
    assert denv.calls("python3") == []
    assert denv.openstack_actions() == ["list", "delete"]
    assert len([c for c in denv.keystone()["creds"] if c["user_id"] == OLD_USER_ID]) == 1


def test_hint_commands_are_accepted_by_the_parser(denv):
    # The hints name "--revoke --dedicated-user PROJECT": that command line is
    # parsed (it reaches the identity block) instead of a usage error.
    assert "run this script with --revoke --dedicated-user PROJECT" in RAW
    assert "run this script with %s" in RAW
    assert 'revoke_hint="--revoke --dedicated-user PROJECT"' in RAW
    result = denv.run("--revoke", "--dedicated-user", "PROJECT")
    assert result.returncode == 1, result.stderr
    assert denv.modes() == ["revoke"]
    assert "project not found" in result.stderr


def test_help_mentions_revoke_dedicated_user(denv):
    out = denv.run("--help").stdout
    assert "--revoke [--dedicated-user PROJECT]" in out
    assert "the user and its role assignments are not deleted" in out


def test_header_documents_revoke_dedicated_user():
    header = RAW.split("\nset +x\n", 1)[0]
    assert "--revoke [--dedicated-user PROJECT]" in header
    assert "role assignments are never deleted" in header


# --- options and python3 resolution -----------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["--dedicated-user"],
        ["--dedicated-user", ""],
        ["--dedicated-user=ostack-ro"],
        ["--dedicated-user", "MARKERX bad"],
        ["--dedicated-user", "MARKERX/x"],
        ["--dedicated-user", "MARKERX;id"],
        ["--dedicated-user", "MARKERX" + "x" * 58],
        ["--dedicated-user", "a", "--dedicated-user", "b"],
        ["--revoke", "--dedicated-user"],
        ["--revoke", "--dedicated-user", ""],
        ["--revoke", "--dedicated-user", "MARKERX bad"],
        ["--dedicated-user", "MARKERX;id", "--revoke"],
        ["--revoke", "--dedicated-user=MARKERX"],
        ["--revoke=yes", "--dedicated-user", "MARKERX"],
        ["--revoke", "--dedicated-user", "MARKERX", "--dedicated-user", "MARKERX"],
        ["--dedicated-user", "MARKERX", "--revoke", "--dedicated-user", "MARKERX"],
        ["--dedicated-user", "MARKERX", "--revoke", "--revoke"],
        ["--revoke", "--dedicated-user", "MARKERX", "--revoke"],
        ["--revoke", "--dedicated-user", "MARKERX", "--expires-in-days", "2"],
        ["--dedicated-user", "MARKERX", "--expires-in-days", "2", "--revoke"],
        ["--expires-in-days", "2", "--revoke", "--dedicated-user", "MARKERX"],
        ["--revoke", "--dedicated-user", "MARKERX", "--access-rules", "/srv/a.yaml"],
        ["--dedicated-user", "MARKERX", "--access-rules", "/srv/a.yaml", "--revoke"],
        ["--access-rules", "/srv/a.yaml", "--revoke", "--dedicated-user", "MARKERX"],
    ],
)
def test_bad_option_values_exit_2(denv, args):
    result = denv.run(*args)
    assert result.returncode == 2, result.stdout + result.stderr
    assert denv.log() == []
    assert "MARKERX" not in result.stdout + result.stderr


def test_revoke_with_dedicated_user_is_supported():
    assert "not supported yet" not in RAW


def test_python3_not_resolved_without_option(denv):
    loose = denv.tmp / "loose"
    loose.mkdir()
    shutil.copy2(denv.bin / "python3", loose / "python3")
    loose.chmod(0o777)
    result = denv.run(env={"PATH": f"{loose}:{denv.path}"})
    assert result.returncode == 0, result.stderr
    assert denv.calls("python3") == []
    assert denv.openstack_actions() == ["list", "create"]


def test_untrusted_python3_exit_1(denv):
    loose = denv.tmp / "loose"
    loose.mkdir()
    shutil.copy2(denv.bin / "python3", loose / "python3")
    loose.chmod(0o777)
    before = denv.files()
    result = denv.run("--dedicated-user", PROJECT, env={"PATH": f"{loose}:{denv.path}"})
    assert result.returncode == 1
    assert "untrusted python3" in result.stderr
    assert denv.log() == []
    assert denv.files() == before


def test_help_mentions_dedicated_user(denv):
    out = denv.run("--help").stdout
    assert "--dedicated-user PROJECT" in out
    assert "openstacksdk" in out


# --- identity block (static and direct) ----------------------------------------------


def _run_identity(*args):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-c", IDENTITY_CODE, *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["create"],
        ["create", "p", "u", "c", "reader", "d", "e"],
        ["create", "p", "u", "c", "reader", "d", "e", "r", "extra"],
        ["create", "p", "u", "c", "member", "d", "e", "r"],
        ["create", "p", "u", "c", "Admin", "d", "e", "r"],
        ["create", "p", "u", "c", "", "d", "e", "r"],
        ["delete", "p", "u"],
        ["delete", "p", "u", "c", "extra"],
        ["revoke", "p", "u"],
        ["revoke", "p", "u", "c", "extra"],
        ["write", "p", "u", "c"],
    ],
)
def test_identity_rejects_bad_arguments(args):
    result = _run_identity(*args)
    assert result.returncode == 1
    assert "bad arguments" in result.stderr


def test_identity_block_shape():
    assert RAW.count("<<'PYEOF'") == 1
    assert "IFS= read -r -d '' IDENTITY <<'PYEOF' || true" in SHELL
    assert "\nreadonly IDENTITY\n" in SHELL
    assert not re.search(r"\bIDENTITY=", SHELL)
    assert "secrets.token_urlsafe(PASSWORD_BYTES)" in IDENTITY_PART
    match = re.search(r"^PASSWORD_BYTES = (\d+)$", IDENTITY_PART, re.M)
    assert match and int(match.group(1)) >= 32
    assert "openstack.connect(load_yaml_config=False)" in IDENTITY_PART
    assert 'CLOUD_ENV_VARS = ("OS_CLOUD", "OS_CLOUD_NAME")' in IDENTITY_PART
    connect = IDENTITY_PART.split("def connect():", 1)[1].split("\ndef ", 1)[0]
    drop = "    for key in CLOUD_ENV_VARS:\n        os.environ.pop(key, None)\n"
    assert drop in connect
    assert connect.index(drop) < connect.index("openstack.connect(load_yaml_config=False)")
    assert '"unrestricted": False' in IDENTITY_PART
    assert "print(" not in IDENTITY_PART
    assert "--unrestricted" not in RAW
    # Library exception text is never printed (it could contain secrets).
    assert "str(exc)" in IDENTITY_PART  # only for the static Fail messages
    assert re.search(r"except Fail as exc:\n\s+die\(str\(exc\), ", IDENTITY_PART)
    assert IDENTITY_PART.count("str(exc)") == 1
    assert "type(exc).__name__" in IDENTITY_PART
    compile(IDENTITY_PART, "identity", "exec")


def test_exists_exit_status_only_from_the_existing_credential_path():
    tree = ast.parse(IDENTITY_PART)
    # EXIT_EXISTS = 3, assigned once and read once (in main).
    assigns = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "EXIT_EXISTS" for t in n.targets)
    ]
    assert len(assigns) == 1
    assert isinstance(assigns[0].value, ast.Constant) and assigns[0].value.value == 3
    loads = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Name) and n.id == "EXIT_EXISTS" and isinstance(n.ctx, ast.Load)
    ]
    assert len(loads) == 1
    # The literal 3 is used nowhere else as a status.
    threes = [n for n in ast.walk(tree) if isinstance(n, ast.Constant) and n.value == 3]
    assert threes == [assigns[0].value]
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    main = funcs["main"]
    assert any(n is loads[0] for n in ast.walk(main))
    # Exists is a Fail raised exactly once, in create(), before the first
    # Keystone write (role grant, password change, credential create).
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    assert [b.id for b in classes["Exists"].bases] == ["Fail"]
    raises = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Raise)
        and isinstance(n.exc, ast.Call)
        and isinstance(n.exc.func, ast.Name)
        and n.exc.func.id == "Exists"
    ]
    assert len(raises) == 1
    assert any(n is raises[0] for n in ast.walk(funcs["create"]))
    create_src = ast.get_source_segment(IDENTITY_PART, funcs["create"])
    raise_at = create_src.index("raise Exists(")
    for write in ('"put"', '"patch"', '"post"', "connect_as("):
        assert raise_at < create_src.index(write), write
    assert "already exists; remove it first with --revoke --dedicated-user" in create_src
    names = [n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "Exists"]
    assert len(names) == 2  # the raise and the exact type check in main
    # die() exits 1 unless told otherwise; only main passes a status.
    die = funcs["die"]
    assert [a.arg for a in die.args.args] == ["msg", "code"]
    assert [d.value for d in die.args.defaults] == [1]
    assert "sys.exit(code)" in ast.get_source_segment(IDENTITY_PART, die)
    for call in ast.walk(tree):
        if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "die":
            if len(call.args) > 1:
                assert any(n is call for n in ast.walk(main))
    assert "die(str(exc), EXIT_EXISTS if type(exc) is Exists else 1)" in IDENTITY_PART
    # Shell: status 3 is special only after the identity create, and still
    # exits 1 to the caller.
    assert SHELL.count('"${STATUSES[0]}" -eq 3') == 1
    assert (
        'if [ -n "$DEDICATED_PROJECT" ] && [ "${STATUSES[0]}" -eq 3 ]; then\n    exit 1\nfi\n'
        'if [ "${STATUSES[0]}" -ne 0 ]; then\n    unknown_state_hint "create failed"\n'
    ) in SHELL
    assert "exit 3" not in SHELL


def test_python3_only_with_identity_code():
    lines = [line.strip() for line in SHELL.splitlines()]
    uses = [line for line in lines if '"$PYTHON3"' in line and not line.startswith("check_trusted")]
    assert uses
    for line in uses:
        assert '"$PYTHON3" -I -c "$IDENTITY" ' in line, line
    assert "PYTHON3=$(resolve python3)" in lines
    assert 'check_trusted "$PYTHON3" python3' in lines
    assert "--password" not in SHELL
    assert "OS_PASSWORD" not in SHELL


def test_header_documents_dedicated_user():
    header = RAW.split("\nset +x\n", 1)[0]
    assert "--dedicated-user PROJECT" in header
    assert "other roles or groups" in header
    assert "random" in header
