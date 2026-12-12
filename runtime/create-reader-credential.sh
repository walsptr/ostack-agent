#!/bin/bash
# create-reader-credential.sh: create a short-lived, reader-only Keystone
# application credential for ostack-agent and store it in the agent's
# clouds.yaml, without the secret ever reaching the operator's terminal.
#
# Run by a human operator as the stack user on the director, after loading
# admin credentials, e.g.:
#     source ~/overcloudrc
#     runtime/create-reader-credential.sh [--expires-in-days N] [--access-rules FILE]
#         [--dedicated-user PROJECT]
#     runtime/create-reader-credential.sh --role admin --accept-admin-risk
#         --dedicated-user PROJECT [--expires-in-days N] [--access-rules FILE]
#     runtime/create-reader-credential.sh --revoke [--dedicated-user PROJECT]
# The agent never runs this script: it refuses to run as root or as the
# ostack-agent user, and the runtime profile denies openstack and sudo.
#
# What it does:
#   - checks that the ostack-agent user exists (home from passwd), that its
#     ~/.config/openstack is a real directory and ~/venv/bin/python exists
#     (both created by runtime/setup-runtime-user.sh)
#   - with --access-rules FILE (create only; FILE must be an absolute path to
#     a regular file, not a symlink, at most 64 KiB): validates FILE with a
#     fixed Python validator run as ostack-agent (content via stdin) before
#     any openstack call: a JSON (or YAML) list of 1..100 rules, each exactly
#     {service, method, path}, method "GET" only, service ^[a-z0-9-]{1,64}$,
#     path starting with "/" (printable ASCII, no spaces, no "**", at most 255
#     characters). The canonical JSON is passed as a string to "create
#     --access-rules" (not the file path, so the checked content is the
#     content used). Access rules only take effect when every API service sets
#     [keystone_authtoken] service_type (README step 2, path (a)); see
#     access-rules.example.yaml. The credential is never created unrestricted.
#   - stops when a credential named ostack-agent-reader already exists
#   - runs "openstack application credential create ostack-agent-reader
#     --role reader --expiration <now + N days>" (N: 1..30, default 2) and
#     pipes its JSON output straight into a fixed Python writer that runs as
#     ostack-agent (sudo -n /usr/sbin/runuser -u ostack-agent; a root-only
#     sudo rule such as the TripleO default for stack is enough). The writer
#     replaces only the overcloud-reader entry of
#     ~ostack-agent/.config/openstack/clouds.yaml
#     (mode 600, atomic replace, symlinks refused); other entries are kept.
#     The secret is never stored in a shell variable, argv, env or file of
#     the operator, and never printed.
#   - when create succeeded but the writer failed, deletes the new credential
#     again; when create itself failed or the script was interrupted (INT,
#     TERM, HUP) nothing is deleted (its state is unknown) and a hint to check
#     "openstack application credential list" and run --revoke is printed
#   - prints only the credential name, the expiry (UTC) and the file path
#
# --dedicated-user PROJECT (create or revoke; PROJECT is a project name or ID
# matching [A-Za-z0-9_.-]{1,64}): the credential belongs to a Keystone user
# ostack-agent instead of the operator. A fixed Python identity block runs as
# the operator with python3 from PATH (same trust checks as openstack) and the
# system openstacksdk, authenticated as admin from the operator's own OS_*
# auth variables (OS_CLOUD and OS_CLOUD_NAME, set by a standard overcloudrc,
# are dropped from its environment; clouds.yaml is never read). In one
# process it finds the project (missing or ambiguous: exit 1), finds user
# ostack-agent in the project's domain or creates it (enabled,
# default project PROJECT), refuses to reuse a user that has any role
# assignment other than reader on PROJECT (domain, system, inherited or other
# projects) or is in a group, stops when that user already has a credential
# ostack-agent-reader, grants reader on PROJECT when missing, sets a random
# password (secrets module, never printed, never in argv, env or a file, not
# kept after the process exits), authenticates as the user scoped to PROJECT
# and creates the credential (role reader, same expiry, description and
# access rules). Its JSON output goes straight into the same writer. When the
# producer (identity block or openstack) fails it reports the error itself and
# the writer, given no input at all, exits 1 without a message. When the
# writer fails, the identity block deletes that credential again as admin.
#
# --role reader|admin (create only; default reader, which is everything
# above). --role admin needs --accept-admin-risk and --dedicated-user PROJECT
# (else exit 2 before any command runs); the expiry is then 1..7 days
# (default 1). The identity block looks up role admin (global, exactly one),
# reuses user ostack-agent only when its assignments are direct reader and/or
# admin on PROJECT (nothing else, no groups), grants admin on PROJECT when
# missing and creates the credential with role admin, never unrestricted,
# description "ostack-agent admin (read-only enforced by ostack-agent)". The
# credential and cloud names stay the same. Before the create a fixed
# warning goes to stderr: while the credential is valid, a shell as
# ostack-agent is a cloud admin; read-only is only enforced by ostack-agent.
# The admin role assignment of the user is never removed (not by --revoke);
# remove it by hand (README). No prompt: --accept-admin-risk is the consent.
#
# --revoke (same user, environment and prerequisite checks): deletes the
# credential ostack-agent-reader when it is listed, then removes the
# overcloud-reader entry from the agent's clouds.yaml (same writer rules, other
# entries kept, nothing written when there is nothing to remove). Both steps
# are tried even when one fails. Prints only the credential name and the file
# path; running it again is a no-op.
#
# --revoke --dedicated-user PROJECT (options in any order): the same, but for
# the credential of Keystone user ostack-agent. The identity block (mode
# "revoke", admin auth from the operator's OS_* environment) finds the project
# (missing or ambiguous: exit 1) and user ostack-agent in its domain, and as
# admin deletes every credential of that user named exactly
# ostack-agent-reader. A missing user or credential is not an error. The
# operator's openstack CLI is not called, so a credential of the same name
# owned by the operator is kept (revoke it with plain --revoke). The Keystone
# user and its role assignments are never deleted. The clouds.yaml entry is
# removed even when the identity step fails.
#
# Exit codes: 0 ok, 1 failed (missing prerequisite, credential already
# exists, access rules could not be validated, project missing or ambiguous,
# user ostack-agent has other roles or groups, create, write, delete or remove
# failed, interrupted), 2 usage error (including an unusable or invalid
# --access-rules file, --role admin without --accept-admin-risk or
# --dedicated-user), wrong user (root or ostack-agent) or OS_AUTH_URL
# missing/invalid (forgot to source overcloudrc).
set +x
set -euo pipefail
umask 077
export LC_ALL=C
cd /

readonly AGENT_USER=ostack-agent
readonly CRED_NAME=ostack-agent-reader
readonly CLOUD_NAME=overcloud-reader
readonly MIN_DAYS=1
readonly MAX_DAYS=30
readonly DEFAULT_DAYS=2
readonly CRED_DESCRIPTION="ostack-agent read-only"
readonly ADMIN_MAX_DAYS=7
readonly ADMIN_DEFAULT_DAYS=1
readonly ADMIN_CRED_DESCRIPTION="ostack-agent admin (read-only enforced by ostack-agent)"
readonly STAT=/usr/bin/stat
readonly READLINK=/usr/bin/readlink
readonly AUTH_URL_RE='^https?://[^[:space:][:cntrl:]]+$'
readonly NAME_RE='^[A-Za-z0-9._-]{1,64}$'
readonly DAYS_RE='^[1-9][0-9]?$'
readonly MAX_RULES_BYTES=65536
readonly PROJECT_RE='^[A-Za-z0-9_.-]{1,64}$'

# Fixed writer code (quoted heredoc: no expansion, never built from input).
# It runs as ostack-agent with the agent venv interpreter. Mode "write" reads
# the create output (JSON with id and secret) from stdin and stores the cloud
# entry; mode "remove" removes the cloud entry and reads no stdin; mode
# "rules" validates access rules from stdin and writes canonical JSON to
# stdout (exit 2 when the rules are invalid).
IFS= read -r -d '' WRITER <<'EOF' || true
import json
import os
import re
import stat
import sys
import tempfile

import yaml

MAX_INPUT = 64 * 1024
MAX_FILE = 1024 * 1024
MAX_RULES = 100
MAX_PATH = 255
TOKEN_RE = re.compile(r"[A-Za-z0-9_.~=+/-]{1,512}\Z")
SERVICE_RE = re.compile(r"[a-z0-9-]{1,64}\Z")
RULE_KEYS = ("service", "method", "path")


def die(msg, code=1):
    sys.stderr.write("create-reader-credential: writer: " + msg + "\n")
    sys.exit(code)


def bad_rules(msg):
    die("access rules: " + msg, 2)


def valid_path(path):
    if not isinstance(path, str) or not path.startswith("/"):
        return False
    if len(path) > MAX_PATH or "**" in path:
        return False
    return all(0x21 <= ord(ch) <= 0x7E for ch in path)


def validate_rules():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        bad_rules("file is larger than 64 KiB")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        bad_rules("file is not valid UTF-8")
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        try:
            data = yaml.safe_load(text)
        except (yaml.YAMLError, ValueError, RecursionError):
            bad_rules("file is not valid JSON or YAML")
    if not isinstance(data, list):
        bad_rules("file must contain a list of rules")
    if not 1 <= len(data) <= MAX_RULES:
        bad_rules("the list must have 1 to 100 rules")
    rules = []
    for num, item in enumerate(data, 1):
        where = "rule " + str(num) + ": "
        if not isinstance(item, dict):
            bad_rules(where + "not an object")
        if set(item) != set(RULE_KEYS):
            bad_rules(where + "keys must be exactly service, method and path")
        service, method, path = (item[key] for key in RULE_KEYS)
        if method != "GET":
            bad_rules(where + "method must be GET")
        if not isinstance(service, str) or not SERVICE_RE.match(service):
            bad_rules(where + "service must match [a-z0-9-]{1,64}")
        if not valid_path(path):
            bad_rules(
                where + "path must start with /, be printable ASCII without spaces "
                "or **, at most 255 characters"
            )
        rules.append({"service": service, "method": method, "path": path})
    sys.stdout.write(json.dumps(rules, separators=(",", ":")) + "\n")


def read_credential():
    raw = sys.stdin.buffer.read(MAX_INPUT + 1)
    if not raw:
        # The producer upstream failed and already reported why: no message.
        sys.exit(1)
    if len(raw) > MAX_INPUT:
        die("credential output too large")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        die("credential output is not valid JSON")
    if not isinstance(data, dict):
        die("credential output is not a JSON object")
    values = []
    for key in ("id", "secret"):
        value = data.get(key)
        if not isinstance(value, str) or not TOKEN_RE.match(value):
            die("credential output has no valid " + key)
        values.append(value)
    return values


def load_existing(target, euid):
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return {}
    except OSError:
        die("cannot inspect clouds.yaml")
    if stat.S_ISLNK(st.st_mode):
        die("clouds.yaml is a symlink; refusing to write")
    if not stat.S_ISREG(st.st_mode):
        die("clouds.yaml is not a regular file")
    if st.st_uid != euid:
        die("clouds.yaml is not owned by the agent user")
    if st.st_size > MAX_FILE:
        die("clouds.yaml is too large")
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        die("cannot open clouds.yaml")
    with os.fdopen(fd, "rb") as fh:
        fst = os.fstat(fh.fileno())
        if (fst.st_dev, fst.st_ino) != (st.st_dev, st.st_ino):
            die("clouds.yaml changed while reading")
        content = fh.read(MAX_FILE + 1)
    if len(content) > MAX_FILE:
        die("clouds.yaml is too large")
    try:
        doc = yaml.safe_load(content)
    except yaml.YAMLError:
        die("clouds.yaml is not valid YAML")
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        die("clouds.yaml is not a mapping")
    return doc


def write_atomic(cfg_dir, target, doc):
    fd, tmp = tempfile.mkstemp(prefix=".clouds.yaml.", dir=cfg_dir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            yaml.safe_dump(doc, fh, default_flow_style=False, sort_keys=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def config_dir(home, euid):
    cfg_dir = os.path.join(home, ".config", "openstack")
    try:
        st = os.lstat(cfg_dir)
    except OSError:
        die("config directory is missing")
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != euid:
        die("config directory is not a directory owned by the agent user")
    return cfg_dir


def write_entry(home, cloud, auth_url, region, interface):
    cred_id, secret = read_credential()
    euid = os.geteuid()
    cfg_dir = config_dir(home, euid)
    target = os.path.join(cfg_dir, "clouds.yaml")
    doc = load_existing(target, euid)
    clouds = doc.get("clouds")
    if clouds is None:
        clouds = {}
        doc["clouds"] = clouds
    if not isinstance(clouds, dict):
        die("clouds in clouds.yaml is not a mapping")
    entry = {
        "auth_type": "v3applicationcredential",
        "auth": {
            "auth_url": auth_url,
            "application_credential_id": cred_id,
            "application_credential_secret": secret,
        },
    }
    if region:
        entry["region_name"] = region
    entry["interface"] = interface
    entry["identity_api_version"] = 3
    clouds[cloud] = entry
    try:
        write_atomic(cfg_dir, target, doc)
    except (OSError, yaml.YAMLError) as exc:
        die("cannot write clouds.yaml: " + type(exc).__name__)


def remove_entry(home, cloud):
    euid = os.geteuid()
    cfg_dir = config_dir(home, euid)
    target = os.path.join(cfg_dir, "clouds.yaml")
    doc = load_existing(target, euid)
    clouds = doc.get("clouds")
    if clouds is None:
        return
    if not isinstance(clouds, dict):
        die("clouds in clouds.yaml is not a mapping")
    if cloud not in clouds:
        return
    del clouds[cloud]
    try:
        write_atomic(cfg_dir, target, doc)
    except (OSError, yaml.YAMLError) as exc:
        die("cannot write clouds.yaml: " + type(exc).__name__)


def main():
    args = sys.argv[1:]
    if len(args) == 6 and args[0] == "write":
        write_entry(*args[1:])
    elif len(args) == 3 and args[0] == "remove":
        remove_entry(*args[1:])
    elif len(args) == 1 and args[0] == "rules":
        validate_rules()
    else:
        die("bad arguments")


main()
EOF
readonly WRITER

# Fixed identity code for --dedicated-user (quoted heredoc: no expansion,
# never built from input). It runs as the operator with python3 from PATH and
# the system openstacksdk; admin auth comes from the operator's OS_*
# environment. Mode "create" prints the new credential as JSON (id, secret)
# on stdout for the writer; mode "delete" deletes the named credential of the
# user as admin (cleanup after a failed write: missing user or credential is
# an error); mode "revoke" does the same for --revoke but is idempotent (a
# missing user or credential is not an error) and prints nothing.
# Diagnostics are static strings (no exception text).
IFS= read -r -d '' IDENTITY <<'PYEOF' || true
import json
import os
import re
import secrets
import sys

ROLES = ("reader", "admin")
USER_DESCRIPTIONS = {
    "reader": "ostack-agent read-only service user",
    "admin": "ostack-agent service user (admin, read-only enforced by ostack-agent)",
}
PASSWORD_BYTES = 48
HEX_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
SAFE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
OK_PUT = (200, 201, 204)
CLOUD_ENV_VARS = ("OS_CLOUD", "OS_CLOUD_NAME")


# Exit status of "credential already exists" only: nothing was created or
# changed yet, so the shell prints no unknown-state hint (it still exits 1).
EXIT_EXISTS = 3


class Fail(Exception):
    """Failure with a static message (never exception text from a library)."""


class Exists(Fail):
    """The credential already exists; raised before any Keystone write."""


def die(msg, code=1):
    sys.stderr.write("create-reader-credential: identity: " + msg + "\n")
    sys.exit(code)


def call(api, method, url, ok, what, **kwargs):
    resp = getattr(api, method)(url, raise_exc=False, **kwargs)
    if resp.status_code not in ok:
        raise Fail(what)
    return resp


def body(resp, key, what):
    data = resp.json()
    if not isinstance(data, dict) or key not in data:
        raise Fail(what)
    return data[key]


def safe_id(obj, what):
    value = obj.get("id") if isinstance(obj, dict) else None
    if not isinstance(value, str) or not SAFE_ID_RE.match(value):
        raise Fail(what)
    return value


def connect():
    try:
        import openstack
    except ImportError:
        raise Fail("openstacksdk is not available for python3") from None
    # Admin auth comes from the OS_* auth variables only. A standard
    # overcloudrc also sets OS_CLOUD; without clouds.yaml (never read here)
    # the sdk would fail looking that cloud up, so it is dropped first.
    for key in CLOUD_ENV_VARS:
        os.environ.pop(key, None)
    return openstack.connect(load_yaml_config=False)


def find_project(api, value):
    found = {}
    if HEX_ID_RE.match(value):
        resp = call(api, "get", "/projects/" + value, (200, 404), "cannot look up the project")
        if resp.status_code == 200:
            project = body(resp, "project", "cannot look up the project")
            found[safe_id(project, "unexpected project id")] = project
    resp = call(api, "get", "/projects", (200,), "cannot list projects", params={"name": value})
    for project in body(resp, "projects", "cannot list projects"):
        if isinstance(project, dict) and project.get("name") == value:
            found[safe_id(project, "unexpected project id")] = project
    if not found:
        raise Fail("project not found")
    if len(found) > 1:
        raise Fail("project name is ambiguous; use the project ID")
    project = next(iter(found.values()))
    domain = project.get("domain_id")
    if not isinstance(domain, str) or not SAFE_ID_RE.match(domain):
        raise Fail("unexpected project domain")
    return safe_id(project, "unexpected project id"), domain


def find_role(api, name):
    """ID of the global role called name (exactly one, no domain_id)."""
    resp = call(api, "get", "/roles", (200,), "cannot list roles", params={"name": name})
    roles = [
        role
        for role in body(resp, "roles", "cannot list roles")
        if isinstance(role, dict) and role.get("name") == name and not role.get("domain_id")
    ]
    if len(roles) != 1:
        raise Fail("role " + name + " not found")
    return safe_id(roles[0], "unexpected role id")


def find_user(api, name, domain):
    resp = call(
        api,
        "get",
        "/users",
        (200,),
        "cannot list users",
        params={"name": name, "domain_id": domain},
    )
    users = [
        user
        for user in body(resp, "users", "cannot list users")
        if isinstance(user, dict) and user.get("name") == name and user.get("domain_id") == domain
    ]
    if len(users) > 1:
        raise Fail("more than one user " + name + " in the project domain")
    return users[0] if users else None


def create_user(api, name, domain, project_id, role):
    user = {
        "name": name,
        "domain_id": domain,
        "default_project_id": project_id,
        "enabled": True,
        "description": USER_DESCRIPTIONS[role],
    }
    resp = call(api, "post", "/users", (201,), "cannot create user " + name, json={"user": user})
    return safe_id(body(resp, "user", "cannot create user " + name), "unexpected user id")


def check_reuse(api, user, name, project_id, role_id, allowed):
    """Return True when the user already has role_id on the project.

    Only direct assignments of a role in allowed (role IDs) on the project
    are accepted. Any other assignment (other role, other project, domain,
    system, inherited, via a group) or any group membership refuses the reuse.
    """
    user_id = safe_id(user, "unexpected user id")
    refused = "user " + name + " has other roles or groups"
    if user.get("enabled") is not True:
        raise Fail("user " + name + " is disabled")
    resp = call(
        api,
        "get",
        "/role_assignments",
        (200,),
        "cannot list role assignments",
        params={"user.id": user_id},
    )
    assignments = body(resp, "role_assignments", "cannot list role assignments")
    has_role = False
    for item in assignments:
        if not isinstance(item, dict) or "group" in item:
            raise Fail(refused)
        role = item.get("role")
        if not isinstance(role, dict) or role.get("id") not in allowed:
            raise Fail(refused)
        if item.get("scope") != {"project": {"id": project_id}}:
            raise Fail(refused)
        if role.get("id") == role_id:
            has_role = True
    resp = call(api, "get", "/users/" + user_id + "/groups", (200,), "cannot list groups")
    if body(resp, "groups", "cannot list groups"):
        raise Fail(refused)
    return has_role


def credentials_named(api, user_id, cred_name):
    resp = call(
        api,
        "get",
        "/users/" + user_id + "/application_credentials",
        (200,),
        "cannot list application credentials",
        params={"name": cred_name},
    )
    creds = body(resp, "application_credentials", "cannot list application credentials")
    return [c for c in creds if isinstance(c, dict) and c.get("name") == cred_name]


def create(project_value, name, cred_name, role, description, expires, rules_json):
    if role not in ROLES:
        raise Fail("bad arguments")
    rules = json.loads(rules_json) if rules_json else None
    if rules is not None and not isinstance(rules, list):
        raise Fail("access rules are not a list")
    conn = connect()
    api = conn.identity
    project_id, domain = find_project(api, project_value)
    # reader: only reader may already be assigned. admin: reader and/or admin
    # (a user created earlier in reader mode can be promoted).
    reader_id = find_role(api, "reader")
    role_id = reader_id if role == "reader" else find_role(api, role)
    allowed = (reader_id, role_id)
    user = find_user(api, name, domain)
    if user is None:
        user_id = create_user(api, name, domain, project_id, role)
        has_role = False
    else:
        user_id = safe_id(user, "unexpected user id")
        has_role = check_reuse(api, user, name, project_id, role_id, allowed)
    if credentials_named(api, user_id, cred_name):
        raise Exists(
            "credential "
            + cred_name
            + " of user "
            + name
            + " already exists; remove it first with --revoke --dedicated-user"
        )
    if not has_role:
        call(
            api,
            "put",
            "/projects/" + project_id + "/users/" + user_id + "/roles/" + role_id,
            OK_PUT,
            "cannot grant role " + role,
        )
    password = secrets.token_urlsafe(PASSWORD_BYTES)
    call(
        api,
        "patch",
        "/users/" + user_id,
        (200,),
        "cannot set the password of user " + name,
        json={"user": {"password": password}},
    )
    try:
        user_conn = conn.connect_as(
            user_id=user_id,
            user_domain_id=domain,
            password=password,
            project_id=project_id,
            project_domain_id=domain,
        )
    except Exception:
        raise Fail("cannot authenticate as user " + name) from None
    password = None
    cred = {
        "name": cred_name,
        "description": description,
        "expires_at": expires,
        "roles": [{"id": role_id}],
        "unrestricted": False,
    }
    if rules is not None:
        cred["access_rules"] = rules
    resp = call(
        user_conn.identity,
        "post",
        "/users/" + user_id + "/application_credentials",
        (201,),
        "cannot create the application credential",
        json={"application_credential": cred},
    )
    made = body(resp, "application_credential", "cannot create the application credential")
    out = {}
    for key in ("id", "secret"):
        value = made.get(key) if isinstance(made, dict) else None
        if not isinstance(value, str):
            raise Fail("unexpected application credential output")
        out[key] = value
    sys.stdout.write(json.dumps(out) + "\n")
    sys.stdout.flush()


def delete_credentials(project_value, name, cred_name, strict):
    """Delete every credential named cred_name of user name, as admin.

    strict: a missing user or credential is an error (cleanup after create);
    otherwise it is not (revoke, idempotent). Users and role assignments are
    never changed.
    """
    conn = connect()
    api = conn.identity
    _project_id, domain = find_project(api, project_value)
    user = find_user(api, name, domain)
    if user is None:
        if strict:
            raise Fail("user " + name + " not found")
        return
    user_id = safe_id(user, "unexpected user id")
    creds = credentials_named(api, user_id, cred_name)
    if not creds and strict:
        raise Fail("credential " + cred_name + " not found")
    for cred in creds:
        cred_id = safe_id(cred, "unexpected application credential id")
        call(
            api,
            "delete",
            "/users/" + user_id + "/application_credentials/" + cred_id,
            (204,),
            "cannot delete credential " + cred_name,
        )


def main():
    args = sys.argv[1:]
    try:
        if len(args) == 8 and args[0] == "create" and args[4] in ROLES:
            create(*args[1:])
        elif len(args) == 4 and args[0] == "delete":
            delete_credentials(*args[1:], strict=True)
        elif len(args) == 4 and args[0] == "revoke":
            delete_credentials(*args[1:], strict=False)
        else:
            die("bad arguments")
    except Fail as exc:
        die(str(exc), EXIT_EXISTS if type(exc) is Exists else 1)
    except Exception as exc:
        die("unexpected error (" + type(exc).__name__ + ")")


main()
PYEOF
readonly IDENTITY

say() {
    printf '%s\n' "$*"
}

fail() {
    local code=$1
    shift
    printf 'create-reader-credential: %s\n' "$*" >&2
    exit "$code"
}

usage() {
    say "usage: create-reader-credential.sh [--expires-in-days N] [--access-rules FILE]"
    say "                                   [--dedicated-user PROJECT]"
    say "       create-reader-credential.sh --role admin --accept-admin-risk --dedicated-user PROJECT"
    say "                                   [--expires-in-days N] [--access-rules FILE]"
    say "       create-reader-credential.sh --revoke [--dedicated-user PROJECT] | -h | --help"
    say "Run as the stack user after 'source ~/overcloudrc'. Creates the reader"
    say "application credential $CRED_NAME (expires in N days, $MIN_DAYS..$MAX_DAYS,"
    say "default $DEFAULT_DAYS) and writes cloud $CLOUD_NAME to the clouds.yaml of $AGENT_USER."
    say "--access-rules FILE: absolute path to a JSON/YAML list of GET-only access rules"
    say "(max 64 KiB, 100 rules, see access-rules.example.yaml); they only take effect"
    say "when [keystone_authtoken] service_type is set (README step 2, path (a))."
    say "--dedicated-user PROJECT: create the credential as Keystone user $AGENT_USER"
    say "(created or reused; only role reader on PROJECT, no other roles or groups)"
    say "with a random password that is never shown or kept; needs python3 with openstacksdk."
    say "--role reader|admin: role of the credential (default reader). --role admin needs"
    say "--accept-admin-risk and --dedicated-user PROJECT; it grants role admin on PROJECT"
    say "to Keystone user $AGENT_USER (reuse: only reader/admin on PROJECT) and expires in"
    say "N days, $MIN_DAYS..$ADMIN_MAX_DAYS (default $ADMIN_DEFAULT_DAYS). Read-only is then enforced only by"
    say "ostack-agent: while it is valid, a shell as $AGENT_USER is a cloud admin."
    say "--accept-admin-risk: consent to that risk (only with --role admin; no prompt)."
    say "--revoke deletes $CRED_NAME and removes cloud $CLOUD_NAME from that clouds.yaml."
    say "--revoke --dedicated-user PROJECT deletes $CRED_NAME of Keystone user $AGENT_USER"
    say "instead (not the operator's); the user and its role assignments are not deleted"
    say "(after --role admin, remove its admin role by hand, see README)."
    say "Exit codes: 0 ok, 1 failed, 2 usage error, wrong user or OS_AUTH_URL missing."
}

# --- arguments (values are never echoed back) -------------------------------
DAYS=""
ACCESS_RULES=""
DEDICATED_PROJECT=""
ROLE=""
ACCEPT_ADMIN_RISK=""
MODE=create
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --expires-in-days)
            if [ -n "$DAYS" ] || [ "$MODE" != create ] || [ "$#" -lt 2 ]; then
                fail 2 "invalid --expires-in-days (see --help)"
            fi
            if [[ ! "$2" =~ $DAYS_RE ]] || [ "$2" -lt "$MIN_DAYS" ] || [ "$2" -gt "$MAX_DAYS" ]; then
                fail 2 "--expires-in-days must be a whole number from $MIN_DAYS to $MAX_DAYS"
            fi
            DAYS=$2
            shift 2
            ;;
        --access-rules)
            if [ -n "$ACCESS_RULES" ] || [ "$MODE" != create ] || [ "$#" -lt 2 ]; then
                fail 2 "invalid --access-rules (see --help)"
            fi
            # The script runs from / (cd above), so only absolute paths work.
            # The message is static on purpose (the value is never echoed).
            if [[ "$2" != /* ]]; then
                # shellcheck disable=SC2016
                fail 2 '--access-rules needs an absolute path, e.g. "$PWD/<file>"'
            fi
            ACCESS_RULES=$2
            shift 2
            ;;
        --dedicated-user)
            if [ -n "$DEDICATED_PROJECT" ] || [ "$#" -lt 2 ]; then
                fail 2 "invalid --dedicated-user (see --help)"
            fi
            if [[ ! "$2" =~ $PROJECT_RE ]]; then
                fail 2 "--dedicated-user needs a project name or ID matching [A-Za-z0-9_.-]{1,64}"
            fi
            DEDICATED_PROJECT=$2
            shift 2
            ;;
        --role)
            if [ -n "$ROLE" ] || [ "$MODE" != create ] || [ "$#" -lt 2 ]; then
                fail 2 "invalid --role (see --help)"
            fi
            case "$2" in
                reader | admin) ROLE=$2 ;;
                *) fail 2 "--role must be reader or admin" ;;
            esac
            shift 2
            ;;
        --accept-admin-risk)
            if [ -n "$ACCEPT_ADMIN_RISK" ] || [ "$MODE" != create ]; then
                fail 2 "invalid --accept-admin-risk (see --help)"
            fi
            ACCEPT_ADMIN_RISK=1
            shift
            ;;
        --revoke)
            if [ -n "$DAYS" ] || [ -n "$ACCESS_RULES" ] || [ -n "$ROLE" ] ||
                [ -n "$ACCEPT_ADMIN_RISK" ] || [ "$MODE" != create ]; then
                fail 2 "--revoke takes no other option (see --help)"
            fi
            MODE=revoke
            shift
            ;;
        *)
            fail 2 "unknown argument (see --help)"
            ;;
    esac
done
# --role admin: explicit consent, dedicated user only, short expiry. Checked
# before anything else runs (no command, no PATH or environment checks).
if [ -z "$ROLE" ]; then
    ROLE=reader
fi
DESCRIPTION=$CRED_DESCRIPTION
if [ "$ROLE" = admin ]; then
    if [ -z "$ACCEPT_ADMIN_RISK" ]; then
        fail 2 "--role admin needs --accept-admin-risk (see --help)"
    fi
    if [ -z "$DEDICATED_PROJECT" ]; then
        fail 2 "--role admin needs --dedicated-user PROJECT (see --help)"
    fi
    if [ -n "$DAYS" ] && [ "$DAYS" -gt "$ADMIN_MAX_DAYS" ]; then
        fail 2 "--expires-in-days with --role admin must be from $MIN_DAYS to $ADMIN_MAX_DAYS"
    fi
    if [ -z "$DAYS" ]; then
        DAYS=$ADMIN_DEFAULT_DAYS
    fi
    DESCRIPTION=$ADMIN_CRED_DESCRIPTION
elif [ -n "$ACCEPT_ADMIN_RISK" ]; then
    fail 2 "--accept-admin-risk needs --role admin (see --help)"
fi
if [ -z "$DAYS" ]; then
    DAYS=$DEFAULT_DAYS
fi
readonly DAYS MODE ACCESS_RULES DEDICATED_PROJECT ROLE ACCEPT_ADMIN_RISK DESCRIPTION

# --- access rules file: local checks before anything else (path not echoed) --
if [ -n "$ACCESS_RULES" ]; then
    if [ -L "$ACCESS_RULES" ]; then
        fail 2 "--access-rules file must not be a symlink"
    fi
    if [ ! -f "$ACCESS_RULES" ] || [ ! -r "$ACCESS_RULES" ]; then
        fail 2 "--access-rules file is missing, not a regular file or not readable"
    fi
    rules_size=$("$STAT" -c %s -- "$ACCESS_RULES" 2>/dev/null) || rules_size=""
    if [[ ! "$rules_size" =~ ^[0-9]+$ ]] || [ "$rules_size" -gt "$MAX_RULES_BYTES" ]; then
        fail 2 "--access-rules file is larger than 64 KiB or its size is unknown"
    fi
fi

if [ "$EUID" -eq 0 ]; then
    fail 2 "must not be run as root; run it as the stack user"
fi

# --- command resolution from the operator's PATH -----------------------------
SEARCH_PATH=${PATH:-}
if [ -z "$SEARCH_PATH" ]; then
    fail 2 "PATH is empty"
fi
PATH_DIRS=()
rest=$SEARCH_PATH
while :; do
    entry=${rest%%:*}
    if [[ "$entry" != /* ]]; then
        fail 2 "PATH contains an empty or relative entry; fix PATH first"
    fi
    PATH_DIRS+=("$entry")
    if [[ "$rest" != *:* ]]; then
        break
    fi
    rest=${rest#*:}
done
readonly PATH_DIRS

# Print the first executable regular file named $1 in PATH.
resolve() {
    local dir
    for dir in "${PATH_DIRS[@]}"; do
        if [ -f "$dir/$1" ] && [ -x "$dir/$1" ]; then
            printf '%s\n' "$dir/$1"
            return 0
        fi
    done
    fail 1 "command not found in PATH: $1"
}

# True when the octal mode of $1 has no group/other write bit.
not_group_other_writable() {
    local mode
    mode=$("$STAT" -L -c %a -- "$1") || return 1
    [[ "$mode" =~ ^[0-7]+$ ]] || return 1
    ((!(8#$mode & 8#022)))
}

# Trusted commands: absolute regular executable in a PATH directory not
# writable by group/other; symlinks are resolved (fixed readlink path) and the
# resolved file and its directory must not be writable by group/other either.
check_trusted() {
    local path=$1 real
    real=$("$READLINK" -f -- "$path") || real=""
    if [[ "$path" != /* ]] || [ ! -f "$path" ] || [ ! -x "$path" ] ||
        ! not_group_other_writable "${path%/*}/" ||
        [[ "$real" != /* ]] || [ ! -f "$real" ] || [ ! -x "$real" ] ||
        ! not_group_other_writable "$real" ||
        ! not_group_other_writable "${real%/*}/"; then
        fail 1 "untrusted $2 command (directory or file writable by group/other); fix PATH"
    fi
}

OPENSTACK=$(resolve openstack)
SUDO=$(resolve sudo)
GETENT=$(resolve getent)
ID_CMD=$(resolve id)
DATE_CMD=$(resolve date)
readonly OPENSTACK SUDO GETENT ID_CMD DATE_CMD
check_trusted "$OPENSTACK" openstack
check_trusted "$SUDO" sudo
# python3 runs the identity block (--dedicated-user only).
PYTHON3=""
if [ -n "$DEDICATED_PROJECT" ]; then
    PYTHON3=$(resolve python3)
    check_trusted "$PYTHON3" python3
fi
readonly PYTHON3

# --- (a) user checks ---------------------------------------------------------
uid=$("$ID_CMD" -u) || fail 1 "cannot determine the current user"
uname=$("$ID_CMD" -un) || fail 1 "cannot determine the current user"
if [ "$uid" = 0 ]; then
    fail 2 "must not be run as root; run it as the stack user"
fi
if [ "$uname" = "$AGENT_USER" ]; then
    fail 2 "must not be run as $AGENT_USER; run it as the stack user"
fi

# --- (b) OpenStack environment -----------------------------------------------
AUTH_URL=${OS_AUTH_URL:-}
if [ -z "$AUTH_URL" ] || [ "${#AUTH_URL}" -gt 512 ] || [[ ! "$AUTH_URL" =~ $AUTH_URL_RE ]]; then
    fail 2 "OS_AUTH_URL is missing or invalid; run 'source ~/overcloudrc' first"
fi
readonly AUTH_URL
REGION=${OS_REGION_NAME:-}
if [ -n "$REGION" ] && [[ ! "$REGION" =~ $NAME_RE ]]; then
    fail 2 "OS_REGION_NAME is invalid"
fi
readonly REGION
INTERFACE=${OS_INTERFACE:-public}
case "$INTERFACE" in
    public | internal | admin) ;;
    *) fail 2 "OS_INTERFACE must be public, internal or admin" ;;
esac
readonly INTERFACE

# --- (c) agent user and home from passwd -------------------------------------
pwline=$("$GETENT" passwd "$AGENT_USER") || fail 1 "user $AGENT_USER does not exist; run runtime/setup-runtime-user.sh first"
# name:password:uid:gid:gecos:home:shell (exactly seven fields, one line)
if [[ ! "$pwline" =~ ^([^:]*):[^:]*:[^:]*:[^:]*:[^:]*:([^:]*):[^:]*$ ]]; then
    fail 1 "unexpected passwd entry for $AGENT_USER"
fi
pw_name=${BASH_REMATCH[1]}
pw_home=${BASH_REMATCH[2]}
if [ "$pw_name" != "$AGENT_USER" ] || [[ "$pw_home" != /* ]] || [ "$pw_home" = / ] ||
    [[ "$pw_home" =~ [[:cntrl:]] ]]; then
    fail 1 "unexpected passwd entry for $AGENT_USER"
fi
readonly AGENT_HOME=$pw_home
readonly OS_CONFIG_DIR="$AGENT_HOME/.config/openstack"
readonly CLOUDS_FILE="$OS_CONFIG_DIR/clouds.yaml"
readonly AGENT_PYTHON="$AGENT_HOME/venv/bin/python"

# --- (d) prerequisites, checked as the agent user ----------------------------
as_agent() {
    "$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$@"
}

if ! as_agent /usr/bin/test -d "$OS_CONFIG_DIR" || as_agent /usr/bin/test -L "$OS_CONFIG_DIR"; then
    fail 1 "$OS_CONFIG_DIR is missing, a symlink, or 'sudo -n /usr/sbin/runuser -u $AGENT_USER' is not allowed; run runtime/setup-runtime-user.sh first"
fi
if ! as_agent /usr/bin/test -x "$AGENT_PYTHON"; then
    fail 1 "$AGENT_PYTHON is missing; run runtime/setup-runtime-user.sh first"
fi

# True when the list of names in $1 has a line that is exactly CRED_NAME
# (no pattern matching on the names).
has_credential() {
    [[ $'\n'"$1"$'\n' == *$'\n'"$CRED_NAME"$'\n'* ]]
}

# --- revoke: delete the credential, then remove the cloud entry --------------
# With --dedicated-user only the identity block deletes (credentials of user
# AGENT_USER); the operator's openstack CLI is not called.
if [ "$MODE" = revoke ]; then
    failed=0
    if [ -n "$DEDICATED_PROJECT" ]; then
        if ! "$PYTHON3" -I -c "$IDENTITY" revoke "$DEDICATED_PROJECT" "$AGENT_USER" "$CRED_NAME" >/dev/null; then
            printf 'create-reader-credential: could not revoke credential %s of user %s\n' "$CRED_NAME" "$AGENT_USER" >&2
            failed=1
        fi
    elif names=$("$OPENSTACK" application credential list -f value -c Name); then
        if has_credential "$names" &&
            ! "$OPENSTACK" application credential delete "$CRED_NAME" >/dev/null 2>/dev/null; then
            printf 'create-reader-credential: could not delete credential %s\n' "$CRED_NAME" >&2
            failed=1
        fi
    else
        printf 'create-reader-credential: cannot list application credentials\n' >&2
        failed=1
    fi
    if ! as_agent "$AGENT_PYTHON" -I -c "$WRITER" remove "$AGENT_HOME" "$CLOUD_NAME"; then
        printf 'create-reader-credential: could not remove cloud %s from %s\n' "$CLOUD_NAME" "$CLOUDS_FILE" >&2
        failed=1
    fi
    say "credential: $CRED_NAME"
    say "clouds.yaml: $CLOUDS_FILE"
    exit "$failed"
fi

# --- access rules: content validated as the agent user, before any openstack
# call. Only the canonical JSON printed by the validator reaches openstack.
RULES_ARGS=()
RULES_JSON=""
if [ -n "$ACCESS_RULES" ]; then
    rules_rc=0
    RULES_JSON=$(as_agent "$AGENT_PYTHON" -I -c "$WRITER" rules <"$ACCESS_RULES") || rules_rc=$?
    if [ "$rules_rc" -eq 2 ]; then
        fail 2 "--access-rules file is invalid"
    fi
    if [ "$rules_rc" -ne 0 ] || [[ "$RULES_JSON" != \[*\] ]] || [[ "$RULES_JSON" == *$'\n'* ]]; then
        fail 1 "cannot validate the --access-rules file"
    fi
    RULES_ARGS=(--access-rules "$RULES_JSON")
fi
readonly RULES_ARGS RULES_JSON

# --- existing credential (the identity block checks it for --dedicated-user) -
if [ -z "$DEDICATED_PROJECT" ]; then
    names=$("$OPENSTACK" application credential list -f value -c Name) ||
        fail 1 "cannot list application credentials"
    if has_credential "$names"; then
        fail 1 "credential $CRED_NAME already exists; remove it first with --revoke"
    fi
fi

EXPIRES=$("$DATE_CMD" -u -d "+$DAYS days" +%Y-%m-%dT%H:%M:%S) ||
    fail 1 "cannot compute the expiry date"
if [[ ! "$EXPIRES" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$ ]]; then
    fail 1 "cannot compute the expiry date"
fi
readonly EXPIRES

# Static hint for when the state of the credential is unknown (create failed
# or the script was interrupted): nothing is deleted by name then.
unknown_state_hint() {
    if [ -n "$DEDICATED_PROJECT" ]; then
        printf 'create-reader-credential: %s; credential %s of user %s may exist: check %s and run this script with --revoke --dedicated-user PROJECT\n' \
            "$1" "$CRED_NAME" "$AGENT_USER" "'openstack application credential list --user $AGENT_USER'" >&2
    else
        printf 'create-reader-credential: %s; credential %s may exist: check %s and run this script with --revoke\n' \
            "$1" "$CRED_NAME" "'openstack application credential list'" >&2
    fi
}

# Fixed warning printed right before an admin credential is created.
admin_warning() {
    printf 'create-reader-credential: WARNING: --role admin: credential %s of Keystone user %s gets role admin on the project.\n' \
        "$CRED_NAME" "$AGENT_USER" >&2
    printf 'create-reader-credential: WARNING: while it is valid, a shell as %s (or claude outside the runtime profile, or anything that reads its clouds.yaml) is a cloud admin; read-only is enforced only by ostack-agent, not by Keystone.\n' \
        "$AGENT_USER" >&2
    printf 'create-reader-credential: WARNING: revoke it with --revoke --dedicated-user PROJECT; role admin of user %s stays until you remove it by hand (see README).\n' \
        "$AGENT_USER" >&2
}

on_signal() {
    trap - INT TERM HUP
    unknown_state_hint "interrupted"
    exit 1
}

# --- create: the JSON output (with the secret) goes only into the writer -----
if [ "$ROLE" = admin ]; then
    admin_warning
fi
set +e
trap on_signal INT TERM HUP
if [ -n "$DEDICATED_PROJECT" ]; then
    "$PYTHON3" -I -c "$IDENTITY" create "$DEDICATED_PROJECT" "$AGENT_USER" "$CRED_NAME" "$ROLE" "$DESCRIPTION" "$EXPIRES" "$RULES_JSON" \
        | "$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$AGENT_PYTHON" -I -c "$WRITER" write "$AGENT_HOME" "$CLOUD_NAME" "$AUTH_URL" "$REGION" "$INTERFACE"
    STATUSES=("${PIPESTATUS[@]}")
else
    "$OPENSTACK" application credential create "$CRED_NAME" --role reader --expiration "$EXPIRES" --description "$CRED_DESCRIPTION" "${RULES_ARGS[@]}" -f json -c id -c secret \
        | "$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$AGENT_PYTHON" -I -c "$WRITER" write "$AGENT_HOME" "$CLOUD_NAME" "$AUTH_URL" "$REGION" "$INTERFACE"
    STATUSES=("${PIPESTATUS[@]}")
fi
set -e

# Exit status 3 of the identity block means only "credential already exists":
# its one error line is printed and nothing was created or changed. Any other
# non-zero status (or a signal) leaves the state unknown.
if [ -n "$DEDICATED_PROJECT" ] && [ "${STATUSES[0]}" -eq 3 ]; then
    exit 1
fi
if [ "${STATUSES[0]}" -ne 0 ]; then
    unknown_state_hint "create failed"
    exit 1
fi
if [ "${STATUSES[1]}" -ne 0 ]; then
    # create succeeded (this run made the credential), so deleting it is safe.
    printf 'create-reader-credential: write failed; deleting %s\n' "$CRED_NAME" >&2
    revoke_hint="--revoke"
    if [ -n "$DEDICATED_PROJECT" ]; then
        delete_cmd=("$PYTHON3" -I -c "$IDENTITY" delete "$DEDICATED_PROJECT" "$AGENT_USER" "$CRED_NAME")
        revoke_hint="--revoke --dedicated-user PROJECT"
    else
        delete_cmd=("$OPENSTACK" application credential delete "$CRED_NAME")
    fi
    if "${delete_cmd[@]}" >/dev/null 2>/dev/null; then
        printf 'create-reader-credential: credential deleted\n' >&2
    else
        printf 'create-reader-credential: could not delete credential %s; run this script with %s\n' "$CRED_NAME" "$revoke_hint" >&2
    fi
    exit 1
fi
trap - INT TERM HUP

say "credential: $CRED_NAME"
say "expires: $EXPIRES UTC"
say "clouds.yaml: $CLOUDS_FILE"
if [ "$ROLE" = admin ]; then
    say "role: admin"
fi
