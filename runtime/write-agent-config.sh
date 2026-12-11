#!/bin/bash
# write-agent-config.sh: write the config.yaml of ostack-agent from the
# TripleO Ansible inventory, after a preview and a y/N confirmation.
#
# Run by a human operator as the stack user on the director, e.g.:
#     runtime/write-agent-config.sh [--inventory PATH] [--cloud NAME]
#         [--log-timezone TZ] [--force]
# The agent never runs this script: it refuses to run as root or as the
# ostack-agent user, and the runtime profile denies sudo.
#
# What it does:
#   - checks that the ostack-agent user exists (home from passwd) and that its
#     ~/venv/bin/python is executable, checked as ostack-agent (created by
#     runtime/setup-runtime-user.sh)
#   - picks the inventory: --inventory PATH (absolute path to a readable
#     regular file owned by the operator; a symlink is followed), or else the
#     only <operator home>/overcloud-deploy/*/tripleo-ansible-inventory.yaml
#     (home from passwd); none or more than one: exit 1, use --inventory
#   - runs "ansible-inventory -i INVENTORY --list" once, as the operator
#     with LC_ALL=C.UTF-8 (Ansible needs a UTF-8 locale; the rest of the
#     script keeps LC_ALL=C). Its stderr is kept in memory only (at most
#     64 KiB); on failure only its first "ERROR:" line is shown, cleaned
#     and cut to 300 characters. Its JSON holds passwords in group and host
#     variables: it is kept in a shell variable only (at most 8 MiB), never
#     written to a file and never printed
#   - strips that JSON, still as the operator, with the trusted system python3
#     ("python3 -I -S runtime/minimize-inventory.py", next to this script) to
#     the group hosts/children lists and the ctlplane_ip host variable; only
#     this minimal JSON ever reaches the ostack-agent user, whose python and
#     packages that user can change
#   - without --log-timezone: reads the zone of the node logs from the nodes.
#     "python3 -I -S runtime/node-timezones.py hosts" (next to this script)
#     prints the Controller and Compute* hosts that go into config.yaml;
#     "ansible -i INVENTORY --one-line -m ansible.builtin.stat -a
#     'path=/etc/localtime ...' HOSTS" runs once as the operator (from PATH,
#     trusted; LC_ALL=C.UTF-8, under timeout, stdin /dev/null, stderr
#     discarded, output at most 4 MiB, no become option, no other module);
#     "node-timezones.py zone HOSTS" maps the /etc/localtime symlinks to one
#     zone name, printed as
#     "log_timezone: ZONE (from /etc/localtime on N nodes)". A node
#     unreachable or failed, not a symlink, an unknown or mixed zone: exit 1,
#     use --log-timezone (never a silent UTC). With --log-timezone, ansible
#     is not run at all
#   - pipes the minimal JSON to "python -I -m ostack_agent.config_writer
#     check" run as ostack-agent: "unchanged" (config.yaml already holds
#     exactly these bytes) prints one line and exits 0 without a preview or a
#     prompt (no terminal needed); "differs" without --force exits 1 before
#     the preview; "absent", or "differs" with --force, goes on; any other
#     answer fails closed
#   - pipes the minimal JSON to "python -I -m ostack_agent.config_writer
#     preview" run as ostack-agent (sudo -n /usr/sbin/runuser -u ostack-agent;
#     a root-only sudo rule such as the TripleO default for stack is enough)
#     and shows the config.yaml it would write, with its warnings
#   - asks for confirmation on the terminal (stdin must be a TTY); only y or
#     yes continues. Then pipes the same bytes to "... config_writer write"
#     (with --force when given: the old file is backed up first), which writes
#     ~ostack-agent/.config/ostack-agent/config.yaml (mode 600, atomic)
#
# Root is only used through "sudo -n /usr/sbin/runuser -u ostack-agent"; the
# script itself opens no path in the agent's home.
#
# Exit codes: 0 written or unchanged, 1 failed or not confirmed (missing
# prerequisite, inventory not found or ambiguous, ansible-inventory failed or
# too large, inventory filter missing, untrusted or failed, node time zone not
# found, existing config.yaml differs without --force, check, preview or
# write failed, no terminal, answer other than y/yes), 2 usage error
# (including an unusable --inventory file) or wrong user (root or
# ostack-agent). A failing config writer passes its exit code (1 or 2) on.
set +x
set -euo pipefail
umask 077
export LC_ALL=C
# The inventory filter lives next to this script (symlinks resolved); found
# before the cd below, as the script may be started with a relative path.
SCRIPT_REAL=$(/usr/bin/readlink -f -- "${BASH_SOURCE[0]}") || SCRIPT_REAL=""
cd /

readonly AGENT_USER=ostack-agent
readonly DEFAULT_CLOUD=overcloud-reader
readonly STAT=/usr/bin/stat
readonly READLINK=/usr/bin/readlink
readonly HEAD=/usr/bin/head
readonly CAT=/usr/bin/cat
# Ansible (ansible-core 2.14 and later) refuses to run unless the locale
# encoding is UTF-8; the script body keeps LC_ALL=C (byte semantics), only
# each ansible-inventory/ansible call gets this locale.
readonly ANSIBLE_LOCALE=C.UTF-8
readonly MAX_ERR_BYTES=65536
readonly MAX_INPUT_BYTES=$((8 * 1024 * 1024))
readonly CONFIG_DISPLAY="~$AGENT_USER/.config/ostack-agent/config.yaml"
# shellcheck disable=SC2088 # literal text shown to the operator
readonly INVENTORY_GLOB_HINT="~/overcloud-deploy/*/tripleo-ansible-inventory.yaml"
if [[ "$SCRIPT_REAL" != /* ]]; then
    printf 'write-agent-config: cannot find the directory of this script\n' >&2
    exit 1
fi
readonly FILTER="${SCRIPT_REAL%/*}/minimize-inventory.py"
readonly TZ_FILTER="${SCRIPT_REAL%/*}/node-timezones.py"
readonly TIMEOUT=/usr/bin/timeout
readonly ANSIBLE_TIMEOUT=300
readonly MAX_ANSIBLE_BYTES=$((4 * 1024 * 1024))

say() {
    printf '%s\n' "$*"
}

fail() {
    local code=$1
    shift
    printf 'write-agent-config: %s\n' "$*" >&2
    exit "$code"
}

# First "ERROR:" line of the captured Ansible stderr $1, cleaned for the
# terminal: control characters dropped, other non-ASCII bytes shown as "?",
# anything after a secret-like word replaced, at most 300 characters.
# Prints nothing without such a line. Never prints another stderr line.
ansible_error_line() {
    local line lower word prefix end cut
    if [[ "$1" == ERROR:* ]]; then
        line=$1
    elif [[ "$1" == *$'\n'ERROR:* ]]; then
        line="ERROR:${1#*$'\n'ERROR:}"
    else
        return 0
    fi
    line=${line%%$'\n'*}
    line=${line//[[:cntrl:]]/}
    line=${line//[^[:print:]]/?}
    lower=${line,,}
    cut=${#line}
    for word in pass secret token transport_url key credential; do
        prefix=${lower%%"$word"*}
        if [ "${#prefix}" -lt "${#lower}" ]; then
            end=$((${#prefix} + ${#word}))
            if [ "$end" -lt "$cut" ]; then
                cut=$end
            fi
        fi
    done
    if [ "$cut" -lt "${#line}" ]; then
        line="${line:0:cut} [REDACTED]"
    fi
    printf '%s' "${line:0:300}"
}

usage() {
    say "usage: write-agent-config.sh [--inventory PATH] [--cloud NAME] [--log-timezone TZ]"
    say "                             [--force] | -h | --help"
    say "Run as the stack user on the director. Reads the TripleO inventory with"
    say "'ansible-inventory --list' (never saved to a file), shows the config.yaml of"
    say "$AGENT_USER it builds and, after you answer y, writes $CONFIG_DISPLAY."
    say "--inventory PATH: absolute path of the inventory (default: the only"
    say "  $INVENTORY_GLOB_HINT)."
    say "--cloud NAME: cloud name in clouds.yaml (default $DEFAULT_CLOUD)."
    say "--log-timezone TZ: time zone of the node logs (e.g. UTC, +07:00, Asia/Jakarta)."
    say "  Without it the zone is read from /etc/localtime of the Controller and"
    say "  Compute nodes (one ad-hoc Ansible stat as you); it must be one zone."
    say "--force: replace an existing config.yaml with other content (the old file is"
    say "  backed up first). An identical config.yaml is reported unchanged, no prompt."
    say "The confirmation needs a terminal; there is no option to skip it."
    say "Exit codes: 0 written or unchanged, 1 failed or not confirmed, 2 usage error or wrong user."
}

usage_error() {
    fail 2 "invalid arguments (see --help)"
}

# --- arguments (values are never echoed back) -------------------------------
INVENTORY=""
CLOUD=""
LOG_TZ=""
FORCE=0
seen_inventory=0
seen_cloud=0
seen_tz=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --inventory)
            if [ "$seen_inventory" -ne 0 ] || [ "$#" -lt 2 ]; then
                usage_error
            fi
            seen_inventory=1
            INVENTORY=$2
            shift 2
            ;;
        --cloud)
            if [ "$seen_cloud" -ne 0 ] || [ "$#" -lt 2 ]; then
                usage_error
            fi
            seen_cloud=1
            CLOUD=$2
            shift 2
            ;;
        --log-timezone)
            if [ "$seen_tz" -ne 0 ] || [ "$#" -lt 2 ]; then
                usage_error
            fi
            seen_tz=1
            LOG_TZ=$2
            shift 2
            ;;
        --force)
            if [ "$FORCE" -ne 0 ]; then
                usage_error
            fi
            FORCE=1
            shift
            ;;
        *)
            usage_error
            ;;
    esac
done
if [ "$seen_cloud" -eq 0 ]; then
    CLOUD=$DEFAULT_CLOUD
fi
# The script runs from / (cd above), so only absolute paths work. The message
# is static on purpose (the value is never echoed).
if [ "$seen_inventory" -ne 0 ] && [[ "$INVENTORY" != /* ]]; then
    # shellcheck disable=SC2016
    fail 2 '--inventory needs an absolute path, e.g. "$PWD/<file>"'
fi
readonly CLOUD FORCE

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

ANSIBLE_INVENTORY=$(resolve ansible-inventory)
SUDO=$(resolve sudo)
GETENT=$(resolve getent)
ID_CMD=$(resolve id)
PYTHON3=$(resolve python3)
readonly ANSIBLE_INVENTORY SUDO GETENT ID_CMD PYTHON3
check_trusted "$ANSIBLE_INVENTORY" ansible-inventory
check_trusted "$PYTHON3" python3
check_trusted "$SUDO" sudo
check_trusted "$GETENT" getent
check_trusted "$ID_CMD" id
# Ansible is only needed to read the zone of the nodes (no --log-timezone).
ANSIBLE=""
if [ "$seen_tz" -eq 0 ]; then
    ANSIBLE=$(resolve ansible)
    check_trusted "$ANSIBLE" ansible
fi
readonly ANSIBLE

# A filter run by the trusted python3: a regular file (not a symlink) that
# only its owner can change, in a directory that only its owner can change.
check_filter() {
    if [ -L "$1" ] || [ ! -f "$1" ] || [ ! -r "$1" ] ||
        ! not_group_other_writable "$1" ||
        ! not_group_other_writable "${1%/*}/"; then
        fail 1 "runtime/${1##*/} is missing or writable by group/other"
    fi
}
# The inventory filter sees the full listing.
check_filter "$FILTER"
if [ "$seen_tz" -eq 0 ]; then
    check_filter "$TZ_FILTER"
fi

# --- user checks -------------------------------------------------------------
uid=$("$ID_CMD" -u </dev/null) || fail 1 "cannot determine the current user"
uname=$("$ID_CMD" -un </dev/null) || fail 1 "cannot determine the current user"
if [[ ! "$uid" =~ ^[0-9]+$ ]]; then
    fail 1 "cannot determine the current user"
fi
if [ "$uid" = 0 ]; then
    fail 2 "must not be run as root; run it as the stack user"
fi
if [ "$uname" = "$AGENT_USER" ]; then
    fail 2 "must not be run as $AGENT_USER; run it as the stack user"
fi
readonly uid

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

# --- agent user and home from passwd -----------------------------------------
pwline=$("$GETENT" passwd "$AGENT_USER" </dev/null) ||
    fail 1 "user $AGENT_USER does not exist; run runtime/setup-runtime-user.sh first"
AGENT_HOME=$(passwd_home name "$pwline" "$AGENT_USER") ||
    fail 1 "unexpected passwd entry for $AGENT_USER"
readonly AGENT_HOME
readonly AGENT_PYTHON="$AGENT_HOME/venv/bin/python"

# --- inventory file (its path is never echoed when given as an argument) -----
if [ "$seen_inventory" -ne 0 ]; then
    if [ ! -f "$INVENTORY" ] || [ ! -r "$INVENTORY" ]; then
        fail 2 "--inventory file is missing, not a regular file or not readable"
    fi
    owner=$("$STAT" -L -c %u -- "$INVENTORY" 2>/dev/null) || owner=""
    if [ "$owner" != "$uid" ]; then
        fail 2 "--inventory file is not owned by the current user"
    fi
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
    INVENTORY=${found[0]}
    if [[ "$INVENTORY" =~ [[:cntrl:]] ]]; then
        fail 1 "the inventory path found has control characters; use --inventory PATH"
    fi
    owner=$("$STAT" -L -c %u -- "$INVENTORY" 2>/dev/null) || owner=""
    if [ ! -f "$INVENTORY" ] || [ ! -r "$INVENTORY" ] || [ "$owner" != "$uid" ]; then
        fail 1 "the inventory found is not a readable regular file owned by the current user; use --inventory PATH"
    fi
    say "inventory: $INVENTORY"
fi
readonly INVENTORY

# --- prerequisites, checked as the agent user ----------------------------------
as_agent() {
    "$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$@"
}

if ! as_agent /usr/bin/test -x "$AGENT_PYTHON" </dev/null; then
    fail 1 "$AGENT_PYTHON is missing or 'sudo -n /usr/sbin/runuser -u $AGENT_USER' is not allowed; run runtime/setup-runtime-user.sh first"
fi

# --- inventory listing: once, into a shell variable only ----------------------
# The exit codes of ansible-inventory and head are appended after a newline,
# so the listing itself keeps its trailing newlines. Nothing is written to a
# file (no here-string or here-document, which may use temporary files).
# Its stderr goes to a second pipe (fd 3, at most MAX_ERR_BYTES kept, the
# rest drained) whose cleaned first ERROR: line is appended as the last line
# (after an "E", so that line is never empty and never stripped);
# the listing and the exit codes go to the outer substitution through fd 4.
set +e
raw=$(
    {
        inventory_err=$(
            {
                LC_ALL="$ANSIBLE_LOCALE" "$ANSIBLE_INVENTORY" -i "$INVENTORY" --list </dev/null 2>&3 |
                    "$HEAD" -c "$((MAX_INPUT_BYTES + 1))"
                printf '\n%s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}"
            } 3>&1 >&4 | {
                "$HEAD" -c "$MAX_ERR_BYTES"
                "$CAT" >/dev/null
            }
        )
    } 4>&1
    printf '\nE%s' "$(ansible_error_line "$inventory_err")"
)
set -e
error_line=${raw##*$'\n'}
error_line=${error_line#E}
raw=${raw%$'\n'*}
statuses=${raw##*$'\n'}
listing=${raw%$'\n'*}
raw=""
if [ "${#listing}" -gt "$MAX_INPUT_BYTES" ]; then
    fail 1 "the ansible-inventory output is larger than 8 MiB"
fi
if [ "$statuses" != "0 0" ] || [ -z "$listing" ]; then
    if [ -n "$error_line" ]; then
        fail 1 "ansible-inventory --list failed: $error_line"
    fi
    fail 1 "ansible-inventory --list failed (no Ansible ERROR line)"
fi
error_line=""

# --- minimal inventory: filtered as the operator, before the user boundary ------
# Only group hosts/children and the ctlplane_ip host variable are kept; the
# passwords of the listing never reach the agent user. Same pipe and
# status-line technique as above: no file, no here-string.
set +e
raw=$(
    printf '%s' "$listing" |
        "$PYTHON3" -I -S "$FILTER" |
        "$HEAD" -c "$((MAX_INPUT_BYTES + 1))"
    printf '\n%s %s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}" "${PIPESTATUS[2]}"
)
set -e
listing=""
statuses=${raw##*$'\n'}
INVENTORY_JSON=${raw%$'\n'*}
raw=""
if [ "$statuses" != "0 0 0" ] || [ -z "$INVENTORY_JSON" ] ||
    [ "${#INVENTORY_JSON}" -gt "$MAX_INPUT_BYTES" ]; then
    fail 1 "the inventory filter failed; nothing sent to $AGENT_USER"
fi
readonly INVENTORY_JSON

# --- log time zone: given, or read from /etc/localtime of the nodes ---------------
# Without --log-timezone: the Controller and Compute* hosts that go into
# config.yaml (names checked by the filter, never another host) get one
# ad-hoc "stat /etc/localtime" from Ansible as the operator, over the
# inventory's own connection; no become option, no other module. TripleO containers
# mount the host /etc/localtime, so its zone is the zone of the logs. Any
# doubt (node unreachable, not a symlink, unknown or mixed zones) stops here:
# the zone is never guessed and never defaults to UTC.
TZ_HINT="cannot read the time zone of the nodes; nothing written; set it with --log-timezone TZ"
readonly TZ_HINT
if [ "$seen_tz" -eq 0 ]; then
    set +e
    raw=$(
        printf '%s' "$INVENTORY_JSON" |
            "$PYTHON3" -I -S "$TZ_FILTER" hosts |
            "$HEAD" -c "$((MAX_INPUT_BYTES + 1))"
        printf '\n%s %s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}" "${PIPESTATUS[2]}"
    )
    set -e
    statuses=${raw##*$'\n'}
    hosts=${raw%$'\n'*}
    raw=""
    hosts=${hosts%$'\n'}
    if [ "$statuses" != "0 0 0" ] ||
        [[ ! "$hosts" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,62}(,[A-Za-z0-9][A-Za-z0-9._-]{0,62})*$ ]]; then
        fail 1 "$TZ_HINT"
    fi
    commas=${hosts//[^,]/}
    node_count=$((${#commas} + 1))

    set +e
    raw=$(
        LC_ALL="$ANSIBLE_LOCALE" ANSIBLE_NOCOLOR=1 ANSIBLE_FORCE_COLOR=0 ANSIBLE_LOAD_CALLBACK_PLUGINS=0 \
            "$TIMEOUT" -k 10 "$ANSIBLE_TIMEOUT" \
            "$ANSIBLE" -i "$INVENTORY" --one-line -m ansible.builtin.stat \
            -a 'path=/etc/localtime get_checksum=false get_mime=false get_attributes=false' \
            "$hosts" </dev/null 2>/dev/null |
            "$HEAD" -c "$((MAX_ANSIBLE_BYTES + 1))"
        printf '\n%s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}"
    )
    set -e
    statuses=${raw##*$'\n'}
    stat_out=${raw%$'\n'*}
    raw=""
    if [ "${#stat_out}" -gt "$MAX_ANSIBLE_BYTES" ]; then
        fail 1 "the ansible output is larger than 4 MiB; $TZ_HINT"
    fi
    if [ "$statuses" != "0 0" ]; then
        fail 1 "ansible could not stat /etc/localtime on every node (unreachable, failed or timed out); $TZ_HINT"
    fi

    set +e
    raw=$(
        printf '%s' "$stat_out" |
            "$PYTHON3" -I -S "$TZ_FILTER" zone "$hosts" |
            "$HEAD" -c 1024
        printf '\n%s %s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}" "${PIPESTATUS[2]}"
    )
    set -e
    stat_out=""
    statuses=${raw##*$'\n'}
    zone=${raw%$'\n'*}
    raw=""
    zone=${zone%$'\n'}
    if [ "$statuses" != "0 0 0" ] ||
        [[ ! "$zone" =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+){0,2}$ ]]; then
        fail 1 "$TZ_HINT"
    fi
    LOG_TZ=$zone
    say "log_timezone: $LOG_TZ (from /etc/localtime on $node_count nodes)"
fi
readonly LOG_TZ

WRITER_ARGS=(--cloud "$CLOUD" --log-timezone "$LOG_TZ")
readonly WRITER_ARGS

# Run the config writer as the agent user with the minimal inventory on stdin;
# returns the writer's exit code mapped to 0, 1 or 2.
run_writer() {
    local rc
    set +e
    printf '%s' "$INVENTORY_JSON" |
        as_agent "$AGENT_PYTHON" -I -m ostack_agent.config_writer "$@"
    rc=${PIPESTATUS[1]}
    set -e
    case "$rc" in
        0 | 2) return "$rc" ;;
        *) return 1 ;;
    esac
}

# --- compare with the existing config.yaml (read only, as the agent user) ----------
# "config_writer check" renders the same bytes as preview/write and prints
# exactly one word: absent, unchanged or differs. Anything else fails closed.
# Its stdout is kept in a variable (at most 64 bytes); its stderr (fixed
# writer lines) passes through.
set +e
raw=$(
    printf '%s' "$INVENTORY_JSON" |
        as_agent "$AGENT_PYTHON" -I -m ostack_agent.config_writer check "${WRITER_ARGS[@]}" |
        "$HEAD" -c 64
    printf '\n%s %s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}" "${PIPESTATUS[2]}"
)
set -e
statuses=${raw##*$'\n'}
state=${raw%$'\n'*}
raw=""
case "$statuses" in
    "0 0 0") ;;
    "0 2 0") fail 2 "cannot compare with the existing config.yaml; nothing written" ;;
    *) fail 1 "cannot compare with the existing config.yaml; nothing written" ;;
esac
case "$state" in
    $'absent\n') ;;
    $'unchanged\n')
        say "$CONFIG_DISPLAY unchanged; nothing to write"
        exit 0
        ;;
    $'differs\n')
        if [ "$FORCE" -eq 0 ]; then
            fail 1 "$CONFIG_DISPLAY exists with other content; nothing written; rerun with --force to replace it (the old file is backed up first)"
        fi
        ;;
    *) fail 1 "unexpected answer from the config writer check; nothing written" ;;
esac
state=""

# --- preview -------------------------------------------------------------------
rc=0
run_writer preview "${WRITER_ARGS[@]}" || rc=$?
if [ "$rc" -ne 0 ]; then
    fail "$rc" "preview failed; nothing written"
fi

# --- confirmation on the terminal ----------------------------------------------
if [ ! -t 0 ]; then
    fail 1 "stdin is not a terminal; the confirmation needs one; not written"
fi
printf 'Write this to %s? [y/N] ' "$CONFIG_DISPLAY" >&2
answer=""
if ! IFS= read -r answer; then
    printf '\n' >&2
    fail 1 "not written"
fi
case "${answer,,}" in
    y | yes) ;;
    *) fail 1 "not written" ;;
esac

# --- write: the same bytes as the preview ---------------------------------------
WRITE_ARGS=(write "${WRITER_ARGS[@]}")
if [ "$FORCE" -ne 0 ]; then
    WRITE_ARGS+=(--force)
fi
rc=0
run_writer "${WRITE_ARGS[@]}" || rc=$?
if [ "$rc" -ne 0 ]; then
    fail "$rc" "write failed"
fi
