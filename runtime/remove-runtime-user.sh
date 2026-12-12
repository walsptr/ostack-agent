#!/bin/bash
# remove-runtime-user.sh: remove the dedicated OS user ostack-agent created by
# setup-runtime-user.sh, together with its home and the published public key
# directory and the Claude CLI temporary directories of its uid in /tmp. Run
# by a human as root, e.g.
# "sudo runtime/remove-runtime-user.sh", after
# "runtime/create-reader-credential.sh --revoke" (run as stack) has deleted
# the reader application credential and the agent's clouds.yaml entry.
#
# The user name and every path are fixed constants: no option or environment
# variable can select another user or path. There is no --yes: the removal
# is confirmed by one stdin line equal to the user name (the line may come
# from a pipe, which only root can do anyway).
#
# Order:
#   1. checks, before any change (each stops with exit 1 "nothing was
#      changed"): the passwd entry of ostack-agent must have a uid >= 1000
#      (never 0, never a system user) and the home /home/ostack-agent, which
#      must not be a symlink; no process may run as the user (pgrep -u);
#      /var/lib/ostack-agent, when present, must be a root-owned directory
#      (not a symlink) holding nothing but the regular file ostack-ro.pub.
#      When the user exists, the two fixed Claude CLI paths /tmp/claude-<uid>
#      (uid from the checked passwd entry) and /tmp/cc-socks are looked at:
#      absent is skipped; a symlink, not a directory or not owned by that uid
#      is never removed and only named as "not removed" in the summary (it
#      does not stop the script). When the user does not exist, /tmp is
#      never touched.
#   2. neither the user nor /var/lib/ostack-agent exists: "nothing to
#      remove", exit 0, no prompt. Only the directory exists: only the
#      directory is offered for removal.
#   3. a fixed summary of what is removed and what is not touched, then one
#      line is read from stdin; it must be exactly "ostack-agent" (anything
#      else, including EOF, stops with exit 1 "nothing was changed"). The
#      answer is never echoed.
#   4. userdel --remove -- ostack-agent (never --force), which also removes
#      the home and the mail spool /var/spool/mail/ostack-agent; on failure
#      (including exit 12: user removed but not its home) exit 1 and
#      /var/lib/ostack-agent and /tmp are kept. Then each /tmp directory
#      that passed the checks is checked again (a directory, not a symlink,
#      owned by the stored uid) and removed with
#      rm -rf --one-file-system -- <path> (the only recursive rm, for these
#      two fixed paths only; rm never follows symlinks inside). Then rm -f --
#      the public key copy and rmdir -- /var/lib/ostack-agent (never a
#      recursive rm).
#
# Never touched: the Keystone user and application credential (use
# create-reader-credential.sh --revoke), the nodes (node-wrapper/uninstall.yml)
# and /home/stack.
#
# Options: -h|--help prints usage. Any other argument is a usage error; no
# argument value is ever echoed.
#
# Exit codes: 0 removed or nothing to remove, 1 stopped for safety, not
# confirmed or a removal step failed, 2 usage error or not run as root.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin
export LC_ALL=C
umask 077

readonly AGENT_USER=ostack-agent
readonly AGENT_HOME=/home/ostack-agent
readonly PUB_DIR=/var/lib/ostack-agent
readonly PUB_FILE="$PUB_DIR/ostack-ro.pub"
# Parent of the Claude CLI temporary directories claude-<uid> and cc-socks.
readonly TMP_ROOT=/tmp
# Lowest uid of a regular user; setup-runtime-user.sh never creates a system
# user, so a lower uid is not ours.
readonly MIN_UID=1000

say() {
    printf '%s\n' "$*"
}

fail() {
    local code=$1
    shift
    printf 'remove-runtime-user: %s\n' "$*" >&2
    exit "$code"
}

# Stop before any change.
refuse() {
    fail 1 "$*; nothing was changed"
}

usage() {
    say "usage: remove-runtime-user.sh [-h|--help]"
    say "Run as root. Removes the OS user $AGENT_USER, its private group, its home"
    say "$AGENT_HOME, $PUB_DIR and its Claude CLI directories $TMP_ROOT/claude-<uid>"
    say "and $TMP_ROOT/cc-socks (only when owned by its uid), after typing the user"
    say "name to confirm."
    say "Run runtime/create-reader-credential.sh --revoke (as stack) first."
    say "Never touches the Keystone user or credential, the nodes or /home/stack."
}

parse_args() {
    if [ "$#" -eq 0 ]; then
        return
    fi
    if [ "$#" -eq 1 ]; then
        case "$1" in
            -h | --help)
                usage
                exit 0
                ;;
        esac
    fi
    fail 2 "unknown argument; see --help"
}

check_root() {
    [ "$(id -u)" = 0 ] || fail 2 "must be run as root"
}

USER_PRESENT=0
DIR_PRESENT=0
# Numeric uid of the checked passwd entry (decimal, no leading zero).
AGENT_UID=
# /tmp directories that passed the checks / that are kept.
TMP_DIRS=()
TMP_KEPT=()

# The passwd entry of the user: absent, or ours (uid >= MIN_UID, fixed home,
# home not a symlink, no running process).
check_user() {
    local entry rc=0 name uid home
    entry=$(getent passwd -- "$AGENT_USER") || rc=$?
    if [ "$rc" -eq 2 ]; then
        return
    fi
    [ "$rc" -eq 0 ] || refuse "cannot read the passwd entry of $AGENT_USER"
    IFS=: read -r name _ uid _ _ home _ <<<"$entry" ||
        refuse "unexpected passwd entry of $AGENT_USER"
    [ "$name" = "$AGENT_USER" ] || refuse "unexpected passwd entry of $AGENT_USER"
    [[ "$uid" =~ ^[0-9]{1,10}$ ]] || refuse "unexpected uid of $AGENT_USER"
    [ "$((10#$uid))" -ne 0 ] || refuse "$AGENT_USER has uid 0"
    [ "$((10#$uid))" -ge "$MIN_UID" ] ||
        refuse "$AGENT_USER is a system user (uid below $MIN_UID), not created by setup-runtime-user.sh"
    [ "$home" = "$AGENT_HOME" ] ||
        refuse "the home of $AGENT_USER is not $AGENT_HOME"
    [ ! -L "$AGENT_HOME" ] || refuse "$AGENT_HOME is a symlink"
    rc=0
    pgrep -u "$AGENT_USER" >/dev/null || rc=$?
    if [ "$rc" -eq 0 ]; then
        refuse "processes of $AGENT_USER are running; end its sessions first"
    fi
    [ "$rc" -eq 1 ] || refuse "cannot check the processes of $AGENT_USER"
    AGENT_UID=$((10#$uid))
    USER_PRESENT=1
}

# True when $1 is a directory (not a symlink) owned by AGENT_UID.
tmp_dir_owned() {
    local owner
    [ -d "$1" ] && [ ! -L "$1" ] || return 1
    owner=$(stat -c %u -- "$1") || return 1
    [ "$owner" = "$AGENT_UID" ]
}

# The fixed Claude CLI paths of the user's uid: only when the user exists.
check_tmp_dirs() {
    local path
    [ "$USER_PRESENT" = 1 ] || return 0
    for path in "$TMP_ROOT/claude-$AGENT_UID" "$TMP_ROOT/cc-socks"; do
        if [ ! -e "$path" ] && [ ! -L "$path" ]; then
            continue
        fi
        if tmp_dir_owned "$path"; then
            TMP_DIRS+=("$path")
        else
            TMP_KEPT+=("$path")
        fi
    done
}

# PUB_DIR: absent, or a root-owned directory (not a symlink) holding only the
# regular file PUB_FILE.
check_pub_dir() {
    local entries entry
    if [ -L "$PUB_DIR" ]; then
        refuse "$PUB_DIR is a symlink"
    fi
    if [ ! -e "$PUB_DIR" ]; then
        return
    fi
    [ -d "$PUB_DIR" ] || refuse "$PUB_DIR is not a directory"
    [ "$(stat -c %u -- "$PUB_DIR")" = 0 ] || refuse "$PUB_DIR is not owned by root"
    shopt -s nullglob dotglob
    entries=("$PUB_DIR"/*)
    shopt -u nullglob dotglob
    for entry in "${entries[@]}"; do
        [ "$entry" = "$PUB_FILE" ] || refuse "$PUB_DIR holds other entries than ostack-ro.pub"
    done
    if [ -e "$PUB_FILE" ] || [ -L "$PUB_FILE" ]; then
        [ -f "$PUB_FILE" ] && [ ! -L "$PUB_FILE" ] ||
            refuse "$PUB_FILE is not a regular file"
    fi
    DIR_PRESENT=1
}

summary() {
    local path
    say "This removes:"
    if [ "$USER_PRESENT" = 1 ]; then
        say "  - the OS user $AGENT_USER and its private group"
        say "  - its whole home $AGENT_HOME: deploy copy, venv, config.yaml,"
        say "    provider token, clouds.yaml, ssh keys, Claude CLI and audit log"
        say "  - its mail spool /var/spool/mail/$AGENT_USER"
    fi
    for path in "${TMP_DIRS[@]}"; do
        say "  - $path (Claude CLI temporary files of $AGENT_USER)"
    done
    if [ "$DIR_PRESENT" = 1 ]; then
        say "  - $PUB_DIR (the published public key ostack-ro.pub)"
    fi
    say "It does not touch:"
    say "  - the Keystone user and application credential of the agent"
    say "  - the nodes (wrapper and key: run node-wrapper/uninstall.yml)"
    say "  - /home/stack"
    for path in "${TMP_KEPT[@]}"; do
        say "  - not removed (not owned by $AGENT_USER / not a directory): $path"
    done
    say "Run runtime/create-reader-credential.sh --revoke (as stack) first: it deletes"
    say "the reader credential and the agent's clouds.yaml entry."
}

confirm() {
    local answer=
    printf 'Type %s to confirm: ' "$AGENT_USER"
    if ! IFS= read -r answer; then
        say
        refuse "not confirmed"
    fi
    [ "$answer" = "$AGENT_USER" ] || refuse "not confirmed"
}

remove() {
    local path
    if [ "$USER_PRESENT" = 1 ]; then
        userdel --remove -- "$AGENT_USER" ||
            fail 1 "userdel failed or was incomplete; $PUB_DIR was not removed; check $AGENT_USER and $AGENT_HOME manually"
    fi
    for path in "${TMP_DIRS[@]}"; do
        if [ ! -e "$path" ] && [ ! -L "$path" ]; then
            continue
        fi
        tmp_dir_owned "$path" ||
            fail 1 "$path changed after the checks and was not removed; check it manually"
        rm -rf --one-file-system -- "$path" || fail 1 "cannot remove $path; remove it manually"
    done
    if [ "$DIR_PRESENT" = 1 ]; then
        rm -f -- "$PUB_FILE" || fail 1 "cannot remove $PUB_FILE; remove it manually"
        rmdir -- "$PUB_DIR" || fail 1 "cannot remove $PUB_DIR; remove it manually"
    fi
}

next_steps() {
    say "removed."
    say "Next steps:"
    say "  - runtime/create-reader-credential.sh --revoke (as stack), if not done yet"
    say "  - optionally delete the Keystone user of the agent"
    say "  - node-wrapper/uninstall.yml on the nodes"
}

main() {
    parse_args "$@"
    check_root
    check_user
    check_pub_dir
    check_tmp_dirs
    if [ "$USER_PRESENT" = 0 ] && [ "$DIR_PRESENT" = 0 ]; then
        say "nothing to remove"
        exit 0
    fi
    summary
    confirm
    remove
    next_steps
}

main "$@"
