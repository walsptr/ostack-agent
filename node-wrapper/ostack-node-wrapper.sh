#!/bin/bash -p
# ostack-node-wrapper: read-only SSH ForceCommand wrapper for ostack-agent.
#
# The only input is the SSH_ORIGINAL_COMMAND environment variable set by sshd.
# It is validated against a strict character allowlist, split into plain
# words (no eval, no glob, no variable expansion) and dispatched to a fixed
# set of read-only commands. Log files are resolved from a fixed service
# table, never from a path supplied by the caller. External binaries used by
# the control plane checks are absolute readonly constants with fixed argv.
#
# Protocol (version 2):
#   version                       print "ostack-node-wrapper 2"
#   list-services                 print allowlisted service names, one per line
#   tail <service> [N]            last N lines of the service log (default 500, 1..5000);
#                                 when the current log has fewer than N lines, the
#                                 rest comes from the rotated <log>.1 (plain, if
#                                 present), printed first; never more than N in total
#   grep-req <service> <req-id>   lines containing req-id (case-insensitive) from the
#                                 rotated <log>.1 (plain, if present) then the current
#                                 log, max 2000 in total (current log has priority)
#   check <uptime|df|free>        uptime, df -hPl (10 s timeout), free -m
#   cp pacemaker                  sudo -n crm_mon --one-shot --inactive
#   cp containers                 sudo -n podman ps --all --format '{{.Names}}|{{.Status}}'
#                                 (one exact-argv sudoers rule per cp check, nothing else)
#   (both cp checks run under timeout -k 5 15; their stderr is discarded and
#   NUL bytes are stripped from their output)
#
# Exit codes: 0 ok, 1 log not available or command failed, 2 rejected request.
set -euo pipefail
set -f
export PATH=/usr/sbin:/usr/bin
export LC_ALL=C
umask 077

readonly LOG_ROOT=/var/log/containers
readonly VERSION=2
readonly CRM_MON=/usr/sbin/crm_mon
readonly SUDO=/usr/bin/sudo
readonly PODMAN=/usr/bin/podman
readonly TR=/usr/bin/tr
# Names and status only: COMMAND, Labels and Mounts may carry secrets.
readonly PODMAN_FORMAT='{{.Names}}|{{.Status}}'
readonly CP_TIMEOUT=15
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
    libvirt
    ovn-controller
    ovn-metadata-agent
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

# Print captured output unchanged (it was read with one sentinel character
# appended so trailing newlines survive command substitution).
emit() {
    printf '%s' "${1%x}"
}

# Fixed service -> log file table (current file). tail and grep-req also
# read the same path with a fixed ".1" suffix; compressed or older rotations
# are never read.
service_log() {
    case "$1" in
        nova-api) echo "$LOG_ROOT/nova/nova-api.log" ;;
        nova-compute) echo "$LOG_ROOT/nova/nova-compute.log" ;;
        nova-conductor) echo "$LOG_ROOT/nova/nova-conductor.log" ;;
        nova-scheduler) echo "$LOG_ROOT/nova/nova-scheduler.log" ;;
        placement-api) echo "$LOG_ROOT/placement/placement.log" ;;
        neutron-server) echo "$LOG_ROOT/neutron/server.log" ;;
        keystone) echo "$LOG_ROOT/keystone/keystone.log" ;;
        glance-api) echo "$LOG_ROOT/glance/api.log" ;;
        cinder-api) echo "$LOG_ROOT/cinder/cinder-api.log" ;;
        cinder-scheduler) echo "$LOG_ROOT/cinder/scheduler.log" ;;
        cinder-volume) echo "$LOG_ROOT/cinder/volume.log" ;;
        # Compute node logs. libvirt and ovn-controller carry no request ids
        # (the client refuses --req-id for them; grep-req stays allowed so the
        # protocol is uniform); ovn-metadata-agent logs via oslo.log.
        # RHOSP 17.1 runs the modular libvirt daemons: virtqemud, not libvirtd.
        libvirt) echo "$LOG_ROOT/libvirt/virtqemud.log" ;;
        ovn-controller) echo "$LOG_ROOT/openvswitch/ovn-controller.log" ;;
        ovn-metadata-agent) echo "$LOG_ROOT/neutron/ovn-metadata-agent.log" ;;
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
        rotated="$file.1"
        # Count the lines of the current file's tail first (sed counts an
        # unterminated last line too and keeps NUL bytes out of bash).
        count="$(tail -n "$lines" -- "$file" | sed -n '$=')" || fail "read failed"
        count="${count:-0}"
        [[ "$count" =~ ^[0-9]+$ ]] || fail "read failed"
        count=$(( 10#$count ))
        if (( count >= lines )); then
            # Enough lines: the rotated file is never read (unchanged output).
            tail -n "$lines" -- "$file" || fail "read failed"
        else
            # Fewer lines (e.g. the file was just rotated): fill the rest from
            # the plain rotated <log>.1 first (chronological order). An unsafe
            # or missing rotated file (symlink, not a regular file, unreadable)
            # is silently skipped. awk 1 adds a missing final newline (and
            # keeps every other byte) so its last line never joins the first
            # line of the current file.
            if [[ ! -L "$rotated" && -f "$rotated" && -r "$rotated" ]]; then
                tail -n "$(( lines - count ))" -- "$rotated" | awk 1 || fail "read failed"
            fi
            # The count taken above caps the current part, so the total stays
            # within N lines even if the current file grows meanwhile.
            if (( count > 0 )); then
                tail -n "$count" -- "$file" || fail "read failed"
            fi
        fi
        ;;
    grep-req)
        (( argc == 2 )) || reject "usage: grep-req <service> <req-id>"
        hex='[0-9a-fA-F]'
        req_re="^req-${hex}{8}-${hex}{4}-${hex}{4}-${hex}{4}-${hex}{12}$"
        [[ "${args[2]}" =~ $req_re ]] || reject "invalid request id"
        req="${args[2]}"
        file="$(readable_log "${args[1]}")"
        rotated="$file.1"
        # grep exits 1 when nothing matched: that is a valid empty answer.
        # The current file has priority: count its matches (capped) first,
        # then fill the remaining quota from the rotated file. Output is in
        # chronological order: rotated file first, then the current file.
        rc=0
        current="$(grep -a -i -F -c -m "$MAX_MATCHES" -e "$req" -- "$file")" || rc=$?
        if (( rc > 1 )) || [[ ! "$current" =~ ^[0-9]+$ ]]; then
            fail "read failed"
        fi
        current=$(( 10#$current ))
        remaining=$(( MAX_MATCHES - current ))
        # An unsafe or missing rotated file (symlink, not a regular file,
        # unreadable) is silently skipped so the current file is still searched.
        if (( remaining > 0 )) && [[ ! -L "$rotated" && -f "$rotated" && -r "$rotated" ]]; then
            rc=0
            grep -a -h -i -F -m "$remaining" -e "$req" -- "$rotated" || rc=$?
            if (( rc > 1 )); then
                fail "read failed"
            fi
        fi
        # -m uses the count taken above so the total stays within
        # MAX_MATCHES even if the current file grows meanwhile.
        if (( current > 0 )); then
            rc=0
            grep -a -h -i -F -m "$current" -e "$req" -- "$file" || rc=$?
            if (( rc > 1 )); then
                fail "read failed"
            fi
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
    cp)
        (( argc == 1 )) || reject "usage: cp <pacemaker|containers>"
        # Output is buffered so a failed check prints nothing on stdout.
        # NUL bytes are stripped inside the substitution (bash would warn
        # about them on stderr); pipefail still reports a tool failure.
        case "${args[1]}" in
            pacemaker)
                out="$(timeout -k 5 "$CP_TIMEOUT" "$SUDO" -n "$CRM_MON" --one-shot --inactive \
                    2>/dev/null | "$TR" -d '\000' && printf x)" || fail "check failed"
                emit "$out"
                ;;
            containers)
                out="$(timeout -k 5 "$CP_TIMEOUT" "$SUDO" -n "$PODMAN" ps --all --format "$PODMAN_FORMAT" \
                    2>/dev/null | "$TR" -d '\000' && printf x)" || fail "check failed"
                emit "$out"
                ;;
            *) reject "unknown check" ;;
        esac
        ;;
    *)
        reject "unknown command"
        ;;
esac
