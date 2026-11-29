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
#   - ~/.config/openstack/clouds.yaml: must be a regular file owned by the
#     user (else exit 1, ownership is never changed); mode set to 600; the
#     script never creates, reads or prints its content (the operator puts the
#     reader application credential there)
#   - dedicated ssh key ~/.ssh/id_ed25519_ostack_ro (only the .pub is printed,
#     and only when it is a plain ssh-ed25519 public key line)
#   - final check: the user must not be able to read the TripleO secrets of
#     the stack user; prints FAIL and exits 1 otherwise (it never changes
#     permissions under /home/stack)
#
# Everything inside the user's home is created by the user itself (runuser
# with a clean environment), so root never writes through paths that user
# controls. The only root writes are useradd and the ownership/mode of the
# home directory itself.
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
# The only public key output accepted for printing.
readonly PUBKEY_RE='^ssh-ed25519 [A-Za-z0-9+/]+={0,2}( [A-Za-z0-9_.@-]+)?$'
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
    say "usage: setup-runtime-user.sh [-h|--help]"
    say "Run as root. Creates and hardens the OS user $AGENT_USER (see script header)."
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

if [ "$#" -gt 0 ]; then
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        *)
            # Never echo the value back.
            fail 2 "unknown argument (see --help)"
            ;;
    esac
fi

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

if agent_exists "$VENV_DIR"; then
    say "venv $VENV_DIR exists; skipped"
else
    if ! as_agent "$PYTHON" -m venv "$VENV_DIR" ||
        ! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "$DEPLOY_DIR"; then
        as_agent rm -rf -- "$VENV_DIR"
        fail 1 "venv setup or pip install failed; partial venv removed, rerun to retry"
    fi
    say "venv created in $VENV_DIR with ostack-agent installed"
fi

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
if as_agent test -f "$SSH_KEY.pub" && ! as_agent test -L "$SSH_KEY.pub"; then
    pub=$(as_agent head -c 1024 -- "$SSH_KEY.pub")
    if [[ ! "$pub" =~ $PUBKEY_RE ]]; then
        fail 1 "$SSH_KEY.pub is not a plain ssh-ed25519 public key; not printed"
    fi
    say "public key for ostack-ro authorized_keys on the nodes:"
    say "$pub"
fi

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
