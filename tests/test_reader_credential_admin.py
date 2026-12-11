"""Tests for ``create-reader-credential.sh --role admin --accept-admin-risk``.

The harness of ``test_reader_credential_dedicated`` is reused: fake
``openstack``, ``sudo``, ``getent``, ``id`` and ``python3`` first in PATH and
an in-memory Keystone behind a fake ``openstack`` package. The fake Keystone
refuses an application credential whose roles are not assigned to the user
on the token's project, like the real one.
"""

import datetime
import json
import re
import subprocess  # nosec B404 - test runs a local script with fixed argv

import pytest
import yaml

from tests.test_reader_credential_dedicated import (
    ADMIN_ID,
    ADMIN_PROJECT_ID,
    CRED_NAME,
    DOMAIN,
    IDENTITY_CODE,
    MEMBER_ID,
    NEW_USER_ID,
    OLD_USER_ID,
    OTHER_PROJECT_ID,
    PASSWORD_LEN,
    PROJECT,
    PROJECT_ID,
    READER_ID,
    USER,
    DedicatedEnv,
    _assert_no_password_leak,
    _assert_stopped,
    _assignment,
    _sdk_entry,
)
from tests.test_reader_credential_script import (
    AUTH_URL,
    BASH,
    CRED_ID,
    EXAMPLE_RULES,
    OTHER_CLOUD,
    RAW,
    _assert_no_secret_leak,
    _assert_revoke_output,
    _clouds_doc,
)

ADMIN = ("--role", "admin", "--accept-admin-risk", "--dedicated-user", PROJECT)
ADMIN_DESCRIPTION = "ostack-agent admin (read-only enforced by ostack-agent)"
ADMIN_USER_DESCRIPTION = "ostack-agent service user (admin, read-only enforced by ostack-agent)"
WARNING = [
    "create-reader-credential: WARNING: --role admin: credential ostack-agent-reader of "
    "Keystone user ostack-agent gets role admin on the project.",
    "create-reader-credential: WARNING: while it is valid, a shell as ostack-agent (or "
    "claude outside the runtime profile, or anything that reads its clouds.yaml) is a "
    "cloud admin; read-only is enforced only by ostack-agent, not by Keystone.",
    "create-reader-credential: WARNING: revoke it with --revoke --dedicated-user PROJECT; "
    "role admin of user ostack-agent stays until you remove it by hand (see README).",
]


@pytest.fixture
def denv(tmp_path):
    return DedicatedEnv(tmp_path)


def _all_cred_posts(env):
    return [
        e["json"]["application_credential"]
        for e in env.sdk()
        if len(e["argv"]) == 3
        and e["argv"][1] == "POST"
        and e["argv"][2].endswith("/application_credentials")
    ]


def _assert_never_unrestricted(env):
    posts = _all_cred_posts(env)
    assert posts
    for cred in posts:
        assert cred["unrestricted"] is False


def _assert_admin_success(env, result, user_id, days=1):
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 4
    assert lines[0] == f"credential: {CRED_NAME}"
    assert lines[1].startswith("expires: ") and lines[1].endswith(" UTC")
    assert lines[2] == f"clouds.yaml: {env.clouds}"
    assert lines[3] == "role: admin"
    expires = lines[1][len("expires: ") : -len(" UTC")]
    when = datetime.datetime.strptime(expires, "%Y-%m-%dT%H:%M:%S")
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    slack = datetime.timedelta(minutes=5)
    assert abs(when - (now + datetime.timedelta(days=days))) <= slack
    assert result.stderr.splitlines() == WARNING
    entry = yaml.safe_load(env.clouds.read_text(encoding="utf-8"))["clouds"]["overcloud-reader"]
    assert entry["auth"] == {
        "auth_url": AUTH_URL,
        "application_credential_id": CRED_ID,
        "application_credential_secret": env.secret,
    }
    assert env.calls("openstack") == []
    assert env.modes() == ["create"]
    post = _sdk_entry(env, "POST", f"/users/{user_id}/application_credentials")
    assert post["argv"][0] == "user"
    cred = post["json"]["application_credential"]
    assert cred["name"] == CRED_NAME
    assert cred["description"] == ADMIN_DESCRIPTION
    assert cred["expires_at"] == expires
    assert cred["roles"] == [{"id": ADMIN_ID}]
    assert cred["unrestricted"] is False
    _assert_never_unrestricted(env)
    patch = _sdk_entry(env, "PATCH", f"/users/{user_id}")
    assert patch["json"]["user"]["password"]["len"] == PASSWORD_LEN
    _assert_no_secret_leak(env, result)
    _assert_no_password_leak(env, result)
    return cred


# --- usage errors (before any command runs) ------------------------------------------


@pytest.mark.parametrize(
    "args,message",
    [
        (["--role"], "invalid --role (see --help)"),
        (["--role", "MARKERX"], "--role must be reader or admin"),
        (["--role", ""], "--role must be reader or admin"),
        (["--role", "Admin"], "--role must be reader or admin"),
        (["--role=admin"], "unknown argument (see --help)"),
        (["--role", "reader", "--role", "reader"], "invalid --role (see --help)"),
        ([*ADMIN, "--role", "admin"], "invalid --role (see --help)"),
        (["--role", "admin"], "--role admin needs --accept-admin-risk (see --help)"),
        (
            ["--role", "admin", "--dedicated-user", "MARKERX"],
            "--role admin needs --accept-admin-risk (see --help)",
        ),
        (
            ["--role", "admin", "--accept-admin-risk"],
            "--role admin needs --dedicated-user PROJECT (see --help)",
        ),
        (
            ["--accept-admin-risk", "--role", "admin", "--expires-in-days", "3"],
            "--role admin needs --dedicated-user PROJECT (see --help)",
        ),
        (["--accept-admin-risk"], "--accept-admin-risk needs --role admin (see --help)"),
        (
            ["--accept-admin-risk", "--dedicated-user", "MARKERX"],
            "--accept-admin-risk needs --role admin (see --help)",
        ),
        (
            ["--role", "reader", "--accept-admin-risk", "--dedicated-user", "MARKERX"],
            "--accept-admin-risk needs --role admin (see --help)",
        ),
        ([*ADMIN, "--accept-admin-risk"], "invalid --accept-admin-risk (see --help)"),
        (["--accept-admin-risk=yes", "--role", "admin"], "unknown argument (see --help)"),
        (
            [*ADMIN, "--expires-in-days", "8"],
            "--expires-in-days with --role admin must be from 1 to 7",
        ),
        (
            ["--expires-in-days", "30", *ADMIN],
            "--expires-in-days with --role admin must be from 1 to 7",
        ),
        ([*ADMIN, "--expires-in-days", "31"], "--expires-in-days must be a whole number"),
        ([*ADMIN, "--expires-in-days", "0"], "--expires-in-days must be a whole number"),
        (["--revoke", "--role", "admin"], "invalid --role (see --help)"),
        (["--revoke", "--role", "reader"], "invalid --role (see --help)"),
        (["--revoke", "--accept-admin-risk"], "invalid --accept-admin-risk (see --help)"),
        (["--role", "admin", "--revoke"], "--revoke takes no other option (see --help)"),
        (["--role", "reader", "--revoke"], "--revoke takes no other option (see --help)"),
        (["--accept-admin-risk", "--revoke"], "--revoke takes no other option (see --help)"),
        ([*ADMIN, "--revoke"], "--revoke takes no other option (see --help)"),
        (
            ["--revoke", "--dedicated-user", "MARKERX", "--role", "admin"],
            "invalid --role (see --help)",
        ),
    ],
)
def test_usage_errors_exit_2_without_echo(denv, args, message):
    # An empty PATH and no OS_AUTH_URL: the option checks come first anyway.
    result = denv.run(*args, env={"PATH": ""}, drop=("OS_AUTH_URL",))
    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stderr.startswith(f"create-reader-credential: {message}")
    assert len(result.stderr.splitlines()) == 1
    assert "PATH" not in result.stderr and "OS_AUTH_URL" not in result.stderr
    assert "MARKERX" not in result.stdout + result.stderr
    assert result.stdout == ""
    assert denv.log() == []
    assert not denv.clouds.exists()


def test_reader_role_explicit_is_the_default(denv):
    result = denv.run("--role", "reader", "--dedicated-user", PROJECT)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert len(result.stdout.splitlines()) == 3
    argv = denv.calls("python3")[0]
    assert argv[:8] == ["-I", "-c", IDENTITY_CODE, "create", PROJECT, USER, CRED_NAME, "reader"]
    assert argv[8] == "ostack-agent read-only"
    post = _sdk_entry(denv, "POST", f"/users/{NEW_USER_ID}/application_credentials")
    assert post["json"]["application_credential"]["roles"] == [{"id": READER_ID}]


def test_plain_role_reader_uses_operator_cli(denv):
    result = denv.run("--role", "reader")
    assert result.returncode == 0, result.stderr
    assert denv.calls("python3") == []
    assert denv.openstack_actions() == ["list", "create"]
    create = [a for a in denv.calls("openstack") if a[2:3] == ["create"]][0]
    assert create[create.index("--role") + 1] == "reader"


# --- success ---------------------------------------------------------------------


def test_admin_new_user(denv):
    result = denv.run(*ADMIN)
    cred = _assert_admin_success(denv, result, NEW_USER_ID)
    assert "access_rules" not in cred
    user = _sdk_entry(denv, "POST", "/users")["json"]["user"]
    assert user == {
        "name": USER,
        "domain_id": DOMAIN,
        "default_project_id": PROJECT_ID,
        "enabled": True,
        "description": ADMIN_USER_DESCRIPTION,
    }
    assert denv.writes() == [
        ("admin", "POST", "/users"),
        ("admin", "PUT", f"/projects/{PROJECT_ID}/users/{NEW_USER_ID}/roles/{ADMIN_ID}"),
        ("admin", "PATCH", f"/users/{NEW_USER_ID}"),
        ("user", "POST", f"/users/{NEW_USER_ID}/application_credentials"),
    ]
    assert denv.keystone()["assignments"] == [_assignment(role=ADMIN_ID, user=NEW_USER_ID)]
    # The admin role is looked up by name, globally.
    roles = [e for e in denv.sdk() if e["argv"][1:] == ["GET", "/roles"]]
    assert [e["params"] for e in roles] == [{"name": "reader"}, {"name": "admin"}]


def test_admin_identity_argv(denv):
    result = denv.run(*ADMIN, "--expires-in-days", "3", env={"OS_PASSWORD": "admin-pw"})
    cred = _assert_admin_success(denv, result, NEW_USER_ID, days=3)
    assert denv.calls("python3") == [
        [
            "-I",
            "-c",
            IDENTITY_CODE,
            "create",
            PROJECT,
            USER,
            CRED_NAME,
            "admin",
            ADMIN_DESCRIPTION,
            cred["expires_at"],
            "",
        ]
    ]
    for argv in denv.calls("sudo"):
        assert IDENTITY_CODE not in argv
        assert "admin-pw" not in json.dumps(argv)


@pytest.mark.parametrize("days", [1, 7])
def test_admin_expiry_range(denv, days):
    result = denv.run("--expires-in-days", str(days), *ADMIN)
    _assert_admin_success(denv, result, NEW_USER_ID, days=days)


def test_admin_options_in_any_order(denv):
    result = denv.run("--dedicated-user", PROJECT, "--accept-admin-risk", "--role", "admin")
    _assert_admin_success(denv, result, NEW_USER_ID)


def test_admin_reuse_reader_user_gets_admin(denv):
    denv.add_user(assignments=[_assignment()])
    result = denv.run(*ADMIN)
    _assert_admin_success(denv, result, OLD_USER_ID)
    assert denv.writes() == [
        ("admin", "PUT", f"/projects/{PROJECT_ID}/users/{OLD_USER_ID}/roles/{ADMIN_ID}"),
        ("admin", "PATCH", f"/users/{OLD_USER_ID}"),
        ("user", "POST", f"/users/{OLD_USER_ID}/application_credentials"),
    ]
    assert denv.keystone()["assignments"] == [_assignment(), _assignment(role=ADMIN_ID)]


@pytest.mark.parametrize(
    "assignments",
    [[_assignment(role=ADMIN_ID)], [_assignment(), _assignment(role=ADMIN_ID)]],
    ids=["admin", "reader-and-admin"],
)
def test_admin_reuse_admin_user(denv, assignments):
    denv.add_user(assignments=assignments)
    result = denv.run(*ADMIN)
    _assert_admin_success(denv, result, OLD_USER_ID)
    assert denv.writes() == [
        ("admin", "PATCH", f"/users/{OLD_USER_ID}"),
        ("user", "POST", f"/users/{OLD_USER_ID}/application_credentials"),
    ]
    assert denv.keystone()["assignments"] == assignments


def test_admin_access_rules_forwarded(denv):
    expected = json.loads(EXAMPLE_RULES.read_text(encoding="utf-8"))
    result = denv.run(*ADMIN, "--access-rules", str(EXAMPLE_RULES))
    cred = _assert_admin_success(denv, result, NEW_USER_ID)
    assert cred["access_rules"] == expected


def test_fake_keystone_refuses_ungranted_role(denv):
    """Negative control: without the admin grant the credential is refused."""
    assert RAW.count("    if not has_role:\n") == 1
    script = denv.tmp / "broken.sh"
    script.write_text(RAW.replace("    if not has_role:\n", "    if False:\n"), encoding="utf-8")
    full = {
        "PATH": denv.path,
        "FAKE_STATE": str(denv.state),
        "HOME": str(denv.tmp),
        "OS_AUTH_URL": AUTH_URL,
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(script), *ADMIN],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=full,
        cwd=str(denv.tmp),
    )
    assert result.returncode == 1
    assert "cannot create the application credential" in result.stderr
    assert not denv.clouds.exists()
    assert not [w for w in denv.writes() if w[1] == "PUT"]


# --- refusals (nothing written) -------------------------------------------------------


def _assert_admin_stopped(env, result, message):
    _assert_stopped(env, result, message)
    assert result.stderr.splitlines()[:3] == WARNING


@pytest.mark.parametrize(
    "assignments,groups",
    [
        ([_assignment(role=MEMBER_ID)], ()),
        ([_assignment(role=ADMIN_ID), _assignment(role=MEMBER_ID)], ()),
        ([_assignment(role=ADMIN_ID, project=OTHER_PROJECT_ID)], ()),
        ([_assignment(project=OTHER_PROJECT_ID)], ()),
        ([_assignment(), _assignment(role=ADMIN_ID, project=ADMIN_PROJECT_ID)], ()),
        (
            [
                {
                    "user": {"id": OLD_USER_ID},
                    "role": {"id": ADMIN_ID},
                    "scope": {"domain": {"id": DOMAIN}},
                }
            ],
            (),
        ),
        (
            [
                {
                    "user": {"id": OLD_USER_ID},
                    "role": {"id": ADMIN_ID},
                    "scope": {"system": {"all": True}},
                }
            ],
            (),
        ),
        (
            [
                _assignment(
                    role=ADMIN_ID,
                    scope={
                        "project": {"id": PROJECT_ID},
                        "OS-INHERIT:inherited_to": "projects",
                    },
                )
            ],
            (),
        ),
        ([_assignment(role=ADMIN_ID, group={"id": "g1"})], ()),
        ([], ({"id": "g1", "name": "admins"},)),
        ([_assignment(role=ADMIN_ID)], ({"id": "g1", "name": "readers"},)),
    ],
    ids=[
        "member-on-project",
        "admin-and-member",
        "admin-elsewhere",
        "reader-elsewhere",
        "reader-and-admin-on-admin-project",
        "domain-scope",
        "system-scope",
        "inherited",
        "group-assignment",
        "group-member",
        "admin-and-group",
    ],
)
def test_admin_reuse_refused(denv, assignments, groups):
    denv.add_user(assignments=assignments, groups=groups)
    before = denv.keystone()
    result = denv.run(*ADMIN)
    _assert_admin_stopped(denv, result, "user ostack-agent has other roles or groups")
    assert denv.keystone() == before


def test_reader_mode_refuses_user_with_admin(denv):
    """The reader path is unchanged: a user that holds admin is not reused."""
    denv.add_user(assignments=[_assignment(), _assignment(role=ADMIN_ID)])
    before = denv.keystone()
    result = denv.run("--dedicated-user", PROJECT)
    _assert_stopped(denv, result, "user ostack-agent has other roles or groups")
    assert "WARNING" not in result.stderr
    assert denv.keystone() == before


def test_admin_disabled_user_refused(denv):
    denv.add_user(enabled=False, assignments=[_assignment(role=ADMIN_ID)])
    result = denv.run(*ADMIN)
    _assert_admin_stopped(denv, result, "user ostack-agent is disabled")


def test_admin_role_missing(denv):
    ks = denv.keystone()
    ks["roles"] = [r for r in ks["roles"] if r["name"] != "admin"]
    ks["roles"].append({"id": "role-admin-dom", "name": "admin", "domain_id": DOMAIN})
    denv.save_keystone(ks)
    result = denv.run(*ADMIN)
    _assert_admin_stopped(denv, result, "role admin not found")


def test_admin_existing_credential_stops(denv):
    denv.add_user(assignments=[_assignment(role=ADMIN_ID)])
    ks = denv.keystone()
    ks["creds"].append({"id": "old-cred", "name": CRED_NAME, "user_id": OLD_USER_ID})
    denv.save_keystone(ks)
    before = denv.keystone()
    result = denv.run(*ADMIN)
    _assert_admin_stopped(denv, result, "--revoke --dedicated-user")
    assert denv.keystone() == before


def test_admin_grant_failure(denv):
    denv.add_user(assignments=[_assignment()])
    denv.set("http_fail", f"PUT /projects/{PROJECT_ID}/users/{OLD_USER_ID}/roles/{ADMIN_ID}")
    result = denv.run(*ADMIN)
    assert result.returncode == 1
    assert "create-reader-credential: identity: cannot grant role admin\n" in result.stderr
    assert "--revoke --dedicated-user PROJECT" in result.stderr
    assert not denv.clouds.exists()
    assert denv.keystone()["assignments"] == [_assignment()]


# --- cleanup and revoke -----------------------------------------------------------------


def test_admin_writer_failure_deletes_credential_keeps_role(denv, tmp_path):
    denv.clouds.symlink_to(tmp_path / "missing.yaml")
    result = denv.run(*ADMIN)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "credential deleted" in result.stderr
    assert denv.modes() == ["create", "delete"]
    assert denv.keystone()["creds"] == []
    assert denv.keystone()["assignments"] == [_assignment(role=ADMIN_ID, user=NEW_USER_ID)]
    _assert_never_unrestricted(denv)
    _assert_no_secret_leak(denv, result)
    _assert_no_password_leak(denv, result)


def test_revoke_after_admin_keeps_role_assignment(denv):
    _clouds_doc(denv, {"other": OTHER_CLOUD})
    created = denv.run(*ADMIN)
    assert created.returncode == 0, created.stderr
    ks = denv.keystone()
    assert len(ks["creds"]) == 1
    # A Keystone id unlike the one in clouds.yaml, so the revoke output check
    # can tell them apart (as in the dedicated revoke tests).
    ks["creds"][0]["id"] = "c" * 32
    denv.save_keystone(ks)
    (denv.state / "log").unlink()
    result = denv.run("--revoke", "--dedicated-user", PROJECT)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    _assert_revoke_output(denv, result)
    after = denv.keystone()
    assert after["creds"] == []
    assert after["assignments"] == ks["assignments"]
    assert after["users"] == ks["users"]
    assert yaml.safe_load(denv.clouds.read_text(encoding="utf-8")) == {
        "clouds": {"other": OTHER_CLOUD}
    }


# --- help, header and static shape -------------------------------------------------------


def test_help_documents_admin(denv):
    result = denv.run("--help")
    assert result.returncode == 0
    out = " ".join(result.stdout.split())
    assert "--role reader|admin" in out
    assert "--accept-admin-risk" in out
    assert "--role admin --accept-admin-risk --dedicated-user PROJECT" in out
    assert "N days, 1..7 (default 1)" in out
    assert "a shell as ostack-agent is a cloud admin" in out
    assert "remove its admin role by hand" in out
    assert denv.log() == []


def test_header_documents_admin():
    lines = RAW.split("\nset +x\n", 1)[0].splitlines()
    header = " ".join(" ".join(line.lstrip("#").strip() for line in lines).split())
    assert "--role admin --accept-admin-risk" in header
    assert "1..7 days (default 1)" in header
    assert "never unrestricted" in header
    assert "a shell as ostack-agent is a cloud admin" in header
    assert "never removed (not by --revoke)" in header


def test_admin_constants_and_names_unchanged():
    assert "\nreadonly CRED_NAME=ostack-agent-reader\n" in RAW
    assert "\nreadonly CLOUD_NAME=overcloud-reader\n" in RAW
    assert "\nreadonly ADMIN_MAX_DAYS=7\n" in RAW
    assert "\nreadonly ADMIN_DEFAULT_DAYS=1\n" in RAW
    assert f'\nreadonly ADMIN_CRED_DESCRIPTION="{ADMIN_DESCRIPTION}"\n' in RAW
    assert "--unrestricted" not in RAW
    assert RAW.count('"unrestricted": False') == 1
    assert not re.search(r'"unrestricted":\s*True', RAW)
    assert 'ROLES = ("reader", "admin")' in IDENTITY_CODE
    # No interactive prompt anywhere: consent is the flag.
    reads = re.findall(r"(?m)^[^#\n]*\bread\s.*$", RAW)
    assert len(reads) == 2
    assert all(line.startswith("IFS= read -r -d '' ") for line in reads), reads
    assert "/dev/tty" not in RAW
