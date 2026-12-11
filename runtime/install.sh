#!/bin/bash
# install.sh: install ostack-agent on the director in one run, by calling the
# runtime scripts next to it in a fixed order.
#
# Run by a human operator as the stack user on the director, e.g.:
#     source ~/overcloudrc
#     runtime/install.sh --agent-addr IPV4 [--skip-credential] [--skip-config]
#         [options]
# The agent never runs this script: it refuses to run as root, as the
# ostack-agent user or as any user other than stack, and the runtime profile
# denies sudo.
#
# Pre-check (before step 1, after the user and child script checks, only
# when steps 2-3 or 5 run, as they call Ansible): "LC_ALL=C.UTF-8 locale
# charmap" (locale from PATH, trusted like sudo; stdin /dev/null, stderr
# dropped, output never shown) must print exactly UTF-8 and exit 0; else the
# run stops with one fixed line naming glibc-minimal-langpack or
# glibc-langpack-en, before any sudo or host change.
#
# Steps (each prints a header "== step N: NAME ==", or "(skipped)"):
#   1 runtime user: "sudo -n -- <dir>/setup-runtime-user.sh" (with
#     --claude-binary or --claude-version when given, then --wheelhouse DIR
#     when given). --wheelhouse DIR: passed to setup-runtime-user.sh, which
#     checks the bundle itself; this script only requires an absolute path.
#     Step 1 is never skipped, so --wheelhouse goes with every --skip-*.
#   2 node inventory: the inventory (--inventory, or else the only
#     <operator home>/overcloud-deploy/*/tripleo-ansible-inventory.yaml) is
#     read once with "ansible-inventory -i INV --graph" as the operator (never
#     --list or --vars: the inventory variables hold passwords; output at most
#     1 MiB, kept in a shell variable only; its stderr is shown as it is).
#     ansible-inventory and ansible-playbook run with LC_ALL=C.UTF-8
#     (Ansible needs a UTF-8 locale; the rest of the script keeps LC_ALL=C).
#     Target groups: Controller and
#     every ^Compute[A-Za-z0-9]*$ group with hosts. They are printed per group
#     and a y/N answer on stdin is asked (only y or yes continues)
#   3 node wrapper: "ansible-playbook -i INV <dir>/../node-wrapper/install.yml
#     -e ostack_target_group=G -e ostack_agent_addr=ADDR
#     -e '{"ostack_skip_ssh_verify": true}'" per target group G, as the
#     operator (never sudo), stdin /dev/null: first "--check --diff" for every
#     group (output shown, then the PLAY RECAP lines), a y/N answer, the real
#     run per group, then a second run per group whose PLAY RECAP must show
#     changed=0 on every host. When the check of every group exits 0 and
#     shows only PLAY RECAP host lines with changed=0 (a rerun), a fixed
#     "nothing to apply" line is printed instead: no second y/N, no real run
#     and no second run (no PLAY RECAP or any other line: the y/N as above).
#     The ssh check of install.yml is skipped (the
#     agent known_hosts is written in step 5); doctor "nodes" (step 6) runs
#     the same wrapper "version" request on every node
#   --skip-nodes skips steps 2 and 3 (then --agent-addr is not allowed)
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
# ansible-inventory and ansible-playbook come from the operator's PATH and
# must be trusted like sudo (checked only when steps 2-3 run). The playbook
# must be a regular file (not a symlink) that neither it nor its directory is
# writable by group or other.
#
# The child scripts are only taken from the directory of this script
# (symlinks of this script resolved), never from PATH: each must be a regular
# executable file (not a symlink), and neither it nor that directory may be
# writable by group or other. Option values are passed on as they are (the
# child scripts check them) and never echoed. Root is only used for the two
# fixed commands above (setup-runtime-user.sh and the doctor runuser); the
# script itself opens no path in the agent's home.
#
# Exit codes: 0 done, 1 a step failed (a child or ansible-playbook exit code
# of 1 or 2 is passed on, any other becomes 1; doctor reported FAIL;
# OS_AUTH_URL not set; a child script or the playbook missing or untrusted;
# the C.UTF-8 locale not available or locale missing or untrusted in PATH;
# no single inventory found; a confirmation not answered y; the second
# playbook run not idempotent), 2 usage error or wrong user.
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
readonly PLAYBOOK="${SCRIPT_DIR%/*}/node-wrapper/install.yml"
readonly HEAD=/usr/bin/head
# Ansible (ansible-core 2.14 and later) refuses to run unless the locale
# encoding is UTF-8; the script body keeps LC_ALL=C (byte semantics), only
# each ansible-inventory/ansible-playbook call gets this locale.
readonly ANSIBLE_LOCALE=C.UTF-8
readonly MAX_GRAPH_BYTES=1048576
readonly MAX_CHARMAP_BYTES=64
readonly MAX_PLAYBOOK_BYTES=8388608
# shellcheck disable=SC2088 # literal text shown to the operator
readonly INVENTORY_GLOB_HINT="~/overcloud-deploy/*/tripleo-ansible-inventory.yaml"
# One IPv4 dotted quad, no leading zeros (ostack_agent_addr_regex of
# node-wrapper/install-vars.yml).
readonly OCTET='(25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])'
readonly ADDR_RE="^($OCTET\.){3}$OCTET\$"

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
    say "usage: install.sh [--agent-addr IPV4 | --skip-nodes]"
    say "                  [--skip-credential | [--dedicated-user PROJECT]"
    say "                  [--expires-in-days N]] [--skip-config | [--force]]"
    say "                  [--inventory PATH] [--claude-binary PATH | --claude-version V]"
    say "                  [--wheelhouse DIR]"
    say "                  | -h | --help"
    say "Run as the stack user on the director, after 'source ~/overcloudrc'. Runs in"
    say "order: 1 setup-runtime-user.sh (with sudo), 2 node inventory"
    say "(ansible-inventory --graph: Controller and Compute* groups), 3 node wrapper"
    say "(node-wrapper/install.yml per group: --check --diff, then the real run and a"
    say "second run that must report changed=0; nothing is applied and no second y/N"
    say "is asked when the check reports changed=0 on every host), 4"
    say "create-reader-credential.sh, 5 write-agent-config.sh and"
    say "write-agent-ssh-trust.sh, 6 ostack-agent doctor"
    say "(as $AGENT_USER), 7 prints the next steps."
    say "--agent-addr IPV4: IPv4 address of the agent host, the only source address"
    say "  allowed for the read-only ssh user on the nodes (required for steps 2-3)."
    say "--skip-nodes: skip steps 2-3 (the node wrapper is already installed)."
    say "--skip-credential: skip step 4 (the reader credential already exists)."
    say "--dedicated-user PROJECT, --expires-in-days N: passed to"
    say "  create-reader-credential.sh."
    say "--skip-config: skip step 5 (config.yaml and the node host keys)."
    say "--inventory PATH: absolute path of the TripleO inventory for steps 2-3 and"
    say "  both scripts of step 5 (default: the only $INVENTORY_GLOB_HINT)."
    say "--force: passed to write-agent-config.sh."
    say "--claude-binary PATH, --claude-version V: passed to setup-runtime-user.sh."
    say "--wheelhouse DIR: passed to setup-runtime-user.sh (absolute path of an offline"
    say "  bundle from 'make wheelhouse'; that script checks it)."
    say "Steps 2 and 3 each ask y/N on stdin (step 3 only when the check reports a"
    say "change); the confirmations of step 5 stay with its scripts. There is no"
    say "option to skip them."
    say "Exit codes: 0 done, 1 a step failed, 2 usage error or wrong user."
}

usage_error() {
    fail 2 "invalid arguments (see --help)"
}

# --- arguments (values are never echoed back) -------------------------------
SKIP_CREDENTIAL=0
SKIP_CONFIG=0
SKIP_NODES=0
FORCE=0
seen_agent_addr=0
seen_dedicated=0
seen_days=0
seen_inventory=0
seen_claude_binary=0
seen_claude_version=0
seen_wheelhouse=0
DEDICATED=""
DAYS=""
INVENTORY=""
AGENT_ADDR=""
CLAUDE_BINARY=""
CLAUDE_VERSION=""
WHEELHOUSE=""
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
        --skip-nodes)
            [ "$SKIP_NODES" -eq 0 ] || usage_error
            SKIP_NODES=1
            shift
            ;;
        --agent-addr)
            { [ "$seen_agent_addr" -eq 0 ] && [ "$#" -ge 2 ]; } || usage_error
            seen_agent_addr=1
            AGENT_ADDR=$2
            shift 2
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
        --wheelhouse)
            { [ "$seen_wheelhouse" -eq 0 ] && [ "$#" -ge 2 ] && [ -n "$2" ]; } || usage_error
            seen_wheelhouse=1
            WHEELHOUSE=$2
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
if [ "$SKIP_CONFIG" -ne 0 ] && [ "$FORCE" -ne 0 ]; then
    usage_error
fi
# --inventory is used by steps 2-3 and 5: refused only when both are skipped.
if [ "$SKIP_CONFIG" -ne 0 ] && [ "$SKIP_NODES" -ne 0 ] && [ "$seen_inventory" -ne 0 ]; then
    usage_error
fi
if [ "$seen_claude_binary" -ne 0 ] && [ "$seen_claude_version" -ne 0 ]; then
    usage_error
fi
if [ "$SKIP_NODES" -ne 0 ] && [ "$seen_agent_addr" -ne 0 ]; then
    usage_error
fi
if [ "$SKIP_NODES" -eq 0 ] && [ "$seen_agent_addr" -eq 0 ]; then
    fail 2 "--agent-addr IPV4 is required for the node steps (or use --skip-nodes)"
fi
if [ "$seen_agent_addr" -ne 0 ] && [[ ! "$AGENT_ADDR" =~ $ADDR_RE ]]; then
    fail 2 "--agent-addr must be one IPv4 address (dotted quad, no leading zeros)"
fi
# The script runs from / (cd above), so only absolute paths work. The message
# is static on purpose (the value is never echoed).
if [ "$seen_inventory" -ne 0 ] && [[ "$INVENTORY" != /* ]]; then
    # shellcheck disable=SC2016
    fail 2 '--inventory needs an absolute path, e.g. "$PWD/<file>"'
fi
# Only the form is checked here; setup-runtime-user.sh checks the bundle.
if [ "$seen_wheelhouse" -ne 0 ] && [[ "$WHEELHOUSE" != /* ]]; then
    # shellcheck disable=SC2016
    fail 2 '--wheelhouse needs an absolute path, e.g. "$PWD/<dir>"'
fi
readonly SKIP_CREDENTIAL SKIP_CONFIG SKIP_NODES FORCE DEDICATED DAYS INVENTORY AGENT_ADDR
readonly CLAUDE_BINARY CLAUDE_VERSION WHEELHOUSE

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
if [ "$SKIP_NODES" -eq 0 ]; then
    ANSIBLE_INVENTORY=$(resolve ansible-inventory)
    ANSIBLE_PLAYBOOK=$(resolve ansible-playbook)
    readonly ANSIBLE_INVENTORY ANSIBLE_PLAYBOOK
    check_trusted "$ANSIBLE_INVENTORY" ansible-inventory
    check_trusted "$ANSIBLE_PLAYBOOK" ansible-playbook
fi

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
# The playbook: a regular readable file, not a symlink, that neither it nor
# its directory is writable by group or other. The path is never printed.
if [ "$SKIP_NODES" -eq 0 ]; then
    if [ -L "$PLAYBOOK" ] || [ ! -f "$PLAYBOOK" ] || [ ! -r "$PLAYBOOK" ] ||
        ! not_group_other_writable "$PLAYBOOK" ||
        ! not_group_other_writable "${PLAYBOOK%/*}/"; then
        fail 1 "node-wrapper/install.yml is missing, not a regular file, a symlink or writable by group/other"
    fi
fi

# --inventory for steps 2-3 (step 5 checks it again itself): a readable
# regular file owned by the operator. The path is never echoed.
if [ "$SKIP_NODES" -eq 0 ] && [ "$seen_inventory" -ne 0 ]; then
    if [ ! -f "$INVENTORY" ] || [ ! -r "$INVENTORY" ]; then
        fail 2 "--inventory file is missing, not a regular file or not readable"
    fi
    owner=$("$STAT" -L -c %u -- "$INVENTORY") || owner=""
    if [ "$owner" != "$uid" ]; then
        fail 2 "--inventory file is not owned by the current user"
    fi
fi

# --- C.UTF-8 locale: Ansible (steps 2-3 and 5) needs it ---------------------------
# Checked before step 1, so that a missing locale stops the run before sudo or
# any host change. "locale charmap" runs with only LC_ALL changed (as each
# Ansible call), stdin /dev/null, stderr dropped (glibc prints noisy warnings
# there when the locale is missing) and stdout capped; it passes only when
# stdout is exactly UTF-8 and both sides of the pipe exit 0. Nothing of its
# output is ever shown.
if [ "$SKIP_NODES" -eq 0 ] || [ "$SKIP_CONFIG" -eq 0 ]; then
    LOCALE_CMD=$(resolve locale)
    readonly LOCALE_CMD
    check_trusted "$LOCALE_CMD" locale
    set +e
    raw=$(
        LC_ALL="$ANSIBLE_LOCALE" "$LOCALE_CMD" charmap </dev/null 2>/dev/null |
            "$HEAD" -c "$((MAX_CHARMAP_BYTES + 1))"
        printf '\n%s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}"
    )
    set -e
    statuses=${raw##*$'\n'}
    charmap=${raw%$'\n'*}
    raw=""
    if [ "$statuses" != "0 0" ] || [ "$charmap" != $'UTF-8\n' ]; then
        fail 1 "the $ANSIBLE_LOCALE locale is not available (Ansible needs a UTF-8 locale); install glibc-minimal-langpack or glibc-langpack-en and run again"
    fi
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
# Fixed order: the claude option first, then --wheelhouse.
if [ "$seen_wheelhouse" -ne 0 ]; then
    setup_args+=(--wheelhouse "$WHEELHOUSE")
fi
rc=0
"$SUDO" -n -- "$SETUP_SCRIPT" "${setup_args[@]}" </dev/null || rc=$?
if [ "$rc" -ne 0 ]; then
    step_failed "$rc" 1 "runtime user"
fi

# --- step 2: node inventory (as the operator, --graph only) ------------------------
# Target groups: Controller and every Compute* group (as tripleo_inventory.py).
is_target_group() {
    [ "$1" = Controller ] || [[ "$1" =~ ^Compute[A-Za-z0-9]*$ ]]
}

# Print the PLAY RECAP host lines of the playbook output $1 (colour codes
# removed), one per line.
recap_lines() {
    local line in_recap=0
    local -a lines=()
    mapfile -t lines < <(printf '%s' "$1")
    for line in "${lines[@]}"; do
        while [[ "$line" =~ $ANSI_RE ]]; do
            line=${BASH_REMATCH[1]}${BASH_REMATCH[2]}
        done
        if [[ "$line" == "PLAY RECAP"* ]]; then
            in_recap=1
        elif [ "$in_recap" -eq 1 ] && [[ "$line" =~ $RECAP_RE ]]; then
            printf '%s\n' "$line"
        fi
    done
}
readonly ANSI_RE=$'^(.*)\e\\[[0-9;]*m(.*)$'
readonly RECAP_RE='^[^[:space:]]+[[:space:]]+:[[:space:]]+ok=[0-9]+[[:space:]]+changed=([0-9]+)([[:space:]]|$)'

# Succeed only when the playbook output $1 has at least one PLAY RECAP host
# line (recap_lines) with changed=0 (only zero digits, no arithmetic) on every one, and no other
# non-blank line after PLAY RECAP (an unknown line never counts as unchanged).
recap_unchanged() {
    local line in_recap=0 other=0
    local -a lines=() recap=()
    mapfile -t lines < <(printf '%s' "$1")
    for line in "${lines[@]}"; do
        while [[ "$line" =~ $ANSI_RE ]]; do
            line=${BASH_REMATCH[1]}${BASH_REMATCH[2]}
        done
        if [[ "$line" == "PLAY RECAP"* ]]; then
            in_recap=1
        elif [ "$in_recap" -eq 1 ] && [[ "$line" =~ [^[:space:]] ]] \
            && ! [[ "$line" =~ $RECAP_RE ]]; then
            other=1
        fi
    done
    [ "$other" -eq 0 ] || return 1
    mapfile -t recap < <(recap_lines "$1")
    [ "${#recap[@]}" -gt 0 ] || return 1
    for line in "${recap[@]}"; do
        [[ "$line" =~ $RECAP_RE ]] || return 1
        [[ "${BASH_REMATCH[1]}" =~ ^0+$ ]] || return 1
    done
}

# Print captured output $1 as it was, with a final newline.
show_output() {
    if [ -n "$1" ]; then
        printf '%s' "$1"
        if [[ "$1" != *$'\n' ]]; then
            printf '\n'
        fi
    fi
}

# Ask y/N on stdin; anything but y or yes (or end of input) stops the run.
confirm() {
    local answer=""
    printf '%s [y/N] ' "$1"
    if ! IFS= read -r answer; then
        printf '\n'
        fail 1 "cancelled; nothing changed on the nodes"
    fi
    case "${answer,,}" in
        y | yes) ;;
        *) fail 1 "cancelled; nothing changed on the nodes" ;;
    esac
}

# One install.yml run on target group $1, as the operator (never sudo), with
# a fixed argv; extra options ($2...) follow.
playbook() {
    local group=$1
    shift
    LC_ALL="$ANSIBLE_LOCALE" "$ANSIBLE_PLAYBOOK" -i "$NODE_INVENTORY" "$PLAYBOOK" \
        -e "ostack_target_group=$group" -e "ostack_agent_addr=$AGENT_ADDR" \
        -e '{"ostack_skip_ssh_verify": true}' "$@" </dev/null
}

# Run playbook "$@" with its stdout captured into PLAYBOOK_OUT (at most
# MAX_PLAYBOOK_BYTES) and its exit code into PLAYBOOK_RC. Same status-line
# technique as the inventory: no file.
captured_playbook() {
    local raw statuses
    set +e
    raw=$(
        playbook "$@" | "$HEAD" -c "$((MAX_PLAYBOOK_BYTES + 1))"
        printf '\n%s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}"
    )
    set -e
    statuses=${raw##*$'\n'}
    PLAYBOOK_OUT=${raw%$'\n'*}
    if [ "${#PLAYBOOK_OUT}" -gt "$MAX_PLAYBOOK_BYTES" ]; then
        fail 1 "step 3 (node wrapper): the ansible-playbook output is larger than 8 MiB"
    fi
    PLAYBOOK_RC=${statuses%% *}
    if [[ ! "$PLAYBOOK_RC" =~ ^[0-9]+$ ]] || [ "${statuses#* }" != 0 ]; then
        PLAYBOOK_RC=1
    fi
}

TARGET_GROUPS=()
declare -A GROUP_HOSTS=()
if [ "$SKIP_NODES" -ne 0 ]; then
    skipped 2 "node inventory"
    skipped 3 "node wrapper"
else
    header 2 "node inventory"
    if [ "$seen_inventory" -ne 0 ]; then
        NODE_INVENTORY=$INVENTORY
    else
        oppw=$("$GETENT" passwd "$uid" </dev/null) ||
            fail 1 "cannot find the home directory of the current user"
        op_home=$(passwd_home uid "$oppw" "$uid") ||
            fail 1 "cannot find the home directory of the current user"
        shopt -s nullglob
        found=("$op_home"/overcloud-deploy/*/tripleo-ansible-inventory.yaml)
        shopt -u nullglob
        if [ "${#found[@]}" -ne 1 ]; then
            fail 1 "no single $INVENTORY_GLOB_HINT found; use --inventory PATH"
        fi
        NODE_INVENTORY=${found[0]}
        if [[ "$NODE_INVENTORY" =~ [[:cntrl:]] ]]; then
            fail 1 "the inventory path found has control characters; use --inventory PATH"
        fi
        owner=$("$STAT" -L -c %u -- "$NODE_INVENTORY") || owner=""
        if [ ! -f "$NODE_INVENTORY" ] || [ ! -r "$NODE_INVENTORY" ] || [ "$owner" != "$uid" ]; then
            fail 1 "the inventory found is not a readable regular file owned by the current user; use --inventory PATH"
        fi
        say "inventory: $NODE_INVENTORY"
    fi
    readonly NODE_INVENTORY

    # Once, --graph only (group and host names, never a variable), into a
    # shell variable; the exit codes of both sides of the pipe are appended
    # after a newline.
    set +e
    raw=$(
        LC_ALL="$ANSIBLE_LOCALE" "$ANSIBLE_INVENTORY" -i "$NODE_INVENTORY" --graph </dev/null |
            "$HEAD" -c "$((MAX_GRAPH_BYTES + 1))"
        printf '\n%s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}"
    )
    set -e
    statuses=${raw##*$'\n'}
    graph=${raw%$'\n'*}
    raw=""
    if [ "${#graph}" -gt "$MAX_GRAPH_BYTES" ]; then
        fail 1 "the ansible-inventory --graph output is larger than 1 MiB"
    fi
    if [ "$statuses" != "0 0" ] || [ -z "$graph" ]; then
        fail 1 "ansible-inventory --graph failed (see the Ansible error above)"
    fi

    # Graph lines: "@all:", then "  |" per level, "--", and "@group:" or a
    # host name. A host belongs to every group above it (child groups
    # included, as for an Ansible host pattern).
    graph_lines=()
    mapfile -t graph_lines < <(printf '%s' "$graph")
    graph=""
    group_stack=()
    declare -A seen_host=()
    for line in "${graph_lines[@]}"; do
        if [ -z "$line" ]; then
            continue
        fi
        if [ "$line" = "@all:" ] && [ "${#group_stack[@]}" -eq 0 ]; then
            group_stack=(all)
            continue
        fi
        if [ "${#group_stack[@]}" -eq 0 ] || [[ ! "$line" =~ ^((\ \ \|)+)--(.+)$ ]]; then
            fail 1 "unexpected ansible-inventory --graph output"
        fi
        depth=$((${#BASH_REMATCH[1]} / 3))
        item=${BASH_REMATCH[3]}
        if [ "$depth" -gt "${#group_stack[@]}" ]; then
            fail 1 "unexpected ansible-inventory --graph output"
        fi
        if [[ "$item" =~ ^@(.+):$ ]]; then
            group_stack=("${group_stack[@]:0:depth}" "${BASH_REMATCH[1]}")
            continue
        fi
        for ((i = 0; i < depth; i++)); do
            group=${group_stack[i]}
            if ! is_target_group "$group"; then
                continue
            fi
            if [[ ! "$item" =~ ^[A-Za-z0-9._-]+$ ]]; then
                fail 1 "a host name of group $group has unexpected characters"
            fi
            if [ -n "${seen_host["$group/$item"]:-}" ]; then
                continue
            fi
            seen_host["$group/$item"]=1
            if [ -z "${GROUP_HOSTS["$group"]:-}" ]; then
                GROUP_HOSTS["$group"]=$item
                if [ "$group" = Controller ]; then
                    TARGET_GROUPS=("$group" "${TARGET_GROUPS[@]}")
                else
                    TARGET_GROUPS+=("$group")
                fi
            else
                GROUP_HOSTS["$group"]+=" $item"
            fi
        done
    done
    graph_lines=()
    if [ "${#TARGET_GROUPS[@]}" -eq 0 ]; then
        fail 1 "no host in the Controller or Compute* groups of the inventory"
    fi
    for group in "${TARGET_GROUPS[@]}"; do
        say "$group: ${GROUP_HOSTS["$group"]}"
    done
    confirm "Install the node wrapper on these nodes (a --check run comes first)?"

    # --- step 3: node wrapper (install.yml per group, as the operator) ----------------
    header 3 "node wrapper"
    summary=()
    unchanged=1
    for group in "${TARGET_GROUPS[@]}"; do
        say "-- check: $group --"
        captured_playbook "$group" --check --diff
        show_output "$PLAYBOOK_OUT"
        if [ "$PLAYBOOK_RC" -ne 0 ]; then
            step_failed "$PLAYBOOK_RC" 3 "node wrapper"
        fi
        if ! recap_unchanged "$PLAYBOOK_OUT"; then
            unchanged=0
        fi
        mapfile -t recap < <(recap_lines "$PLAYBOOK_OUT")
        if [ "${#recap[@]}" -eq 0 ]; then
            summary+=("$group: no PLAY RECAP line")
        fi
        for line in "${recap[@]}"; do
            summary+=("$group: $line")
        done
    done
    say "check summary (PLAY RECAP):"
    for line in "${summary[@]}"; do
        say "  $line"
    done
    if [ "$unchanged" -eq 1 ]; then
        # Every host of every group already matches: nothing to apply, so no
        # prompt, no real run and no second run.
        say "node wrapper: --check reported changed=0 on every host; nothing to apply"
    else
        confirm "Apply node-wrapper/install.yml to these nodes?"
        for group in "${TARGET_GROUPS[@]}"; do
            say "-- apply: $group --"
            rc=0
            playbook "$group" || rc=$?
            if [ "$rc" -ne 0 ]; then
                step_failed "$rc" 3 "node wrapper"
            fi
        done
        for group in "${TARGET_GROUPS[@]}"; do
            say "-- second run: $group --"
            captured_playbook "$group"
            if [ "$PLAYBOOK_RC" -ne 0 ]; then
                show_output "$PLAYBOOK_OUT"
                step_failed "$PLAYBOOK_RC" 3 "node wrapper"
            fi
            mapfile -t recap < <(recap_lines "$PLAYBOOK_OUT")
            if [ "${#recap[@]}" -eq 0 ]; then
                fail 1 "step 3 (node wrapper) not idempotent: no PLAY RECAP in the second run of $group"
            fi
            changed=0
            for line in "${recap[@]}"; do
                say "  $line"
                [[ "$line" =~ $RECAP_RE ]]
                if ! [[ "${BASH_REMATCH[1]}" =~ ^0+$ ]]; then
                    changed=1
                fi
            done
            if [ "$changed" -ne 0 ]; then
                fail 1 "step 3 (node wrapper) not idempotent: the second run of $group reported changes"
            fi
        done
    fi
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
