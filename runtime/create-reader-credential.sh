#!/bin/bash
# create-reader-credential.sh: create a short-lived, reader-only Keystone
# application credential for ostack-agent and store it in the agent's
# clouds.yaml, without the secret ever reaching the operator's terminal.
#
# Run by a human operator as the stack user on the director, after loading
# admin credentials, e.g.:
#     source ~/overcloudrc
#     runtime/create-reader-credential.sh [--expires-in-days N]
# The agent never runs this script: it refuses to run as root or as the
# ostack-agent user, and the runtime profile denies openstack and sudo.
#
# What it does:
#   - checks that the ostack-agent user exists (home from passwd), that its
#     ~/.config/openstack is a real directory and ~/venv/bin/python exists
#     (both created by runtime/setup-runtime-user.sh)
#   - stops when a credential named ostack-agent-reader already exists
#   - runs "openstack application credential create ostack-agent-reader
#     --role reader --expiration <now + N days>" (N: 1..30, default 2) and
#     pipes its JSON output straight into a fixed Python writer that runs as
#     ostack-agent (sudo -n -u ostack-agent). The writer replaces only the
#     overcloud-reader entry of ~ostack-agent/.config/openstack/clouds.yaml
#     (mode 600, atomic replace, symlinks refused); other entries are kept.
#     The secret is never stored in a shell variable, argv, env or file of
#     the operator, and never printed.
#   - when create or the writer fails, deletes the new credential again
#   - prints only the credential name, the expiry (UTC) and the file path
#
# Exit codes: 0 ok, 1 failed (missing prerequisite, credential already
# exists, create or write failed), 2 usage error, wrong user (root or
# ostack-agent) or OS_AUTH_URL missing/invalid (forgot to source overcloudrc).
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
readonly AUTH_URL_RE='^https?://[^[:space:][:cntrl:]]+$'
readonly NAME_RE='^[A-Za-z0-9._-]{1,64}$'
readonly DAYS_RE='^[1-9][0-9]?$'

# Fixed writer code (quoted heredoc: no expansion, never built from input).
# It runs as ostack-agent with the agent venv interpreter and reads the
# create output (JSON with id and secret) from stdin.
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
TOKEN_RE = re.compile(r"[A-Za-z0-9_.~=+/-]{1,512}\Z")


def die(msg):
    sys.stderr.write("create-reader-credential: writer: " + msg + "\n")
    sys.exit(1)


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


def main():
    if len(sys.argv) != 6:
        die("bad arguments")
    home, cloud, auth_url, region, interface = sys.argv[1:]
    cred_id, secret = read_credential()
    euid = os.geteuid()
    cfg_dir = os.path.join(home, ".config", "openstack")
    try:
        st = os.lstat(cfg_dir)
    except OSError:
        die("config directory is missing")
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != euid:
        die("config directory is not a directory owned by the agent user")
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
    say "usage: create-reader-credential.sh [--expires-in-days N] [-h|--help]"
    say "Run as the stack user after 'source ~/overcloudrc'. Creates the reader"
    say "application credential $CRED_NAME (expires in N days, $MIN_DAYS..$MAX_DAYS,"
    say "default $DEFAULT_DAYS) and writes cloud $CLOUD_NAME to the clouds.yaml of $AGENT_USER."
}

# --- arguments (values are never echoed back) -------------------------------
DAYS=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --expires-in-days)
            if [ -n "$DAYS" ] || [ "$#" -lt 2 ]; then
                fail 2 "invalid --expires-in-days (see --help)"
            fi
            if [[ ! "$2" =~ $DAYS_RE ]] || [ "$2" -lt "$MIN_DAYS" ] || [ "$2" -gt "$MAX_DAYS" ]; then
                fail 2 "--expires-in-days must be a whole number from $MIN_DAYS to $MAX_DAYS"
            fi
            DAYS=$2
            shift 2
            ;;
        *)
            fail 2 "unknown argument (see --help)"
            ;;
    esac
done
if [ -z "$DAYS" ]; then
    DAYS=$DEFAULT_DAYS
fi
readonly DAYS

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

# Trusted commands: absolute regular executable, not writable by others,
# in a directory not writable by group/other.
check_trusted() {
    local path=$1
    if [[ "$path" != /* ]] || [ ! -f "$path" ] || [ ! -x "$path" ] ||
        ! not_group_other_writable "$path" ||
        ! not_group_other_writable "${path%/*}/"; then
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

# --- existing credential -----------------------------------------------------
names=$("$OPENSTACK" application credential list -f value -c Name) ||
    fail 1 "cannot list application credentials"
# Exact line match (no pattern matching on the names).
if [[ $'\n'"$names"$'\n' == *$'\n'"$CRED_NAME"$'\n'* ]]; then
    fail 1 "credential $CRED_NAME already exists; remove it with --revoke (coming soon) or 'openstack application credential delete $CRED_NAME'"
fi

EXPIRES=$("$DATE_CMD" -u -d "+$DAYS days" +%Y-%m-%dT%H:%M:%S) ||
    fail 1 "cannot compute the expiry date"
if [[ ! "$EXPIRES" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$ ]]; then
    fail 1 "cannot compute the expiry date"
fi
readonly EXPIRES

# --- create: the JSON output (with the secret) goes only into the writer -----
set +e
"$OPENSTACK" application credential create "$CRED_NAME" --role reader --expiration "$EXPIRES" --description "$CRED_DESCRIPTION" -f json -c id -c secret \
    | "$SUDO" -n -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$AGENT_PYTHON" -I -c "$WRITER" "$AGENT_HOME" "$CLOUD_NAME" "$AUTH_URL" "$REGION" "$INTERFACE"
STATUSES=("${PIPESTATUS[@]}")
set -e

if [ "${STATUSES[0]}" -ne 0 ] || [ "${STATUSES[1]}" -ne 0 ]; then
    printf 'create-reader-credential: create or write failed; deleting %s\n' "$CRED_NAME" >&2
    if "$OPENSTACK" application credential delete "$CRED_NAME" >/dev/null 2>/dev/null; then
        printf 'create-reader-credential: credential deleted\n' >&2
    else
        printf 'create-reader-credential: could not delete credential %s; delete it by hand\n' "$CRED_NAME" >&2
    fi
    exit 1
fi

say "credential: $CRED_NAME"
say "expires: $EXPIRES UTC"
say "clouds.yaml: $CLOUDS_FILE"
