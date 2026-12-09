#!/bin/bash
# install.sh: install ostack-agent on the director in one run, by calling the
# runtime scripts next to it in a fixed order.
#
# Run by a human operator as the stack user on the director, e.g.:
#     source ~/overcloudrc
#     runtime/install.sh [--skip-credential] [--skip-config] [options]
# The agent never runs this script: it refuses to run as root, as the
# ostack-agent user or as any user other than stack, and the runtime profile
# denies sudo.
#
# Steps (each prints a header "== step N: NAME ==", or "(skipped)"):
#   1 runtime user: "sudo -n -- <dir>/setup-runtime-user.sh" (with
#     --claude-binary or --claude-version when given)
#   2-3 node wrapper: not automated yet; node-wrapper/install.yml is still run
#     by hand (README, step 5)
#   4 reader credential: "<dir>/create-reader-credential.sh" (with
#     --dedicated-user and --expires-in-days when given); needs OS_AUTH_URL
#     (source ~/overcloudrc first). This script never reads overcloudrc
#   5 agent config and ssh trust: "<dir>/write-agent-config.sh" then
#     "<dir>/write-agent-ssh-trust.sh" (--inventory and --force passed on);
#     their y/N confirmations stay theirs (stdin is passed on)
#   6 doctor: "ostack-agent doctor" as ostack-agent with a clean environment
#     (sudo -n /usr/sbin/runuser -u ostack-agent -- /usr/bin/env -i ...)
#   7 next steps: prints how to log in and start the agent
#
# The child scripts are only taken from the directory of this script
# (symlinks of this script resolved), never from PATH: each must be a regular
# executable file (not a symlink), and neither it nor that directory may be
# writable by group or other. Option values are passed on as they are (the
# child scripts check them) and never echoed. Root is only used for the two
# fixed commands above (setup-runtime-user.sh and the doctor runuser); the
# script itself opens no path in the agent's home.
#
# Exit codes: 0 done, 1 a step failed (a child exit code of 1 or 2 is passed
# on, any other becomes 1; doctor reported FAIL; OS_AUTH_URL not set; a child
# script missing or untrusted), 2 usage error or wrong user.
set +x
set -euo pipefail
umask 077
export LC_ALL=C
# The child scripts live next to this script (symlinks resolved); found
# before the cd below, as the script may be started with a relative path.
SCRIPT_REAL=$(/usr/bin/readlink -f -- "${BASH_SOURCE[0]}") || SCRIPT_REAL=""
cd /

readonly AGENT_USER=ostack-agent
readonly OPERATOR_USER=stack
readonly STAT=/usr/bin/stat
readonly READLINK=/usr/bin/readlink
if [[ "$SCRIPT_REAL" != /* ]]; then
    printf 'install: cannot find the directory of this script\n' >&2
    exit 1
fi
readonly SCRIPT_DIR="${SCRIPT_REAL%/*}"
readonly SETUP_SCRIPT="$SCRIPT_DIR/setup-runtime-user.sh"
readonly CREDENTIAL_SCRIPT="$SCRIPT_DIR/create-reader-credential.sh"
readonly CONFIG_SCRIPT="$SCRIPT_DIR/write-agent-config.sh"
readonly TRUST_SCRIPT="$SCRIPT_DIR/write-agent-ssh-trust.sh"

say() {
    printf '%s\n' "$*"
}

fail() {
    local code=$1
    shift
    printf 'install: %s\n' "$*" >&2
    exit "$code"
}

usage() {
    say "usage: install.sh [--skip-credential | [--dedicated-user PROJECT]"
    say "                  [--expires-in-days N]] [--skip-config | [--inventory PATH]"
    say "                  [--force]] [--claude-binary PATH | --claude-version V]"
    say "                  | -h | --help"
    say "Run as the stack user on the director, after 'source ~/overcloudrc'. Runs in"
    say "order: 1 setup-runtime-user.sh (with sudo), 4 create-reader-credential.sh,"
    say "5 write-agent-config.sh and write-agent-ssh-trust.sh, 6 ostack-agent doctor"
    say "(as $AGENT_USER), 7 prints the next steps. Steps 2-3 (node wrapper,"
    say "node-wrapper/install.yml) are not automated yet: run them by hand."
    say "--skip-credential: skip step 4 (the reader credential already exists)."
    say "--dedicated-user PROJECT, --expires-in-days N: passed to"
    say "  create-reader-credential.sh."
    say "--skip-config: skip step 5 (config.yaml and the node host keys)."
    say "--inventory PATH: absolute path of the TripleO inventory, passed to both"
    say "  scripts of step 5. --force: passed to write-agent-config.sh."
    say "--claude-binary PATH, --claude-version V: passed to setup-runtime-user.sh."
    say "Confirmations stay with the scripts of step 5; there is no option to skip them."
    say "Exit codes: 0 done, 1 a step failed, 2 usage error or wrong user."
}

usage_error() {
    fail 2 "invalid arguments (see --help)"
}

# --- arguments (values are never echoed back) -------------------------------
SKIP_CREDENTIAL=0
SKIP_CONFIG=0
FORCE=0
seen_dedicated=0
seen_days=0
seen_inventory=0
seen_claude_binary=0
seen_claude_version=0
DEDICATED=""
DAYS=""
INVENTORY=""
CLAUDE_BINARY=""
CLAUDE_VERSION=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --skip-credential)
            [ "$SKIP_CREDENTIAL" -eq 0 ] || usage_error
            SKIP_CREDENTIAL=1
            shift
            ;;
        --skip-config)
            [ "$SKIP_CONFIG" -eq 0 ] || usage_error
            SKIP_CONFIG=1
            shift
            ;;
        --force)
            [ "$FORCE" -eq 0 ] || usage_error
            FORCE=1
            shift
            ;;
        --dedicated-user)
            { [ "$seen_dedicated" -eq 0 ] && [ "$#" -ge 2 ]; } || usage_error
            seen_dedicated=1
            DEDICATED=$2
            shift 2
            ;;
        --expires-in-days)
            { [ "$seen_days" -eq 0 ] && [ "$#" -ge 2 ]; } || usage_error
            seen_days=1
            DAYS=$2
            shift 2
            ;;
        --inventory)
            { [ "$seen_inventory" -eq 0 ] && [ "$#" -ge 2 ]; } || usage_error
            seen_inventory=1
            INVENTORY=$2
            shift 2
            ;;
        --claude-binary)
            { [ "$seen_claude_binary" -eq 0 ] && [ "$#" -ge 2 ]; } || usage_error
            seen_claude_binary=1
            CLAUDE_BINARY=$2
            shift 2
            ;;
        --claude-version)
            { [ "$seen_claude_version" -eq 0 ] && [ "$#" -ge 2 ]; } || usage_error
            seen_claude_version=1
            CLAUDE_VERSION=$2
            shift 2
            ;;
        *)
            usage_error
            ;;
    esac
done
if [ "$SKIP_CREDENTIAL" -ne 0 ] && { [ "$seen_dedicated" -ne 0 ] || [ "$seen_days" -ne 0 ]; }; then
    usage_error
fi
if [ "$SKIP_CONFIG" -ne 0 ] && { [ "$seen_inventory" -ne 0 ] || [ "$FORCE" -ne 0 ]; }; then
    usage_error
fi
if [ "$seen_claude_binary" -ne 0 ] && [ "$seen_claude_version" -ne 0 ]; then
    usage_error
fi
# The script runs from / (cd above), so only absolute paths work. The message
# is static on purpose (the value is never echoed).
if [ "$seen_inventory" -ne 0 ] && [[ "$INVENTORY" != /* ]]; then
    # shellcheck disable=SC2016
    fail 2 '--inventory needs an absolute path, e.g. "$PWD/<file>"'
fi
readonly SKIP_CREDENTIAL SKIP_CONFIG FORCE DEDICATED DAYS INVENTORY
readonly CLAUDE_BINARY CLAUDE_VERSION

if [ "$EUID" -eq 0 ]; then
    fail 2 "must not be run as root; run it as the $OPERATOR_USER user"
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

SUDO=$(resolve sudo)
GETENT=$(resolve getent)
ID_CMD=$(resolve id)
readonly SUDO GETENT ID_CMD
check_trusted "$SUDO" sudo
check_trusted "$GETENT" getent
check_trusted "$ID_CMD" id

# --- user checks: only the stack user ------------------------------------------
uid=$("$ID_CMD" -u </dev/null) || fail 1 "cannot determine the current user"
uname=$("$ID_CMD" -un </dev/null) || fail 1 "cannot determine the current user"
if [[ ! "$uid" =~ ^[0-9]+$ ]]; then
    fail 1 "cannot determine the current user"
fi
if [ "$uid" = 0 ]; then
    fail 2 "must not be run as root; run it as the $OPERATOR_USER user"
fi
if [ "$uname" = "$AGENT_USER" ]; then
    fail 2 "must not be run as $AGENT_USER; run it as the $OPERATOR_USER user"
fi
if [ "$uname" != "$OPERATOR_USER" ]; then
    fail 2 "must be run as the $OPERATOR_USER user"
fi

# --- child scripts: next to this script only, checked before any step ---------
# A regular executable file, not a symlink, that only its owner can change, in
# a directory that only its owner can change. The path is never printed.
check_child() {
    if [ -L "$1" ] || [ ! -f "$1" ] || [ ! -x "$1" ] ||
        ! not_group_other_writable "$1" ||
        ! not_group_other_writable "${1%/*}/"; then
        fail 1 "runtime/${1##*/} is missing, not a regular executable file, a symlink or writable by group/other"
    fi
}
check_child "$SETUP_SCRIPT"
if [ "$SKIP_CREDENTIAL" -eq 0 ]; then
    check_child "$CREDENTIAL_SCRIPT"
fi
if [ "$SKIP_CONFIG" -eq 0 ]; then
    check_child "$CONFIG_SCRIPT"
    check_child "$TRUST_SCRIPT"
fi

# Print the home field of passwd line $2 after checking that it has exactly
# seven fields and that field $1 ("name" or "uid") equals $3.
passwd_home() {
    local line=$2
    # name:password:uid:gid:gecos:home:shell (exactly seven fields, one line)
    if [[ ! "$line" =~ ^([^:]*):[^:]*:([^:]*):[^:]*:[^:]*:([^:]*):[^:]*$ ]]; then
        return 1
    fi
    local name=${BASH_REMATCH[1]} id=${BASH_REMATCH[2]} home=${BASH_REMATCH[3]}
    if { [ "$1" = name ] && [ "$name" != "$3" ]; } || { [ "$1" = uid ] && [ "$id" != "$3" ]; }; then
        return 1
    fi
    if [[ "$home" != /* ]] || [ "$home" = / ] || [[ "$home" =~ [[:cntrl:]] ]]; then
        return 1
    fi
    printf '%s\n' "$home"
}

header() {
    say "== step $1: $2 =="
}

skipped() {
    say "== step $1: $2 (skipped) =="
}

# Stop after a failed child: its exit code 1 or 2 is passed on, any other
# becomes 1.
step_failed() {
    local rc=$1
    case "$rc" in
        1 | 2) ;;
        *) rc=1 ;;
    esac
    fail "$rc" "step $2 ($3) failed"
}

# --- step 1: runtime user (root, fixed argv) ------------------------------------
header 1 "runtime user"
setup_args=()
if [ "$seen_claude_binary" -ne 0 ]; then
    setup_args+=(--claude-binary "$CLAUDE_BINARY")
fi
if [ "$seen_claude_version" -ne 0 ]; then
    setup_args+=(--claude-version "$CLAUDE_VERSION")
fi
rc=0
"$SUDO" -n -- "$SETUP_SCRIPT" "${setup_args[@]}" </dev/null || rc=$?
if [ "$rc" -ne 0 ]; then
    step_failed "$rc" 1 "runtime user"
fi

# --- step 4: reader credential (as the operator) ---------------------------------
if [ "$SKIP_CREDENTIAL" -ne 0 ]; then
    skipped 4 "reader credential"
else
    header 4 "reader credential"
    if [ -z "${OS_AUTH_URL:-}" ]; then
        fail 1 "OS_AUTH_URL is not set; run 'source ~/overcloudrc' first (or use --skip-credential)"
    fi
    credential_args=()
    if [ "$seen_dedicated" -ne 0 ]; then
        credential_args+=(--dedicated-user "$DEDICATED")
    fi
    if [ "$seen_days" -ne 0 ]; then
        credential_args+=(--expires-in-days "$DAYS")
    fi
    rc=0
    "$CREDENTIAL_SCRIPT" "${credential_args[@]}" </dev/null || rc=$?
    if [ "$rc" -ne 0 ]; then
        step_failed "$rc" 4 "reader credential"
    fi
fi

# --- step 5: config.yaml, then ssh trust (as the operator, stdin passed on) --------
if [ "$SKIP_CONFIG" -ne 0 ]; then
    skipped 5 "agent config and ssh trust"
else
    header 5 "agent config and ssh trust"
    inventory_args=()
    if [ "$seen_inventory" -ne 0 ]; then
        inventory_args+=(--inventory "$INVENTORY")
    fi
    config_args=("${inventory_args[@]}")
    if [ "$FORCE" -ne 0 ]; then
        config_args+=(--force)
    fi
    rc=0
    "$CONFIG_SCRIPT" "${config_args[@]}" || rc=$?
    if [ "$rc" -ne 0 ]; then
        step_failed "$rc" 5 "agent config and ssh trust"
    fi
    rc=0
    "$TRUST_SCRIPT" "${inventory_args[@]}" || rc=$?
    if [ "$rc" -ne 0 ]; then
        step_failed "$rc" 5 "agent config and ssh trust"
    fi
fi

# --- step 6: doctor as the agent user, clean environment ----------------------------
header 6 "doctor"
pwline=$("$GETENT" passwd "$AGENT_USER" </dev/null) ||
    fail 1 "user $AGENT_USER does not exist"
AGENT_HOME=$(passwd_home name "$pwline" "$AGENT_USER") ||
    fail 1 "unexpected passwd entry for $AGENT_USER"
readonly AGENT_HOME
rc=0
"$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" \
    PATH=/usr/bin:/bin LANG=C.UTF-8 "$AGENT_HOME/venv/bin/ostack-agent" doctor </dev/null || rc=$?
if [ "$rc" -ne 0 ]; then
    fail 1 "doctor reported FAIL"
fi

# --- step 7: next steps ----------------------------------------------------------
header 7 "next steps"
say "As $AGENT_USER (open a shell with: sudo runuser -l $AGENT_USER), log in to the"
say "provider and start the agent:"
say "    source ~/venv/bin/activate"
say "    ostack-agent login"
say "    ostack-agent"
