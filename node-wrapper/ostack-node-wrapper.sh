#!/bin/bash -p
# ostack-node-wrapper: read-only SSH ForceCommand wrapper for ostack-agent.
#
# The only input is the SSH_ORIGINAL_COMMAND environment variable set by sshd.
# It is validated against a strict character allowlist, split into plain
# words (no eval, no glob, no variable expansion) and dispatched to a fixed
# set of read-only commands. Log files are resolved from a fixed service
# table, never from a path supplied by the caller.
#
# Protocol (version 1):
#   version                       print "ostack-node-wrapper 1"
#   list-services                 print allowlisted service names, one per line
#   tail <service> [N]            last N lines of the service log (default 500, 1..5000)
#   grep-req <service> <req-id>   lines containing req-id (case-insensitive), max 2000
#   check <uptime|df|free>        uptime, df -hPl (10 s timeout), free -m
#
# Exit codes: 0 ok, 1 log not available or command failed, 2 rejected request.
set -euo pipefail
set -f
export PATH=/usr/sbin:/usr/bin
export LC_ALL=C
umask 077

readonly LOG_ROOT=/var/log/containers
readonly VERSION=1
readonly MAX_INPUT=256
readonly DEFAULT_LINES=500
readonly MAX_LINES=5000
readonly MAX_MATCHES=2000

readonly SERVICES=(
    nova-api
    nova-compute
    nova-conductor
    nova-scheduler
    placement-api
    neutron-server
    keystone
    glance-api
    cinder-api
    cinder-scheduler
    cinder-volume
)

reject() {
    # Never echo caller input back.
    echo "ostack-node-wrapper: request rejected: $1" >&2
    exit 2
}

fail() {
    echo "ostack-node-wrapper: $1" >&2
    exit 1
}

# Fixed service -> log file table. Only the current file, no rotations.
service_log() {
    case "$1" in
        nova-api) echo "$LOG_ROOT/nova/nova-api.log" ;;
        nova-compute) echo "$LOG_ROOT/nova/nova-compute.log" ;;
        nova-conductor) echo "$LOG_ROOT/nova/nova-conductor.log" ;;
        nova-scheduler) echo "$LOG_ROOT/nova/nova-scheduler.log" ;;
        placement-api) echo "$LOG_ROOT/placement/placement-api.log" ;;
        neutron-server) echo "$LOG_ROOT/neutron/server.log" ;;
        keystone) echo "$LOG_ROOT/keystone/keystone.log" ;;
        glance-api) echo "$LOG_ROOT/glance/api.log" ;;
        cinder-api) echo "$LOG_ROOT/cinder/cinder-api.log" ;;
        cinder-scheduler) echo "$LOG_ROOT/cinder/scheduler.log" ;;
        cinder-volume) echo "$LOG_ROOT/cinder/volume.log" ;;
        *) return 1 ;;
    esac
}

# Resolve a service name to a readable regular log file or exit.
readable_log() {
    local file
    file="$(service_log "$1")" || reject "unknown service"
    if [[ -L "$file" || ! -f "$file" || ! -r "$file" ]]; then
        fail "log not available"
    fi
    echo "$file"
}

input="${SSH_ORIGINAL_COMMAND-}"

if [[ -z "$input" ]]; then
    reject "empty command"
fi
if (( ${#input} > MAX_INPUT )); then
    reject "command too long"
fi
# Words of [A-Za-z0-9._-] separated by exactly one space; no leading or
# trailing space. LC_ALL=C keeps the ranges ASCII-only.
if [[ ! "$input" =~ ^[A-Za-z0-9._-]+(\ [A-Za-z0-9._-]+)*$ ]]; then
    reject "invalid characters or spacing"
fi
if [[ "$input" == *..* ]]; then
    reject "invalid token"
fi

IFS=' ' read -r -a args <<< "$input"
for word in "${args[@]}"; do
    if [[ "$word" == -* ]]; then
        reject "invalid token"
    fi
done

cmd="${args[0]}"
argc=$(( ${#args[@]} - 1 ))

case "$cmd" in
    version)
        (( argc == 0 )) || reject "unexpected arguments"
        echo "ostack-node-wrapper $VERSION"
        ;;
    list-services)
        (( argc == 0 )) || reject "unexpected arguments"
        printf '%s\n' "${SERVICES[@]}"
        ;;
    tail)
        (( argc == 1 || argc == 2 )) || reject "usage: tail <service> [N]"
        lines="$DEFAULT_LINES"
        if (( argc == 2 )); then
            [[ "${args[2]}" =~ ^[1-9][0-9]{0,3}$ ]] || reject "invalid line count"
            (( 10#${args[2]} <= MAX_LINES )) || reject "invalid line count"
            lines="${args[2]}"
        fi
        file="$(readable_log "${args[1]}")"
        tail -n "$lines" -- "$file" || fail "read failed"
        ;;
    grep-req)
        (( argc == 2 )) || reject "usage: grep-req <service> <req-id>"
        hex='[0-9a-fA-F]'
        req_re="^req-${hex}{8}-${hex}{4}-${hex}{4}-${hex}{4}-${hex}{12}$"
        [[ "${args[2]}" =~ $req_re ]] || reject "invalid request id"
        file="$(readable_log "${args[1]}")"
        rc=0
        grep -a -i -F -m "$MAX_MATCHES" -e "${args[2]}" -- "$file" || rc=$?
        # grep exits 1 when nothing matched: that is a valid empty answer.
        if (( rc > 1 )); then
            fail "read failed"
        fi
        ;;
    check)
        (( argc == 1 )) || reject "usage: check <uptime|df|free>"
        case "${args[1]}" in
            uptime) uptime ;;
            df) timeout 10 df -hPl || fail "check failed" ;;
            free) free -m ;;
            *) reject "unknown check" ;;
        esac
        ;;
    *)
        reject "unknown command"
        ;;
esac
