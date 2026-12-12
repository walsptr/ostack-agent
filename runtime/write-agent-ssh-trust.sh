#!/bin/bash
# write-agent-ssh-trust.sh: add the ed25519 host keys of the TripleO nodes to
# ~/.ssh/known_hosts of ostack-agent and write its managed ~/.ssh/config
# block, after a preview and a y/N confirmation.
#
# Run by a human operator as the stack user on the director, e.g.:
#     runtime/write-agent-ssh-trust.sh [--inventory PATH]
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
#     and cut to 300 characters. Its JSON holds passwords: it is kept in a shell
#     variable only (at most 8 MiB), never written to a file and never printed
#   - strips that JSON, still as the operator, with the trusted system python3
#     ("python3 -I -S runtime/minimize-inventory.py", next to this script)
#     and maps it with "python3 -I -S runtime/node-host-keys.py targets" to
#     one line "host=ctlplane_ip,..." of the Controller and Compute* nodes
#   - reads /etc/ssh/ssh_host_ed25519_key.pub of exactly those hosts with one
#     ad-hoc "ansible -i INVENTORY --one-line -m ansible.builtin.slurp -a
#     src=/etc/ssh/ssh_host_ed25519_key.pub HOSTS" as the operator, over the
#     inventory's own already trusted connection (from PATH, trusted;
#     LC_ALL=C.UTF-8, under timeout, stdin /dev/null, stderr discarded,
#     output at most 4 MiB, no become option, no other module). The keys
#     are never scanned from the
#     network (no key scan, no trust on first use)
#   - "node-host-keys.py keys TARGETS" checks that output and prints one line
#     "<ctlplane_ip> ssh-ed25519 <base64>" per node; any doubt (a node
#     unreachable or failed, missing, not one valid ed25519 key): exit 1,
#     nothing is sent to ostack-agent
#   - pipes these lines to "python -I -m ostack_agent.ssh_writer check" run as
#     ostack-agent (read only): "unchanged" (known_hosts and the managed config
#     block already hold exactly these bytes) prints one line and exits 0
#     without a preview or a prompt (stdin is never read, no terminal needed);
#     "differs" goes on; a conflict, a writer error or any other answer stops
#     here (fail closed), nothing written
#   - pipes these lines to "python -I -m ostack_agent.ssh_writer preview" run
#     as ostack-agent (sudo -n /usr/sbin/runuser -u ostack-agent; a root-only
#     sudo rule such as the TripleO default for stack is enough) and shows
#     the keys to add and the managed block. A conflict (another key or
#     another Host/Match entry for a node address) stops here, without a
#     prompt: a human checks it (the writer never replaces a key)
#   - asks for confirmation on the terminal (stdin must be a TTY); only y or
#     yes continues. Then pipes the same bytes to "... ssh_writer write",
#     which updates ~ostack-agent/.ssh/known_hosts and ~ostack-agent/.ssh/config
#     (mode 600, atomic, a backup of a changed file first)
#
# Root is only used through "sudo -n /usr/sbin/runuser -u ostack-agent"; the
# script itself opens no path in the agent's home.
#
# Exit codes: 0 written or already up to date, 1 failed or not confirmed
# (missing prerequisite, inventory not found or ambiguous, ansible-inventory or
# ansible failed, timed out or too large, a filter missing, untrusted or
# failed, check or preview failed or found a conflict, write failed, no
# terminal, answer other than y/yes), 2 usage error (including an unusable
# --inventory file) or wrong user (root or ostack-agent). A failing ssh writer
# check or write passes its exit code (1 or 2) on; any failed preview is exit
# 1.
set +x
set -euo pipefail
umask 077
export LC_ALL=C
# The filters live next to this script (symlinks resolved); found before the
# cd below, as the script may be started with a relative path.
SCRIPT_REAL=$(/usr/bin/readlink -f -- "${BASH_SOURCE[0]}") || SCRIPT_REAL=""
cd /

readonly AGENT_USER=ostack-agent
readonly STAT=/usr/bin/stat
readonly READLINK=/usr/bin/readlink
readonly HEAD=/usr/bin/head
readonly CAT=/usr/bin/cat
# Ansible (ansible-core 2.14 and later) refuses to run unless the locale
# encoding is UTF-8; the script body keeps LC_ALL=C (byte semantics), only
# each ansible-inventory/ansible call gets this locale.
readonly ANSIBLE_LOCALE=C.UTF-8
readonly MAX_ERR_BYTES=65536
readonly TIMEOUT=/usr/bin/timeout
readonly MAX_INPUT_BYTES=$((8 * 1024 * 1024))
readonly MAX_ANSIBLE_BYTES=$((4 * 1024 * 1024))
readonly MAX_KEYS_BYTES=$((1024 * 1024))
readonly ANSIBLE_TIMEOUT=300
readonly SSH_DISPLAY="~$AGENT_USER/.ssh/known_hosts and ~$AGENT_USER/.ssh/config"
# shellcheck disable=SC2088 # literal text shown to the operator
readonly INVENTORY_GLOB_HINT="~/overcloud-deploy/*/tripleo-ansible-inventory.yaml"
if [[ "$SCRIPT_REAL" != /* ]]; then
    printf 'write-agent-ssh-trust: cannot find the directory of this script\n' >&2
    exit 1
fi
readonly FILTER="${SCRIPT_REAL%/*}/minimize-inventory.py"
readonly KEYS_FILTER="${SCRIPT_REAL%/*}/node-host-keys.py"
readonly NAME_ADDR='[A-Za-z0-9][A-Za-z0-9._-]{0,62}=[0-9A-Fa-f:.]{2,45}'
readonly TARGETS_RE="^$NAME_ADDR(,$NAME_ADDR)*$"
readonly KEYS_RE=$'^([0-9A-Fa-f:.]{2,45} ssh-ed25519 [A-Za-z0-9+/]{68}\n)+$'

say() {
    printf '%s\n' "$*"
}

fail() {
    local code=$1
    shift
    printf 'write-agent-ssh-trust: %s\n' "$*" >&2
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
    say "usage: write-agent-ssh-trust.sh [--inventory PATH] | -h | --help"
    say "Run as the stack user on the director. Reads the ed25519 host key of every"
    say "Controller and Compute node from /etc/ssh/ssh_host_ed25519_key.pub with one"
    say "ad-hoc Ansible slurp (as you, no become; never a network key scan), shows the"
    say "known_hosts entries and the ssh config block of $AGENT_USER it builds and,"
    say "after you answer y, writes $SSH_DISPLAY."
    say "--inventory PATH: absolute path of the inventory (default: the only"
    say "  $INVENTORY_GLOB_HINT)."
    say "A conflicting key or Host entry stops before the confirmation; it is never"
    say "replaced. The confirmation needs a terminal; there is no option to skip it."
    say "Exit codes: 0 written, 1 failed or not confirmed, 2 usage error or wrong user."
}

usage_error() {
    fail 2 "invalid arguments (see --help)"
}

# --- arguments (values are never echoed back) -------------------------------
INVENTORY=""
seen_inventory=0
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
        *)
            usage_error
            ;;
    esac
done
# The script runs from / (cd above), so only absolute paths work. The message
# is static on purpose (the value is never echoed).
if [ "$seen_inventory" -ne 0 ] && [[ "$INVENTORY" != /* ]]; then
    # shellcheck disable=SC2016
    fail 2 '--inventory needs an absolute path, e.g. "$PWD/<file>"'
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

ANSIBLE_INVENTORY=$(resolve ansible-inventory)
ANSIBLE=$(resolve ansible)
SUDO=$(resolve sudo)
GETENT=$(resolve getent)
ID_CMD=$(resolve id)
PYTHON3=$(resolve python3)
readonly ANSIBLE_INVENTORY ANSIBLE SUDO GETENT ID_CMD PYTHON3
check_trusted "$ANSIBLE_INVENTORY" ansible-inventory
check_trusted "$ANSIBLE" ansible
check_trusted "$PYTHON3" python3
check_trusted "$SUDO" sudo
check_trusted "$GETENT" getent
check_trusted "$ID_CMD" id

# A filter run by the trusted python3: a regular file (not a symlink) that
# only its owner can change, in a directory that only its owner can change.
check_filter() {
    if [ -L "$1" ] || [ ! -f "$1" ] || [ ! -r "$1" ] ||
        ! not_group_other_writable "$1" ||
        ! not_group_other_writable "${1%/*}/"; then
        fail 1 "runtime/${1##*/} is missing or writable by group/other"
    fi
}
check_filter "$FILTER"
check_filter "$KEYS_FILTER"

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
# The exit codes of the pipe are appended after a newline, so the output
# itself keeps its trailing newlines. Nothing is written to a file (no
# here-string or here-document, which may use temporary files).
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

# --- targets: minimal inventory -> "host=ctlplane_ip,...", as the operator --------
# The passwords of the listing never leave this shell: only the filters run
# by the trusted python3 see it, and only host names and addresses come out.
set +e
raw=$(
    printf '%s' "$listing" |
        "$PYTHON3" -I -S "$FILTER" |
        "$PYTHON3" -I -S "$KEYS_FILTER" targets |
        "$HEAD" -c "$((MAX_INPUT_BYTES + 1))"
    printf '\n%s %s %s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}" "${PIPESTATUS[2]}" "${PIPESTATUS[3]}"
)
set -e
listing=""
statuses=${raw##*$'\n'}
targets=${raw%$'\n'*}
raw=""
targets=${targets%$'\n'}
if [ "$statuses" != "0 0 0 0" ] || [[ ! "$targets" =~ $TARGETS_RE ]]; then
    fail 1 "cannot list the Controller and Compute nodes of the inventory; nothing sent to $AGENT_USER"
fi
readonly targets

# Host names for Ansible: the names of "targets", in the same order.
hosts=""
rest=$targets
while :; do
    item=${rest%%,*}
    hosts+="${hosts:+,}${item%%=*}"
    if [[ "$rest" != *,* ]]; then
        break
    fi
    rest=${rest#*,}
done
readonly hosts
commas=${hosts//[^,]/}
readonly node_count=$((${#commas} + 1))

# --- host keys: one ad-hoc slurp as the operator -----------------------------------
# Only /etc/ssh/ssh_host_ed25519_key.pub (mode 0644, no become) of the hosts
# above, over the inventory's own connection; no other module, no extra vars.
KEYS_HINT="cannot read the host keys of the nodes; nothing sent to $AGENT_USER"
readonly KEYS_HINT
set +e
raw=$(
    LC_ALL="$ANSIBLE_LOCALE" ANSIBLE_NOCOLOR=1 ANSIBLE_FORCE_COLOR=0 ANSIBLE_LOAD_CALLBACK_PLUGINS=0 \
        "$TIMEOUT" -k 10 "$ANSIBLE_TIMEOUT" \
        "$ANSIBLE" -i "$INVENTORY" --one-line -m ansible.builtin.slurp \
        -a 'src=/etc/ssh/ssh_host_ed25519_key.pub' \
        "$hosts" </dev/null 2>/dev/null |
        "$HEAD" -c "$((MAX_ANSIBLE_BYTES + 1))"
    printf '\n%s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}"
)
set -e
statuses=${raw##*$'\n'}
slurp_out=${raw%$'\n'*}
raw=""
if [ "${#slurp_out}" -gt "$MAX_ANSIBLE_BYTES" ]; then
    fail 1 "the ansible output is larger than 4 MiB; $KEYS_HINT"
fi
if [ "$statuses" != "0 0" ]; then
    fail 1 "ansible could not read the host key of every node (unreachable, failed or timed out); $KEYS_HINT"
fi

set +e
raw=$(
    printf '%s' "$slurp_out" |
        "$PYTHON3" -I -S "$KEYS_FILTER" keys "$targets" |
        "$HEAD" -c "$((MAX_KEYS_BYTES + 1))"
    printf '\n%s %s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}" "${PIPESTATUS[2]}"
)
set -e
slurp_out=""
statuses=${raw##*$'\n'}
KEYS=${raw%$'\n'*}
raw=""
if [ "$statuses" != "0 0 0" ] || [ "${#KEYS}" -gt "$MAX_KEYS_BYTES" ] ||
    [[ ! "$KEYS" =~ $KEYS_RE ]]; then
    fail 1 "$KEYS_HINT"
fi
readonly KEYS
say "host keys: $node_count nodes (ed25519, read from /etc/ssh/ssh_host_ed25519_key.pub with Ansible slurp)"

# Run the ssh writer as the agent user with the key lines on stdin; returns
# the writer's exit code mapped to 0, 1 or 2.
run_writer() {
    local rc
    set +e
    printf '%s' "$KEYS" |
        as_agent "$AGENT_PYTHON" -I -m ostack_agent.ssh_writer "$1"
    rc=${PIPESTATUS[1]}
    set -e
    case "$rc" in
        0 | 2) return "$rc" ;;
        *) return 1 ;;
    esac
}

# --- compare with ~/.ssh (read only, as the agent user) -----------------------------
# "ssh_writer check" builds the same plan as preview/write and prints exactly
# one word: unchanged or differs. Anything else fails closed. Its stdout is
# kept in a variable (at most 64 bytes); its stderr (fixed writer lines, the
# conflicts) passes through.
set +e
raw=$(
    printf '%s' "$KEYS" |
        as_agent "$AGENT_PYTHON" -I -m ostack_agent.ssh_writer check |
        "$HEAD" -c 64
    printf '\n%s %s %s' "${PIPESTATUS[0]}" "${PIPESTATUS[1]}" "${PIPESTATUS[2]}"
)
set -e
statuses=${raw##*$'\n'}
state=${raw%$'\n'*}
raw=""
case "$statuses" in
    "0 0 0") ;;
    "0 2 0") fail 2 "check failed; nothing written" ;;
    *) fail 1 "check failed or found a conflict; nothing written" ;;
esac
case "$state" in
    $'unchanged\n')
        say "ssh trust: $SSH_DISPLAY already up to date; nothing written"
        exit 0
        ;;
    $'differs\n') ;;
    *) fail 1 "unexpected answer from the ssh writer check; nothing written" ;;
esac
state=""

# --- preview (a conflict stops here, without a prompt) ------------------------------
if ! run_writer preview; then
    fail 1 "preview failed or found a conflict; nothing written"
fi

# --- confirmation on the terminal ---------------------------------------------------
if [ ! -t 0 ]; then
    fail 1 "stdin is not a terminal; the confirmation needs one; not written"
fi
printf 'Write this to %s? [y/N] ' "$SSH_DISPLAY" >&2
answer=""
if ! IFS= read -r answer; then
    printf '\n' >&2
    fail 1 "not written"
fi
case "${answer,,}" in
    y | yes) ;;
    *) fail 1 "not written" ;;
esac

# --- write: the same bytes as the preview --------------------------------------------
rc=0
run_writer write || rc=$?
if [ "$rc" -ne 0 ]; then
    fail "$rc" "write failed"
fi
