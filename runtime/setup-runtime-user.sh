#!/bin/bash
# setup-runtime-user.sh: prepare the dedicated OS user that runs ostack-agent
# on the director (or a bastion). Run once by a human as root, e.g. with
# "sudo runtime/setup-runtime-user.sh" from a checkout of this repo.
#
# What it does (idempotent; existing items are kept, never overwritten):
#   - creates user ostack-agent (own group, no supplementary groups) if absent;
#     stops (exit 1) when the user exists with wheel or any supplementary
#     group, a sudoers entry, uid 0 or an unexpected home; never revokes
#     anything itself
#   - home 0700, ~/.ssh and ~/.config/openstack 0700
#   - deploy copy of this repo in ~/ostack-agent (code, skills, runtime
#     profile, examples only) and a venv in ~/venv with the package installed
#     together with its optional extras [osc] (python-openstackclient, used
#     by "ostack os") and [tui] (prompt_toolkit, full-screen chat) in one pip
#     command; --no-extras installs the package alone (e.g. when the package
#     index has no python-openstackclient). An existing venv is never changed.
#   - ~/.config/openstack/clouds.yaml: must be a regular file owned by the
#     user (else exit 1, ownership is never changed); mode set to 600; the
#     script never creates, reads or prints its content (the operator puts the
#     reader application credential there)
#   - dedicated ssh key ~/.ssh/id_ed25519_ostack_ro (only the .pub is printed,
#     and only when it is one plain ssh-ed25519 public key line)
#   - publishes that public key for node-wrapper/install.yml (run by stack,
#     which cannot open the agent's home): the .pub is read as the agent,
#     validated, then root writes a copy to /var/lib/ostack-agent/ostack-ro.pub
#     (directory root:root 0755, file root:root 0644, mktemp + mv, rewritten
#     only when the content differs). A missing .pub or symlink is skipped
#     and an invalid one stops (exit 1), both without writing anything there;
#     a symlink, non-directory or non-root-owned /var/lib/ostack-agent or a
#     non-regular ostack-ro.pub also stops (exit 1) without writing.
#   - final check: the user must not be able to read the TripleO secrets of
#     the stack user; prints FAIL and exits 1 otherwise (it never changes
#     permissions under /home/stack)
#
# Everything inside the user's home is created by the user itself (runuser
# with a clean environment), so root never writes through paths that user
# controls. The only root writes are useradd, the ownership/mode of the
# home directory itself and the public key copy in the root-owned
# /var/lib/ostack-agent (never a path given by an argument or environment).
#
# Options: -h|--help prints usage; --no-extras skips the [osc,tui] extras
# (at most once). Any other argument is a usage error (value never echoed).
#
# Exit codes: 0 ok, 1 stopped for safety or final check failed, 2 usage error
# or not run as root.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin
export LC_ALL=C
umask 077

readonly AGENT_USER=ostack-agent
readonly AGENT_HOME=/home/ostack-agent
readonly DEPLOY_DIR="$AGENT_HOME/ostack-agent"
readonly VENV_DIR="$AGENT_HOME/venv"
readonly SSH_DIR="$AGENT_HOME/.ssh"
readonly OS_CONFIG_DIR="$AGENT_HOME/.config/openstack"
readonly CLOUDS_FILE="$OS_CONFIG_DIR/clouds.yaml"
readonly SSH_KEY="$SSH_DIR/id_ed25519_ostack_ro"
readonly PYTHON=/usr/bin/python3
# Optional extras installed by default (fixed order), skipped with --no-extras.
readonly PIP_EXTRAS='[osc,tui]'
# Root-owned copy of the public key, default ostack_agent_pubkey_file of
# node-wrapper/install.yml (fixed paths, never from arguments or environment).
readonly PUB_DIR=/var/lib/ostack-agent
readonly PUB_FILE="$PUB_DIR/ostack-ro.pub"
# The only public key accepted for printing and publishing: one ed25519 key
# line; every match also matches ostack_pubkey_regex of install-vars.yml.
readonly PUBKEY_RE='^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}( [A-Za-z0-9_.@-]+)?$'
# Only these repo items are deployed (no dev settings, tests, docs or .git).
readonly DEPLOY_ITEMS=(
    src
    .claude/skills
    runtime
    pyproject.toml
    README.md
    config.example.yaml
    access-rules.example.yaml
)
# TripleO secrets of the stack user that ostack-agent must not read.
readonly STACK_SECRETS=(
    /home/stack/overcloudrc
    /home/stack/stackrc
    /home/stack/.ssh/id_rsa
    /home/stack/tripleo-undercloud-passwords.yaml
)

say() {
    printf '%s\n' "$*"
}

fail() {
    local code=$1
    shift
    printf 'setup-runtime-user: %s\n' "$*" >&2
    exit "$code"
}

usage() {
    say "usage: setup-runtime-user.sh [--no-extras] [-h|--help]"
    say "Run as root. Creates and hardens the OS user $AGENT_USER (see script header)."
    say "The venv gets ostack-agent with the [osc] and [tui] extras by default."
    say "The agent public key is copied to $PUB_FILE (root:root 0644),"
    say "the default ostack_agent_pubkey_file of node-wrapper/install.yml."
    say "  --no-extras  install the package without the [osc,tui] extras"
    say "  -h, --help   show this help and exit"
}

# Run a fixed command as the agent user with a clean environment.
as_agent() {
    runuser -u "$AGENT_USER" -- /usr/bin/env -i \
        HOME="$AGENT_HOME" PATH=/usr/bin LC_ALL=C "$@"
}

# True when the path exists (or is a dangling symlink), checked as the agent.
agent_exists() {
    as_agent test -e "$1" || as_agent test -L "$1"
}

# Sets INSTALL_EXTRAS (1 by default, 0 with --no-extras) and PIP_TARGET.
parse_args() {
    INSTALL_EXTRAS=1
    while [ "$#" -gt 0 ]; do
        case "$1" in
            -h | --help)
                usage
                exit 0
                ;;
            --no-extras)
                [ "$INSTALL_EXTRAS" -eq 1 ] || fail 2 "--no-extras given more than once"
                INSTALL_EXTRAS=0
                ;;
            *)
                # Never echo the value back.
                fail 2 "unknown argument (see --help)"
                ;;
        esac
        shift
    done
    readonly INSTALL_EXTRAS
    if [ "$INSTALL_EXTRAS" -eq 1 ]; then
        readonly PIP_TARGET="${DEPLOY_DIR}${PIP_EXTRAS}"
    else
        readonly PIP_TARGET="$DEPLOY_DIR"
    fi
}

# Create the venv and install the deploy copy into it, as the agent user.
# An existing venv is left alone (upgrades are a separate step).
setup_venv() {
    if agent_exists "$VENV_DIR"; then
        say "venv $VENV_DIR exists; skipped (not modified)"
        say "to add the extras, as $AGENT_USER: $VENV_DIR/bin/pip install '${DEPLOY_DIR}${PIP_EXTRAS}'"
        return 0
    fi
    if ! as_agent "$PYTHON" -m venv "$VENV_DIR" ||
        ! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "$PIP_TARGET"; then
        as_agent rm -rf -- "$VENV_DIR"
        if [ "$INSTALL_EXTRAS" -eq 1 ]; then
            fail 1 "venv setup or pip install failed; partial venv removed." \
                "Rerun with --no-extras to skip the [osc,tui] extras (ostack os can then" \
                "use openstack_cli in config.yaml)"
        fi
        fail 1 "venv setup or pip install failed; partial venv removed, rerun to retry"
    fi
    if [ "$INSTALL_EXTRAS" -eq 1 ]; then
        say "venv created in $VENV_DIR with ostack-agent and the [osc,tui] extras installed"
    else
        say "venv created in $VENV_DIR with ostack-agent installed; extras skipped (--no-extras)"
        say "to add them later, as $AGENT_USER: $VENV_DIR/bin/pip install '${DEPLOY_DIR}${PIP_EXTRAS}'"
    fi
}

# Print the agent's public key and publish a root-owned copy in PUB_FILE.
# The .pub is read only as the agent and validated before anything is
# written; root writes only inside the root-owned PUB_DIR.
publish_pubkey() {
    local pub current verb tmp
    if ! as_agent test -f "$SSH_KEY.pub" || as_agent test -L "$SSH_KEY.pub"; then
        say "public key $SSH_KEY.pub missing or not a regular file; not printed,"
        say "  $PUB_FILE not written"
        return 0
    fi
    pub=$(as_agent head -c 1024 -- "$SSH_KEY.pub")
    if [[ ! "$pub" =~ $PUBKEY_RE ]]; then
        fail 1 "$SSH_KEY.pub is not a plain ssh-ed25519 public key; not printed, not published"
    fi
    say "public key for ostack-ro authorized_keys on the nodes:"
    say "$pub"
    if [ -L "$PUB_DIR" ]; then
        fail 1 "$PUB_DIR is a symlink; remove it first"
    fi
    if [ -e "$PUB_DIR" ]; then
        [ -d "$PUB_DIR" ] || fail 1 "$PUB_DIR is not a directory; remove it first"
        [ "$(stat -c %u -- "$PUB_DIR")" = 0 ] ||
            fail 1 "$PUB_DIR is not owned by root; fix it manually and rerun"
    fi
    if [ -L "$PUB_FILE" ] || { [ -e "$PUB_FILE" ] && [ ! -f "$PUB_FILE" ]; }; then
        fail 1 "$PUB_FILE is not a regular file; remove it first"
    fi
    install -d -o root -g root -m 0755 -- "$PUB_DIR"
    verb=written
    if [ -f "$PUB_FILE" ]; then
        # Exact content (with its newline) and root:root 0644, else rewrite.
        current=$(head -c 2048 -- "$PUB_FILE" && printf x) ||
            fail 1 "cannot read $PUB_FILE; nothing written"
        if [ "${current%x}" = "$pub"$'\n' ] &&
            [ "$(stat -c %u:%g:%a -- "$PUB_FILE")" = 0:0:644 ]; then
            say "public key copy $PUB_FILE unchanged"
            return 0
        fi
        verb=updated
    fi
    tmp=$(mktemp -- "$PUB_DIR/.ostack-ro.pub.XXXXXX") ||
        fail 1 "cannot create a temporary file in $PUB_DIR; nothing written"
    if ! { printf '%s\n' "$pub" >"$tmp" &&
        chown root:root -- "$tmp" &&
        chmod 0644 -- "$tmp" &&
        mv -f -T -- "$tmp" "$PUB_FILE"; }; then
        rm -f -- "$tmp"
        fail 1 "writing $PUB_FILE failed; temporary file removed"
    fi
    say "public key copy $verb: $PUB_FILE (root:root 0644, for install.yml)"
}

parse_args "$@"

if [ "$(id -u)" -ne 0 ]; then
    fail 2 "must be run as root; nothing was changed"
fi

# Source repo = parent of this script's directory, resolved without user input.
REPO_DIR=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
readonly REPO_DIR
cd /
if [ ! -d "$REPO_DIR/src/ostack_agent" ] || [ ! -f "$REPO_DIR/pyproject.toml" ]; then
    fail 1 "repo checkout not found next to this script"
fi

# Fail-safe: refuse when any sudoers file mentions or is named after the user.
shopt -s nullglob
sudoers_files=(/etc/sudoers /etc/sudoers.d/*)
shopt -u nullglob
for f in "${sudoers_files[@]}"; do
    case "$f" in
        *"$AGENT_USER"*) fail 1 "sudoers file $f exists for $AGENT_USER; remove it first" ;;
    esac
    if grep -qsE -- "(^|[^[:alnum:]_.-])$AGENT_USER([^[:alnum:]_.-]|\$)" "$f"; then
        fail 1 "$f mentions $AGENT_USER; remove that entry first"
    fi
done

if id -u -- "$AGENT_USER" >/dev/null 2>&1; then
    say "user $AGENT_USER exists; not recreated, not modified"
    [ "$(id -u -- "$AGENT_USER")" -ne 0 ] || fail 1 "$AGENT_USER has uid 0"
    primary=$(id -ng -- "$AGENT_USER")
    for g in $(id -nG -- "$AGENT_USER"); do
        [ "$g" != wheel ] || fail 1 "$AGENT_USER is in group wheel; remove it first"
        [ "$g" = "$primary" ] || fail 1 "$AGENT_USER has supplementary group $g; remove it first"
    done
    home=$(getent passwd -- "$AGENT_USER" | cut -d: -f6)
    [ "$home" = "$AGENT_HOME" ] || fail 1 "$AGENT_USER home is not $AGENT_HOME"
else
    useradd --create-home --home-dir "$AGENT_HOME" --user-group \
        --shell /bin/bash --comment "ostack-agent read-only runtime" "$AGENT_USER"
    say "user $AGENT_USER created"
fi

# The home itself sits in root-owned /home; this is the only root write in it.
if [ -L "$AGENT_HOME" ] || [ ! -d "$AGENT_HOME" ]; then
    fail 1 "$AGENT_HOME is not a directory"
fi
chown "$AGENT_USER": "$AGENT_HOME"
chmod 0700 "$AGENT_HOME"

# From here on every path inside the home is only touched as the agent user.
for d in "$SSH_DIR" "$OS_CONFIG_DIR"; do
    if as_agent test -L "$d"; then
        fail 1 "$d is a symlink; remove it first"
    fi
    as_agent mkdir -p "$d"
    as_agent chmod 0700 "$d"
done

if agent_exists "$DEPLOY_DIR"; then
    say "deploy copy $DEPLOY_DIR exists; skipped (not overwritten)"
else
    as_agent mkdir -m 0700 "$DEPLOY_DIR"
    # Root only reads the repo; the user extracts into its own directory.
    tar -C "$REPO_DIR" --exclude=__pycache__ --exclude='*.egg-info' \
        -cf - -- "${DEPLOY_ITEMS[@]}" |
        as_agent tar -C "$DEPLOY_DIR" --no-same-permissions -xf -
    say "deploy copy created in $DEPLOY_DIR"
fi

setup_venv

if as_agent test -L "$CLOUDS_FILE"; then
    fail 1 "$CLOUDS_FILE is a symlink; replace it with a regular file"
elif as_agent test -e "$CLOUDS_FILE"; then
    if ! as_agent test -f "$CLOUDS_FILE"; then
        fail 1 "$CLOUDS_FILE is not a regular file"
    fi
    if ! as_agent test -O "$CLOUDS_FILE"; then
        fail 1 "$CLOUDS_FILE is not owned by $AGENT_USER; fix its ownership manually and rerun"
    fi
    as_agent chmod 600 "$CLOUDS_FILE"
    say "clouds.yaml: owner $AGENT_USER, mode 600 (content not read)"
else
    say "clouds.yaml missing: place the reader application credential at"
    say "  $CLOUDS_FILE"
    say "  owned by $AGENT_USER, mode 600 (this script never creates it)"
fi

if agent_exists "$SSH_KEY"; then
    say "ssh key $SSH_KEY exists; skipped"
else
    as_agent ssh-keygen -q -t ed25519 -N '' -C ostack-agent-ro -f "$SSH_KEY"
    say "ssh key created: $SSH_KEY"
fi
publish_pubkey

# Final check: the user must not read the stack user's TripleO secrets.
shopt -s nullglob
secrets=("${STACK_SECRETS[@]}" /home/stack/overcloud-deploy/*/*-passwords.yaml
    /home/stack/overcloud-deploy/*/*rc)
shopt -u nullglob
status=0
for p in "${secrets[@]}"; do
    if as_agent test -r "$p"; then
        say "FAIL: $AGENT_USER can read $p"
        status=1
    fi
done
if [ "$status" -ne 0 ]; then
    fail 1 "fix the permissions under /home/stack (this script does not change them)"
fi
say "OK: $AGENT_USER cannot read the checked /home/stack secrets"
