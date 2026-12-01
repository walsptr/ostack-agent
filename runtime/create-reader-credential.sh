#!/bin/bash
# create-reader-credential.sh: create a short-lived, reader-only Keystone
# application credential for ostack-agent and store it in the agent's
# clouds.yaml, without the secret ever reaching the operator's terminal.
#
# Run by a human operator as the stack user on the director, after loading
# admin credentials, e.g.:
#     source ~/overcloudrc
#     runtime/create-reader-credential.sh [--expires-in-days N] [--access-rules FILE]
#     runtime/create-reader-credential.sh --revoke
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
#     ostack-agent (sudo -n -u ostack-agent). The writer replaces only the
#     overcloud-reader entry of ~ostack-agent/.config/openstack/clouds.yaml
#     (mode 600, atomic replace, symlinks refused); other entries are kept.
#     The secret is never stored in a shell variable, argv, env or file of
#     the operator, and never printed.
#   - when create succeeded but the writer failed, deletes the new credential
#     again; when create itself failed or the script was interrupted (INT,
#     TERM, HUP) nothing is deleted (its state is unknown) and a hint to check
#     "openstack application credential list" and run --revoke is printed
#   - prints only the credential name, the expiry (UTC) and the file path
#
# --revoke (same user, environment and prerequisite checks): deletes the
# credential ostack-agent-reader when it is listed, then removes the
# overcloud-reader entry from the agent's clouds.yaml (same writer rules, other
# entries kept, nothing written when there is nothing to remove). Both steps
# are tried even when one fails. Prints only the credential name and the file
# path; running it again is a no-op.
#
# Exit codes: 0 ok, 1 failed (missing prerequisite, credential already
# exists, access rules could not be validated, create, write, delete or remove
# failed, interrupted), 2 usage error (including an unusable or invalid
# --access-rules file), wrong user (root or ostack-agent) or OS_AUTH_URL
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
readonly STAT=/usr/bin/stat
readonly READLINK=/usr/bin/readlink
readonly AUTH_URL_RE='^https?://[^[:space:][:cntrl:]]+$'
readonly NAME_RE='^[A-Za-z0-9._-]{1,64}$'
readonly DAYS_RE='^[1-9][0-9]?$'
readonly MAX_RULES_BYTES=65536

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
    say "       create-reader-credential.sh --revoke | -h | --help"
    say "Run as the stack user after 'source ~/overcloudrc'. Creates the reader"
    say "application credential $CRED_NAME (expires in N days, $MIN_DAYS..$MAX_DAYS,"
    say "default $DEFAULT_DAYS) and writes cloud $CLOUD_NAME to the clouds.yaml of $AGENT_USER."
    say "--access-rules FILE: absolute path to a JSON/YAML list of GET-only access rules"
    say "(max 64 KiB, 100 rules, see access-rules.example.yaml); they only take effect"
    say "when [keystone_authtoken] service_type is set (README step 2, path (a))."
    say "--revoke deletes $CRED_NAME and removes cloud $CLOUD_NAME from that clouds.yaml."
    say "Exit codes: 0 ok, 1 failed, 2 usage error, wrong user or OS_AUTH_URL missing."
}

# --- arguments (values are never echoed back) -------------------------------
DAYS=""
ACCESS_RULES=""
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
        --revoke)
            if [ -n "$DAYS" ] || [ -n "$ACCESS_RULES" ] || [ "$MODE" != create ]; then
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
if [ -z "$DAYS" ]; then
    DAYS=$DEFAULT_DAYS
fi
readonly DAYS MODE ACCESS_RULES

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
    "$SUDO" -n -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$@"
}

if ! as_agent /usr/bin/test -d "$OS_CONFIG_DIR" || as_agent /usr/bin/test -L "$OS_CONFIG_DIR"; then
    fail 1 "$OS_CONFIG_DIR is missing, a symlink, or sudo -n -u $AGENT_USER is not allowed; run runtime/setup-runtime-user.sh first"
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
if [ "$MODE" = revoke ]; then
    failed=0
    if names=$("$OPENSTACK" application credential list -f value -c Name); then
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
readonly RULES_ARGS

# --- existing credential -----------------------------------------------------
names=$("$OPENSTACK" application credential list -f value -c Name) ||
    fail 1 "cannot list application credentials"
if has_credential "$names"; then
    fail 1 "credential $CRED_NAME already exists; remove it first with --revoke"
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
    printf 'create-reader-credential: %s; credential %s may exist: check %s and run this script with --revoke\n' \
        "$1" "$CRED_NAME" "'openstack application credential list'" >&2
}

on_signal() {
    trap - INT TERM HUP
    unknown_state_hint "interrupted"
    exit 1
}

# --- create: the JSON output (with the secret) goes only into the writer -----
set +e
trap on_signal INT TERM HUP
"$OPENSTACK" application credential create "$CRED_NAME" --role reader --expiration "$EXPIRES" --description "$CRED_DESCRIPTION" "${RULES_ARGS[@]}" -f json -c id -c secret \
    | "$SUDO" -n -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$AGENT_PYTHON" -I -c "$WRITER" write "$AGENT_HOME" "$CLOUD_NAME" "$AUTH_URL" "$REGION" "$INTERFACE"
STATUSES=("${PIPESTATUS[@]}")
set -e

if [ "${STATUSES[0]}" -ne 0 ]; then
    unknown_state_hint "create failed"
    exit 1
fi
if [ "${STATUSES[1]}" -ne 0 ]; then
    # create succeeded (this run made the credential), so deleting it is safe.
    printf 'create-reader-credential: write failed; deleting %s\n' "$CRED_NAME" >&2
    if "$OPENSTACK" application credential delete "$CRED_NAME" >/dev/null 2>/dev/null; then
        printf 'create-reader-credential: credential deleted\n' >&2
    else
        printf 'create-reader-credential: could not delete credential %s; run this script with --revoke\n' "$CRED_NAME" >&2
    fi
    exit 1
fi
trap - INT TERM HUP

say "credential: $CRED_NAME"
say "expires: $EXPIRES UTC"
say "clouds.yaml: $CLOUDS_FILE"
