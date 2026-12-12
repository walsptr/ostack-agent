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
#   - provider CLI (Claude CLI) at the fixed path ~/.local/bin/claude: an
#     existing one (file or symlink, as left by the official installer) is
#     never overwritten, only its version is reported. When it is missing,
#     --claude-binary <absolute path> installs a copy offline: the file is
#     validated (absolute path, regular file, not a symlink, executable,
#     at most 1 GiB, owned by root or the sudo caller, not writable by group
#     or others) before any host change, root only reads it and streams it
#     on stdin to the agent, which writes a temporary file in ~/.local/bin,
#     chmod 0755 and hard-links it to the final name (ln -T, never
#     overwrites). Without the option a missing CLI is installed online with
#     the official installer (fixed HTTPS URL CLAUDE_INSTALLER_URL), all as
#     the agent: one short HTTPS request checks connectivity, the installer
#     is downloaded to a new file of the agent (HTTPS only, also on
#     redirects, size and time capped), then that file is run with bash
#     (never piped into a shell) in a new session without terminal, stdin
#     /dev/null, output dropped, under a fixed time limit, with the channel
#     or version of --claude-version (stable by default). Root never runs or
#     opens the download. No connectivity, a failed download or installer
#     stops (exit 1) with a fixed message; --claude-binary is the offline
#     alternative. Only the CLI just installed is run ("claude --version" as
#     the agent, in a new session without terminal) and its version printed
#     only when it matches a strict X.Y.Z pattern; an existing CLI is never
#     run and no network access is made for it.
#   - final check: the user must not be able to read the TripleO secrets of
#     the stack user; prints FAIL and exits 1 otherwise (it never changes
#     permissions under /home/stack)
#
# Build commit (first run and --upgrade): src/ostack_agent/BUILD_COMMIT of
# the checkout is never deployed (excluded from the tar). The commit of the
# checkout is read by root from $REPO_DIR/.git by reading files only, git is
# never run (no hooks, config or safe.directory of the operator's repo):
# .git must be a directory (not a symlink; a .git file of a worktree or
# submodule is not used), HEAD a regular file (not a symlink, at most 256
# bytes, first line only) holding a 40-hex hash (detached) or
# "ref: refs/heads/<name>" (name [A-Za-z0-9._/-], no "..", "//", "/.", final
# "/" or ".lock"), then .git/refs/heads/<name> (regular file, no symlink on
# the way, first line a 40-hex hash) or, when that file is missing, the exact
# line "<hash> refs/heads/<name>" of .git/packed-refs (regular file, at most
# 1 MiB). Anything else (SHA-256 repos, other refs, missing, invalid or too
# large files) is "unknown", never an error. Each file is opened once,
# without following a symlink and without blocking (a FIFO never hangs the
# script), and its size is judged from the bytes read. A known commit is
# written as the agent (one line, 40 hex) to src/ostack_agent/BUILD_COMMIT
# of the new deploy copy before pip (--upgrade: in the temporary directory
# before the swap; first run: right after the extraction), after checking
# that path does not exist; "ostack-agent --version" then shows it. Prints
# "build commit: <first 12 hex>" or "build commit: unknown (no usable git
# metadata); --version shows the package version only". An existing deploy
# copy skipped by a first run is not touched. A failed write stops (exit 1;
# --upgrade removes the temporary directory and keeps the old copy).
#
# --upgrade updates an existing installation to this checkout instead. The
# user must already exist (else exit 1 "run without --upgrade first", no
# useradd and nothing changed) and passes the same sudoers and user checks.
# Only the deploy copy and the venv are updated, as the agent: the
# DEPLOY_ITEMS are extracted into a new temporary directory of the agent in
# its home, the current ~/ostack-agent is renamed to the fixed path
# ~/ostack-agent.previous and the new directory renamed into its place
# (mv -T, nothing is written over the old files). A symlink at
# ~/ostack-agent or an existing ~/ostack-agent.previous stops (exit 1)
# without any change; a failed extraction removes the temporary directory
# and keeps the old copy. An existing venv gets the package reinstalled from
# the new copy even when the version is unchanged (pip install --upgrade,
# then --force-reinstall --no-deps of the package alone), with the [osc,tui]
# extras unless --no-extras; a missing venv is created as in a first run.
# The previous copy is removed only after pip succeeds; when pip fails it is
# kept at ~/ostack-agent.previous (exit 1). The upgrade never touches
# ~/.config/ostack-agent (config.yaml, provider token), clouds.yaml (neither
# read nor chmod), ~/.ssh (keys, known_hosts, config; no ssh-keygen),
# /var/lib/ostack-agent/ostack-ro.pub, ~/.local/bin/claude (unless
# --claude-version or --claude-binary is given) or the audit log in
# ~/.local/state/ostack-agent.
# The final /home/stack check still runs.
# --upgrade --claude-version X.Y.Z also moves the Claude CLI to that pinned
# version (only a strict X.Y.Z, no stable/latest; exit 2 before any change)
# after the deploy copy and venv were upgraded: the same ~/.local checks and
# the same official installer run as the online install of a first run (as
# the agent, downloaded to a file, never piped into a shell, root never opens
# it, temporary file always removed), then the new CLI is run once
# ("claude --version") and its version must be exactly the pin. A failed
# download or installer, a missing CLI or another or unreadable version stops
# (exit 1) with a fixed message; the upgraded deploy copy and venv are kept.
# --upgrade --claude-binary PATH upgrades the Claude CLI offline from that
# file instead (not with --claude-version, exit 2). The file passes the same
# checks as a first run before any host change (else exit 1 "nothing was
# changed"). After the deploy copy and venv were upgraded: the same ~/.local
# checks, root only reads the file and streams it to a new temporary file of
# the agent in ~/.local/bin (device:inode and size checked again, chmod
# 0755), then that temporary file is run once as the agent ("--version", new
# session without terminal, stdin /dev/null, output never shown) and must
# report a strict X.Y.Z version; only then it is renamed over
# ~/.local/bin/claude (mv -T, atomic; a symlink left by the official
# installer is replaced as a link, its target is never followed). A missing
# CLI is installed the same way. Any failure removes the temporary file and
# keeps the old CLI unchanged (exit 1, fixed message). The old CLI is never
# run, no network access is made and no claude.previous copy is kept.
#
# --upgrade ends, only after every step above and the final /home/stack
# check passed, with one run of "ostack-agent doctor" of the upgraded venv
# as the agent (clean environment, new session without terminal, stdin
# /dev/null, fixed time limit DOCTOR_SECONDS, no option): root never runs
# ostack-agent itself. Its output (the redacted PASS/WARN/FAIL lines) is
# shown through a pipe, never root's terminal, and is not parsed; only
# printable ASCII, tabs and newlines are kept, at most DOCTOR_MAX_BYTES.
# Exit 0 prints "upgrade: ostack-agent doctor passed" (exit 0); exit 1 (a
# FAIL) or any other exit (time limit, missing command, ...) stops with exit
# 1 and a fixed message; the upgrade is kept, never rolled back. A first run
# (no --upgrade) never runs doctor (no config.yaml exists yet). The doctor
# itself is read-only; it may run "claude --version" as the agent.
#
# Everything inside the user's home is created by the user itself (runuser
# with a clean environment), so root never writes through paths that user
# controls. The only root writes are useradd, the ownership/mode of the
# home directory itself and the public key copy in the root-owned
# /var/lib/ostack-agent (never a path given by an argument or environment).
#
# Options: -h|--help prints usage; --no-extras skips the [osc,tui] extras
# (at most once); --upgrade updates the deploy copy and venv of an existing
# user (at most once, see above); --claude-binary <path> installs the Claude CLI from that
# file when it is missing (at most once); --claude-version
# <stable|latest|X.Y.Z> picks the channel or version of the online install
# (at most once, default stable, not with --claude-binary; with --upgrade
# only X.Y.Z, see above); with --upgrade --claude-binary replaces the CLI
# offline (see above); --wheelhouse DIR installs the Python packages from
# that bundle (at most once, see above). Any other
# argument is a usage error; no unvalidated argument value is ever echoed.
#
# Exit codes: 0 ok, 1 stopped for safety or final check failed, 2 usage error
# or not run as root.
#
# --wheelhouse DIR (first run and --upgrade) installs the Python packages
# offline from a bundle built by "make wheelhouse" (runtime/build-wheelhouse.sh):
# every pip command gets "--no-index --find-links <copy>", where <copy> is a
# new temporary directory of the agent in its home (mktemp -d, fixed template
# .ostack-agent.wheels.XXXXXX, name checked). Before any host change DIR is
# validated (else exit 1 "nothing was changed", the path is never echoed):
# absolute path, not a symlink, a directory owned by root or the sudo caller
# (SUDO_UID) and not writable by group or others; canonical ("realpath -e"
# gives DIR itself: no symlink component, ".", "..", "//" or trailing "/");
# every parent directory from "/" owned by root or the sudo caller and not
# writable by group or others unless sticky (such as /tmp); DIR/SHA256SUMS a regular
# file (not a symlink, same owner rule, not group/other writable, at most
# 1 MiB) of 1 to 1000 lines, each exactly "<64 lower-case hex>  <name>.whl"
# (name [A-Za-z0-9][A-Za-z0-9._+-]*, no "/", no duplicate); every named
# wheel a regular file (not a symlink) in DIR; wheels of openstacksdk, pyyaml,
# typer, setuptools and wheel present (name prefix "<name>-", any case). Root
# only reads DIR: tar streams SHA256SUMS and the named wheels (no other file)
# to the agent, which extracts them (--no-same-permissions), checks that only
# regular files arrived and runs "sha256sum -c --strict" on the copy before
# any pip; a failure removes the copy and stops (exit 1; --upgrade: before the
# deploy copy is replaced). The copy is always removed by the agent after pip
# and on every later failure (EXIT trap). A first run that keeps an existing
# venv runs no pip and stages nothing. Prints "wheelhouse: <N> wheels
# verified". Without --wheelhouse the pip commands are unchanged.
#
# runtime/remove-runtime-user.sh removes the user, its home and
# /var/lib/ostack-agent again (see its header).
set -euo pipefail
export PATH=/usr/sbin:/usr/bin
export LC_ALL=C
umask 077

readonly AGENT_USER=ostack-agent
readonly AGENT_HOME=/home/ostack-agent
readonly DEPLOY_DIR="$AGENT_HOME/ostack-agent"
# --upgrade: fixed path of the previous deploy copy (kept until pip succeeds)
# and mktemp template of the new one, both in the agent's home.
readonly PREV_DEPLOY_DIR="$AGENT_HOME/ostack-agent.previous"
readonly NEW_DEPLOY_TEMPLATE="$AGENT_HOME/.ostack-agent.new.XXXXXX"
# --wheelhouse: mktemp template of the agent's verified copy of the bundle.
readonly WHEEL_STAGE_TEMPLATE="$AGENT_HOME/.ostack-agent.wheels.XXXXXX"
readonly VENV_DIR="$AGENT_HOME/venv"
readonly SSH_DIR="$AGENT_HOME/.ssh"
readonly OS_CONFIG_DIR="$AGENT_HOME/.config/openstack"
readonly CLOUDS_FILE="$OS_CONFIG_DIR/clouds.yaml"
readonly SSH_KEY="$SSH_DIR/id_ed25519_ostack_ro"
readonly PYTHON=/usr/bin/python3
# Optional extras installed by default (fixed order), skipped with --no-extras.
readonly PIP_EXTRAS='[osc,tui]'
# Rerun check of an existing venv (fixed, no input): exit 0 only when every
# distribution of the [osc,tui] extras is installed (importlib.metadata
# presence only, no version check, no import of the packages, no network,
# no write); a test keeps the list in sync with pyproject.toml.
readonly EXTRAS_CHECK_PY='import re, sys; from importlib import metadata; n = lambda s: re.sub(r"[-_.]+", "-", s or "").lower(); sys.exit(0 if {n(x) for x in ("python-openstackclient", "osc-placement", "python-octaviaclient", "python-heatclient", "prompt_toolkit")} <= {n(d.metadata["Name"]) for d in metadata.distributions()} else 1)'
# Root-owned copy of the public key, default ostack_agent_pubkey_file of
# node-wrapper/install.yml (fixed paths, never from arguments or environment).
readonly PUB_DIR=/var/lib/ostack-agent
readonly PUB_FILE="$PUB_DIR/ostack-ro.pub"
# The only public key accepted for printing and publishing: one ed25519 key
# line; every match also matches ostack_pubkey_regex of install-vars.yml.
readonly PUBKEY_RE='^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}( [A-Za-z0-9_.@-]+)?$'
# Provider CLI of the claude-code provider (fixed path, never from arguments
# or environment; the default location of the official installer).
readonly LOCAL_DIR="$AGENT_HOME/.local"
readonly LOCAL_BIN_DIR="$LOCAL_DIR/bin"
readonly CLAUDE_BIN="$LOCAL_BIN_DIR/claude"
# Largest accepted --claude-binary file (1 GiB).
readonly CLAUDE_MAX_BYTES=1073741824
# Only this much of "claude --version" is printed: a plain X.Y.Z version.
readonly CLAUDE_VERSION_RE='^([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})( |$)'
# Official installer of the Claude CLI (fixed HTTPS URL, never from arguments
# or environment). It is downloaded to a file as the agent and run from that
# file as the agent, never piped into a shell.
readonly CLAUDE_INSTALLER_URL=https://claude.ai/install.sh
# Largest accepted installer download (1 MiB) and the time limits (seconds)
# of the connectivity check, the download and the installer run.
readonly CLAUDE_INSTALLER_MAX_BYTES=1048576
readonly CLAUDE_PROBE_SECONDS=20
readonly CLAUDE_FETCH_SECONDS=60
readonly CLAUDE_INSTALL_SECONDS=900
# Accepted --claude-version values: a channel or a strict X.Y.Z version.
readonly CLAUDE_CHANNEL_RE='^(stable|latest|[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6})$'
# With --upgrade only a pinned version is accepted (no channel).
readonly CLAUDE_PIN_RE='^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$'
# --upgrade ends with "ostack-agent doctor" of the upgraded venv: its fixed
# time limit (seconds) and the most bytes of its output that are shown.
readonly DOCTOR_SECONDS=300
readonly DOCTOR_MAX_BYTES=65536
# Build commit file of the package (relative to a deploy copy or the repo):
# never taken from the repo, written as the agent from BUILD_COMMIT.
readonly BUILD_COMMIT_REL=src/ostack_agent/BUILD_COMMIT
# Read limits of .git/HEAD (and a loose ref) and .git/packed-refs (bytes).
readonly GIT_HEAD_MAX_BYTES=256
readonly GIT_PACKED_REFS_MAX_BYTES=1048576
# A full SHA-1 commit (lower-case hex) and a HEAD on a local branch.
readonly GIT_HASH_RE='^[0-9a-f]{40}$'
readonly GIT_BRANCH_RE='^ref: refs/heads/([A-Za-z0-9._/-]+)$'
# --wheelhouse: checksum file of the bundle, its size limit (bytes), the most
# wheels it may name, one valid line and the wheels a usable bundle must hold
# (name prefixes, any case; the same list as runtime/build-wheelhouse.sh).
readonly WHEEL_SUMS=SHA256SUMS
readonly WHEEL_SUMS_MAX_BYTES=1048576
readonly WHEEL_MAX_COUNT=1000
readonly WHEEL_LINE_RE='^[0-9a-f]{64}  ([A-Za-z0-9][A-Za-z0-9._+-]*\.whl)$'
readonly WHEEL_CORE=(openstacksdk pyyaml typer setuptools wheel)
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
    say "usage: setup-runtime-user.sh [--no-extras] [--claude-binary PATH |"
    say "                             --claude-version stable|latest|X.Y.Z] [-h|--help]"
    say "                             [--wheelhouse DIR]"
    say "       setup-runtime-user.sh --upgrade [--no-extras] [--claude-version X.Y.Z |"
    say "                             --claude-binary PATH]"
    say "                             [--wheelhouse DIR]"
    say "Run as root. Creates and hardens the OS user $AGENT_USER (see script header)."
    say "The venv gets ostack-agent with the [osc] and [tui] extras by default."
    say "The agent public key is copied to $PUB_FILE (root:root 0644),"
    say "the default ostack_agent_pubkey_file of node-wrapper/install.yml."
    say "A new deploy copy gets src/ostack_agent/BUILD_COMMIT with the commit of this"
    say "checkout, read from .git without running git (for 'ostack-agent --version');"
    say "an unknown commit is reported, not an error."
    say "  --no-extras  install the package without the [osc,tui] extras"
    say "  --upgrade    update the deploy copy and the venv of an existing $AGENT_USER"
    say "               to this checkout (package reinstalled, extras unless"
    say "               --no-extras); config, clouds.yaml, ssh keys, the public key"
    say "               copy and the audit log are never touched; the Claude CLI"
    say "               only with --claude-version X.Y.Z (official installer, the"
    say "               new CLI must report exactly that version) or --claude-binary"
    say "               PATH (offline; the file must report an X.Y.Z version before"
    say "               it atomically replaces the CLI); ends with one run of"
    say "               'ostack-agent doctor' as $AGENT_USER (exit 1 when it reports"
    say "               FAIL or does not complete; the upgrade is not rolled back)"
    say "  --claude-binary PATH"
    say "               install the Claude CLI offline from this file (absolute"
    say "               path, regular executable file owned by root or the invoking"
    say "               user, not group/other writable) as $CLAUDE_BIN"
    say "               when it is missing; an existing one is never replaced"
    say "               (with --upgrade: replaced after the file reports a version)"
    say "  --claude-version stable|latest|X.Y.Z"
    say "               channel or version for the online install of a missing"
    say "               Claude CLI with the official installer (default stable;"
    say "               downloaded to a file and run as $AGENT_USER); with --upgrade"
    say "               only X.Y.Z, the version the Claude CLI is upgraded to"
    say "  --wheelhouse DIR"
    say "               install the Python packages offline from this bundle (built"
    say "               by 'make wheelhouse'): every pip gets --no-index --find-links"
    say "               of a copy made for $AGENT_USER and verified against"
    say "               DIR/SHA256SUMS (absolute path, a directory owned by root or"
    say "               the invoking user, not group/other writable; the copy is"
    say "               always removed)"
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

# True when $1 (the output of the agent's mktemp) is directly in directory $2
# and its name is $3 followed by exactly six letters or digits (no "/").
tmp_name_ok() {
    local name=${1##*/}
    [ "${1%/*}" = "$2" ] && [ "${name:0:${#3}}" = "$3" ] &&
        [[ "${name:${#3}}" =~ ^[A-Za-z0-9]{6}$ ]]
}

# Stop after a failed provider CLI step: the arguments say what failed, the
# last one is the end of the message of a first run. With --upgrade the end
# is fixed instead: the CLI is not upgraded, the upgraded deploy copy and
# venv are kept, and the retry names the option of the path taken.
cli_fail() {
    local tail=${!#} what="${*:1:$#-1}" retry="--claude-version X.Y.Z"
    if [ "$UPGRADE" -eq 1 ]; then
        [ -z "$CLAUDE_SRC" ] || retry="--claude-binary PATH"
        fail 1 "$what; provider CLI not upgraded (the upgraded deploy copy and venv are" \
            "kept; rerun --upgrade $retry to retry)"
    fi
    fail 1 "$what; $tail"
}

# Sets INSTALL_EXTRAS (1 by default, 0 with --no-extras), UPGRADE (0 or 1),
# PIP_TARGET, WHEELHOUSE (empty unless --wheelhouse is given), PIP_HINT
# (advice added to pip failures with --wheelhouse), PIP_SOURCE (empty; the
# --no-index --find-links options once the wheelhouse is staged),
# CLAUDE_SRC (empty unless --claude-binary is given), CLAUDE_VERSION (stable
# unless --claude-version is given) and CLAUDE_VERSION_GIVEN (0 or 1).
parse_args() {
    INSTALL_EXTRAS=1
    UPGRADE=0
    CLAUDE_SRC=
    CLAUDE_VERSION=stable
    CLAUDE_VERSION_GIVEN=0
    WHEELHOUSE=
    PIP_SOURCE=()
    local claude_given=0 wheel_given=0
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
            --upgrade)
                [ "$UPGRADE" -eq 0 ] || fail 2 "--upgrade given more than once"
                UPGRADE=1
                ;;
            --claude-binary)
                [ "$claude_given" -eq 0 ] || fail 2 "--claude-binary given more than once"
                [ "$#" -ge 2 ] && [ -n "$2" ] || fail 2 "--claude-binary needs a value (see --help)"
                claude_given=1
                CLAUDE_SRC=$2
                shift
                ;;
            --claude-version)
                [ "$CLAUDE_VERSION_GIVEN" -eq 0 ] || fail 2 "--claude-version given more than once"
                [ "$#" -ge 2 ] && [ -n "$2" ] || fail 2 "--claude-version needs a value (see --help)"
                CLAUDE_VERSION_GIVEN=1
                CLAUDE_VERSION=$2
                shift
                ;;
            --wheelhouse)
                [ "$wheel_given" -eq 0 ] || fail 2 "--wheelhouse given more than once"
                [ "$#" -ge 2 ] && [ -n "$2" ] || fail 2 "--wheelhouse needs a value (see --help)"
                wheel_given=1
                WHEELHOUSE=$2
                shift
                ;;
            *)
                # Never echo the value back.
                fail 2 "unknown argument (see --help)"
                ;;
        esac
        shift
    done
    readonly INSTALL_EXTRAS UPGRADE CLAUDE_SRC CLAUDE_VERSION CLAUDE_VERSION_GIVEN WHEELHOUSE
    if [ -n "$WHEELHOUSE" ]; then
        readonly PIP_HINT="; with --wheelhouse, rebuild the bundle with 'make wheelhouse' from this same checkout"
    else
        readonly PIP_HINT=
    fi
    if [ "$INSTALL_EXTRAS" -eq 1 ]; then
        readonly PIP_TARGET="${DEPLOY_DIR}${PIP_EXTRAS}"
    else
        readonly PIP_TARGET="$DEPLOY_DIR"
    fi
}

# --upgrade changes the Claude CLI only to a pinned version or from
# --claude-binary: refuse a channel (stable/latest) before any host change
# (no value is echoed). --claude-binary with --claude-version is refused by
# check_claude_version.
check_upgrade() {
    [ "$UPGRADE" -eq 1 ] || return 0
    if [ "$CLAUDE_VERSION_GIVEN" -eq 1 ] && [[ ! "$CLAUDE_VERSION" =~ $CLAUDE_PIN_RE ]]; then
        fail 2 "--upgrade --claude-version must be X.Y.Z (see --help)"
    fi
}

# Validate --claude-version before any host change (the value is never
# echoed): stable, latest or a strict X.Y.Z, and not with --claude-binary.
check_claude_version() {
    if [ "$CLAUDE_VERSION_GIVEN" -eq 1 ] && [ -n "$CLAUDE_SRC" ]; then
        fail 2 "--claude-version cannot be used with --claude-binary (see --help)"
    fi
    [[ "$CLAUDE_VERSION" =~ $CLAUDE_CHANNEL_RE ]] ||
        fail 2 "--claude-version must be stable, latest or X.Y.Z (see --help)"
}

# Validate --claude-binary before any host change (the value is never
# echoed). The file must be owned by root or by the sudo caller (SUDO_UID)
# and not writable by group or others. Records the device:inode and size of
# the file in CLAUDE_SRC_ID and CLAUDE_SRC_SIZE, checked again on copy.
check_claude_binary() {
    local id owner mode
    CLAUDE_SRC_ID=
    CLAUDE_SRC_SIZE=
    if [ -n "$CLAUDE_SRC" ]; then
        case "$CLAUDE_SRC" in
            /*) ;;
            *) fail 1 "--claude-binary must be an absolute path; nothing was changed" ;;
        esac
        [ ! -L "$CLAUDE_SRC" ] ||
            fail 1 "--claude-binary is a symlink; give the file itself; nothing was changed"
        [ -e "$CLAUDE_SRC" ] || fail 1 "--claude-binary file not found; nothing was changed"
        [ -f "$CLAUDE_SRC" ] ||
            fail 1 "--claude-binary is not a regular file; nothing was changed"
        [ -r "$CLAUDE_SRC" ] && [ -x "$CLAUDE_SRC" ] ||
            fail 1 "--claude-binary is not a readable executable file; nothing was changed"
        id=$(stat -c %u:%a:%d:%i:%s -- "$CLAUDE_SRC" 2>/dev/null) ||
            fail 1 "--claude-binary cannot be inspected; nothing was changed"
        owner=${id%%:*}
        id=${id#*:}
        mode=${id%%:*}
        id=${id#*:}
        CLAUDE_SRC_SIZE=${id##*:}
        CLAUDE_SRC_ID=${id%:*}
        if [ "$owner" != 0 ] &&
            { [[ ! "${SUDO_UID:-}" =~ ^[0-9]+$ ]] || [ "$owner" != "$SUDO_UID" ]; }; then
            fail 1 "--claude-binary is not owned by root or the invoking user (SUDO_UID);" \
                "nothing was changed"
        fi
        if [[ ! "$mode" =~ ^[0-7]{1,4}$ ]] || ((8#$mode & 8#022)); then
            fail 1 "--claude-binary is writable by group or others; nothing was changed"
        fi
        if [ "$CLAUDE_SRC_SIZE" -le 0 ] || [ "$CLAUDE_SRC_SIZE" -gt "$CLAUDE_MAX_BYTES" ]; then
            fail 1 "--claude-binary is empty or larger than 1 GiB; nothing was changed"
        fi
    fi
    readonly CLAUDE_SRC_ID CLAUDE_SRC_SIZE
}

# True when the stat "%u:%a" output $1 names an owner root or the sudo caller
# (SUDO_UID) and a mode without group/other write.
trusted_owner_mode() {
    local owner=${1%%:*} mode=${1#*:}
    { [ "$owner" = 0 ] || { [[ "${SUDO_UID:-}" =~ ^[0-9]+$ ]] && [ "$owner" = "$SUDO_UID" ]; }; } &&
        [[ "$mode" =~ ^[0-7]{1,4}$ ]] && ! ((8#$mode & 8#022))
}

# True when every parent directory of the canonical absolute path $1, from
# "/" to its direct parent, is owned by root or the sudo caller (SUDO_UID)
# and either not writable by group or others or sticky (mode 1xxx, such as
# /tmp): nobody else can then rename or replace a path component between
# the checks and the copy. stat without -L; a failing stat is a refusal.
wheelhouse_parents_ok() {
    local path=$1 id mode
    while [ "$path" != / ]; do
        path=${path%/*}
        [ -n "$path" ] || path=/
        id=$(stat -c %u:%a -- "$path" 2>/dev/null) || return 1
        mode=${id#*:}
        [[ "$mode" =~ ^[0-7]{1,4}$ ]] || return 1
        # Sticky: only the owner rule applies (mode 0 has no write bit).
        if ((8#$mode & 8#1000)); then
            id="${id%%:*}:0"
        fi
        trusted_owner_mode "$id" || return 1
    done
}

# Validate --wheelhouse before any host change (the path and the bundle's
# content are never echoed): see the header. Sets WHEEL_NAMES to the wheel
# names of SHA256SUMS (empty without --wheelhouse).
check_wheelhouse() {
    local dir=$WHEELHOUSE real sums id size content line name core found
    local -A seen=()
    WHEEL_NAMES=()
    if [ -n "$dir" ]; then
        case "$dir" in
            /*) ;;
            *) fail 1 "--wheelhouse must be an absolute path; nothing was changed" ;;
        esac
        [ ! -L "$dir" ] ||
            fail 1 "--wheelhouse is a symlink; give the directory itself; nothing was changed"
        [ -d "$dir" ] || fail 1 "--wheelhouse is not a directory; nothing was changed"
        id=$(stat -c %u:%a -- "$dir" 2>/dev/null) ||
            fail 1 "--wheelhouse cannot be inspected; nothing was changed"
        trusted_owner_mode "$id" ||
            fail 1 "--wheelhouse is not owned by root or the invoking user (SUDO_UID) or is" \
                "writable by group or others; nothing was changed"
        real=$(realpath -e -- "$dir" 2>/dev/null) && [ "$real" = "$dir" ] ||
            fail 1 "--wheelhouse is not a canonical path (no symlink component, '.', '..'," \
                "'//' or trailing '/'); nothing was changed"
        wheelhouse_parents_ok "$dir" ||
            fail 1 "a parent directory of --wheelhouse is not owned by root or the invoking user" \
                "(SUDO_UID) or is writable by group or others (a sticky directory such as /tmp is" \
                "allowed); nothing was changed"
        sums="$dir/$WHEEL_SUMS"
        if ! { [ ! -L "$sums" ] && [ -f "$sums" ] &&
            id=$(stat -c %u:%a:%s -- "$sums" 2>/dev/null) &&
            trusted_owner_mode "${id%:*}" && size=${id##*:} &&
            [[ "$size" =~ ^[0-9]{1,10}$ ]] && [ "$size" -gt 0 ] &&
            [ "$size" -le "$WHEEL_SUMS_MAX_BYTES" ]; }; then
            fail 1 "--wheelhouse has no usable SHA256SUMS (a regular file, not a symlink," \
                "owned by root or the invoking user, not group/other writable, at most 1 MiB);" \
                "nothing was changed"
        fi
        content=$(head -c "$((WHEEL_SUMS_MAX_BYTES + 1))" -- "$sums" 2>/dev/null | tr '\000' '?'
            printf x)
        content=${content%x}
        if [ -z "$content" ] || [ "${#content}" -gt "$WHEEL_SUMS_MAX_BYTES" ] ||
            [ "${content: -1}" != $'\n' ]; then
            fail 1 "--wheelhouse SHA256SUMS is not in the expected format; nothing was changed"
        fi
        while IFS= read -r line; do
            if [[ ! "$line" =~ $WHEEL_LINE_RE ]] || [ -n "${seen[${BASH_REMATCH[1]}]:-}" ] ||
                [ "${#WHEEL_NAMES[@]}" -ge "$WHEEL_MAX_COUNT" ]; then
                fail 1 "--wheelhouse SHA256SUMS is not in the expected format (1 to" \
                    "$WHEEL_MAX_COUNT lines '<sha256>  <name>.whl', no name twice); nothing was changed"
            fi
            name=${BASH_REMATCH[1]}
            seen[$name]=1
            WHEEL_NAMES+=("$name")
        done <<<"${content%$'\n'}"
        for name in "${WHEEL_NAMES[@]}"; do
            [ ! -L "$dir/$name" ] && [ -f "$dir/$name" ] ||
                fail 1 "--wheelhouse SHA256SUMS names a wheel that is missing, a symlink or not" \
                    "a regular file; nothing was changed"
        done
        for core in "${WHEEL_CORE[@]}"; do
            found=0
            shopt -s nocasematch
            for name in "${WHEEL_NAMES[@]}"; do
                if [[ "$name" == "$core"-* ]]; then
                    found=1
                    break
                fi
            done
            shopt -u nocasematch
            [ "$found" -eq 1 ] ||
                fail 1 "--wheelhouse lacks a required wheel ($core); nothing was changed"
        done
    fi
    readonly WHEEL_NAMES
}

# --wheelhouse: copy the validated bundle into a new temporary directory of
# the agent in its home (mktemp -d, name checked) and verify it there before
# any pip. Root only reads DIR: tar streams SHA256SUMS and the wheels it names
# (no other file); the agent extracts them, checks that only regular files
# arrived and runs sha256sum -c --strict on the copy (argv, no shell, output
# never shown). Sets WHEEL_STAGE (removed by remove_wheel_stage, also from
# the EXIT trap) and PIP_SOURCE. Any failure removes the copy and stops.
stage_wheelhouse() {
    local tmp bad
    tmp=$(as_agent mktemp -d -- "$WHEEL_STAGE_TEMPLATE") ||
        fail 1 "cannot create a temporary directory for the wheelhouse in $AGENT_HOME; pip not run"
    tmp_name_ok "$tmp" "$AGENT_HOME" .ostack-agent.wheels. ||
        fail 1 "unexpected temporary directory name for the wheelhouse; pip not run"
    WHEEL_STAGE=$tmp
    trap remove_wheel_stage EXIT
    if ! { tar -C "$WHEELHOUSE" -cf - -- "$WHEEL_SUMS" "${WHEEL_NAMES[@]}" 2>/dev/null |
        as_agent tar -C "$tmp" --no-same-permissions -xf - &&
        bad=$(as_agent find "$tmp" -mindepth 1 ! -type f -print -quit) && [ -z "$bad" ] &&
        as_agent env -C "$tmp" sha256sum -c --strict --quiet -- "$WHEEL_SUMS" >/dev/null 2>&1; }; then
        remove_wheel_stage
        fail 1 "copying or verifying the wheelhouse (SHA256SUMS) failed; temporary copy" \
            "removed, pip not run (rebuild the bundle with 'make wheelhouse' and rerun)"
    fi
    PIP_SOURCE=(--no-index --find-links "$tmp")
    say "wheelhouse: ${#WHEEL_NAMES[@]} wheels verified"
}

# Remove the agent's copy of the wheelhouse (as the agent), once. Called after
# pip and from the EXIT trap, so the copy never outlives the script.
remove_wheel_stage() {
    [ -n "${WHEEL_STAGE:-}" ] || return 0
    if as_agent rm -rf -- "$WHEEL_STAGE"; then
        say "wheelhouse: temporary copy removed"
    else
        say "warning: temporary wheelhouse copy $WHEEL_STAGE left in place"
    fi
    WHEEL_STAGE=
}

# --upgrade: pip failed after the old deploy copy was moved aside; name it
# with the advice to check, remove it and rerun (a rerun stops while it
# exists). $1 is what failed.
fail_previous_kept() {
    fail 1 "previous deploy copy kept in $PREV_DEPLOY_DIR: $1 (check it," \
        "remove it as $AGENT_USER, then rerun --upgrade)"
}

# Print at most $2 bytes of the file $1 below $REPO_DIR/.git, read by root
# (NUL bytes shown as "?"). Returns 1 without output when $1 is a symlink,
# not a regular file or larger than $2 bytes. The [ -L/-f ] test is only a
# fast rejection: the file is opened once by dd with O_NOFOLLOW|O_NONBLOCK
# (a symlink swapped in after the test is refused, a FIFO never blocks the
# open nor the read, a directory fails the read), under timeout, and the
# size limit is decided from the bytes actually read (at most $2 + 1).
# LC_ALL=C (exported above) makes ${#data} a byte count.
read_git_file() {
    local data
    [ ! -L "$1" ] && [ -f "$1" ] || return 1
    data=$(/usr/bin/timeout -k 1 5 /usr/bin/dd if="$1" iflag=nofollow,nonblock,fullblock \
        bs=$(($2 + 1)) count=1 status=none 2>/dev/null | tr '\000' '?' && printf x) || return 1
    data=${data%x}
    [ "${#data}" -le "$2" ] || return 1
    printf '%s' "$data"
}

# True when no directory from $REPO_DIR/.git/refs down to the loose ref file
# of branch $1 is a symlink.
ref_dirs_ok() {
    local dir="$REPO_DIR/.git/refs" rest="heads/$1"
    while [[ "$rest" == */* ]]; do
        [ ! -L "$dir" ] || return 1
        dir+="/${rest%%/*}"
        rest=${rest#*/}
    done
    [ ! -L "$dir" ]
}

# Set BUILD_COMMIT to the 40-hex commit of the checkout, or empty when it is
# unknown, by reading files of $REPO_DIR/.git only (git is never run, see
# the header). Never fails.
resolve_build_commit() {
    local git="$REPO_DIR/.git" name ref line packed nl=$'\n'
    BUILD_COMMIT=
    [ ! -L "$git" ] && [ -d "$git" ] || return 0
    line=$(read_git_file "$git/HEAD" "$GIT_HEAD_MAX_BYTES") || return 0
    line=${line%%"$nl"*}
    if [[ "$line" =~ $GIT_HASH_RE ]]; then
        BUILD_COMMIT=$line
        return 0
    fi
    [[ "$line" =~ $GIT_BRANCH_RE ]] || return 0
    name=${BASH_REMATCH[1]}
    ref="refs/heads/$name"
    case "$ref" in
        *..* | *//* | */.* | */ | *.lock) return 0 ;;
    esac
    ref_dirs_ok "$name" || return 0
    if [ -e "$git/$ref" ] || [ -L "$git/$ref" ]; then
        line=$(read_git_file "$git/$ref" "$GIT_HEAD_MAX_BYTES") || return 0
        line=${line%%"$nl"*}
        if [[ "$line" =~ $GIT_HASH_RE ]]; then
            BUILD_COMMIT=$line
        fi
        return 0
    fi
    packed=$(read_git_file "$git/packed-refs" "$GIT_PACKED_REFS_MAX_BYTES") || return 0
    # The first exact line "<40 hex> refs/heads/<name>" (the quoted ref is
    # matched literally; "#" and "^" lines never match).
    if [[ "$nl$packed$nl" =~ $nl([0-9a-f]{40})" $ref"$nl ]]; then
        BUILD_COMMIT=${BASH_REMATCH[1]}
    fi
    return 0
}

# Write BUILD_COMMIT (when known) as the agent to BUILD_COMMIT_REL of the new
# deploy copy $1, before pip: src/ostack_agent must be a directory (not a
# symlink) and the file must not exist (nor a symlink); tee as the agent, no
# shell, only the validated hash is written. Prints the build commit line.
# Returns 1 when the file could not be written.
write_build_commit() {
    local dir="$1/${BUILD_COMMIT_REL%/*}" dest="$1/$BUILD_COMMIT_REL"
    if [[ ! "${BUILD_COMMIT:-}" =~ $GIT_HASH_RE ]]; then
        say "build commit: unknown (no usable git metadata); --version shows the package version only"
        return 0
    fi
    as_agent test -d "$dir" && ! as_agent test -L "$dir" && ! agent_exists "$dest" &&
        printf '%s\n' "$BUILD_COMMIT" | as_agent tee -- "$dest" >/dev/null || return 1
    say "build commit: ${BUILD_COMMIT:0:12}"
}

# Create the venv and install the deploy copy into it, as the agent user.
# An existing venv is left alone (upgrades are a separate step); the pip
# hint for the extras is printed only when EXTRAS_CHECK_PY does not pass.
setup_venv() {
    if agent_exists "$VENV_DIR"; then
        say "venv $VENV_DIR exists; skipped (not modified)"
        # Read-only check as the agent; any failure prints the pip hint.
        if as_agent "$VENV_DIR/bin/python" -I -c "$EXTRAS_CHECK_PY" >/dev/null 2>&1; then
            say "extras [osc,tui] already installed"
        else
            say "to add the extras, as $AGENT_USER: $VENV_DIR/bin/pip install '${DEPLOY_DIR}${PIP_EXTRAS}'"
        fi
        return 0
    fi
    if ! as_agent "$PYTHON" -m venv "$VENV_DIR" ||
        ! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "${PIP_SOURCE[@]}" "$PIP_TARGET"; then
        as_agent rm -rf -- "$VENV_DIR"
        if [ "${HAVE_PREV:-0}" -eq 1 ]; then
            fail_previous_kept "venv setup or pip install failed; partial venv removed$PIP_HINT"
        fi
        if [ "$INSTALL_EXTRAS" -eq 1 ]; then
            fail 1 "venv setup or pip install failed; partial venv removed$PIP_HINT." \
                "Rerun with --no-extras to skip the [osc,tui] extras (ostack os can then" \
                "use openstack_cli in config.yaml)"
        fi
        fail 1 "venv setup or pip install failed; partial venv removed$PIP_HINT, rerun to retry"
    fi
    if [ "$INSTALL_EXTRAS" -eq 1 ]; then
        say "venv created in $VENV_DIR with ostack-agent and the [osc,tui] extras installed"
    else
        say "venv created in $VENV_DIR with ostack-agent installed; extras skipped (--no-extras)"
        say "to add them later, as $AGENT_USER: $VENV_DIR/bin/pip install '${DEPLOY_DIR}${PIP_EXTRAS}'"
    fi
}

# --upgrade: replace the deploy copy, as the agent. The new copy is extracted
# into a new directory of the agent (mktemp -d, name checked), then the
# current copy is renamed to PREV_DEPLOY_DIR and the new one renamed into
# DEPLOY_DIR (mv -T, no file is written over an old one). Sets HAVE_PREV
# (1 when a previous copy was moved aside). Nothing is changed when
# DEPLOY_DIR is a symlink or not a directory or PREV_DEPLOY_DIR exists; a
# failed extraction removes the temporary directory and keeps the old copy.
upgrade_deploy_copy() {
    local tmp
    HAVE_PREV=0
    if as_agent test -L "$DEPLOY_DIR"; then
        fail 1 "$DEPLOY_DIR is a symlink; remove it first; nothing was changed"
    fi
    if as_agent test -e "$DEPLOY_DIR"; then
        as_agent test -d "$DEPLOY_DIR" ||
            fail 1 "$DEPLOY_DIR is not a directory; remove it first; nothing was changed"
        HAVE_PREV=1
    fi
    if agent_exists "$PREV_DEPLOY_DIR"; then
        fail 1 "$PREV_DEPLOY_DIR exists (left by an earlier upgrade); check it, remove" \
            "it as $AGENT_USER and rerun; nothing was changed"
    fi
    tmp=$(as_agent mktemp -d -- "$NEW_DEPLOY_TEMPLATE") ||
        fail 1 "cannot create a temporary directory in $AGENT_HOME; nothing was changed"
    tmp_name_ok "$tmp" "$AGENT_HOME" .ostack-agent.new. ||
        fail 1 "unexpected temporary directory name; deploy copy not changed"
    # Root only reads the repo; the user extracts into its own directory.
    if ! tar -C "$REPO_DIR" --exclude=__pycache__ --exclude='*.egg-info' --exclude="$BUILD_COMMIT_REL" \
        -cf - -- "${DEPLOY_ITEMS[@]}" |
        as_agent tar -C "$tmp" --no-same-permissions -xf -; then
        as_agent rm -rf -- "$tmp"
        fail 1 "extracting the new deploy copy failed; temporary directory removed;" \
            "the deploy copy is not changed"
    fi
    if ! write_build_commit "$tmp"; then
        as_agent rm -rf -- "$tmp"
        fail 1 "writing the build commit into the new deploy copy failed; temporary" \
            "directory removed; the deploy copy is not changed"
    fi
    if [ "$HAVE_PREV" -eq 1 ] && ! as_agent mv -T -- "$DEPLOY_DIR" "$PREV_DEPLOY_DIR"; then
        as_agent rm -rf -- "$tmp"
        fail 1 "cannot move $DEPLOY_DIR aside; temporary directory removed; deploy copy" \
            "not changed"
    fi
    if ! as_agent mv -T -- "$tmp" "$DEPLOY_DIR"; then
        as_agent rm -rf -- "$tmp"
        if [ "$HAVE_PREV" -eq 1 ]; then
            as_agent mv -T -- "$PREV_DEPLOY_DIR" "$DEPLOY_DIR" ||
                fail 1 "old deploy copy left in $PREV_DEPLOY_DIR: the new copy could not" \
                    "be put in place nor the old one restored"
        fi
        fail 1 "cannot put the new deploy copy in place; temporary directory removed;" \
            "deploy copy not changed"
    fi
    if [ "$HAVE_PREV" -eq 1 ]; then
        say "deploy copy $DEPLOY_DIR replaced; previous copy kept in"
        say "  $PREV_DEPLOY_DIR until pip succeeds"
    else
        say "deploy copy created in $DEPLOY_DIR"
    fi
}

# --upgrade: reinstall the package from the new deploy copy into an existing
# venv, as the agent, even when its version is unchanged (dependencies and
# extras upgraded if needed, then the package alone force-reinstalled). A
# missing venv is created as in a first run. The previous deploy copy is
# removed only after pip succeeds; on failure it is kept and named.
upgrade_venv() {
    if ! agent_exists "$VENV_DIR"; then
        setup_venv
    elif ! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "${PIP_SOURCE[@]}" --upgrade "$PIP_TARGET" ||
        ! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "${PIP_SOURCE[@]}" --force-reinstall --no-deps "$DEPLOY_DIR"; then
        if [ "$HAVE_PREV" -eq 1 ]; then
            fail_previous_kept "pip install of the new deploy copy failed and the venv may be partly upgraded$PIP_HINT"
        fi
        fail 1 "pip install of the new deploy copy failed; the venv may be partly" \
            "upgraded$PIP_HINT; rerun --upgrade to retry"
    else
        if [ "$INSTALL_EXTRAS" -eq 1 ]; then
            say "venv $VENV_DIR upgraded: ostack-agent reinstalled with the [osc,tui] extras"
        else
            say "venv $VENV_DIR upgraded: ostack-agent reinstalled; extras skipped (--no-extras)"
        fi
    fi
    if [ "$HAVE_PREV" -eq 1 ]; then
        if as_agent rm -rf -- "$PREV_DEPLOY_DIR"; then
            say "previous deploy copy $PREV_DEPLOY_DIR removed"
        else
            say "warning: previous deploy copy $PREV_DEPLOY_DIR left in place"
        fi
    fi
    if [ "$CLAUDE_VERSION_GIVEN" -eq 1 ] || [ -n "$CLAUDE_SRC" ]; then
        say "upgrade: config, clouds.yaml, ssh keys, the public key copy"
        say "  and the audit log were not touched"
    else
        say "upgrade: config, clouds.yaml, ssh keys, the public key copy, the Claude CLI"
        say "  and the audit log were not touched"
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

# Read the version of the provider CLI just installed (from --claude-binary
# or by the official installer run by this script, also with --upgrade
# --claude-version), or of the temporary copy of --upgrade --claude-binary
# given as $1 (default CLAUDE_BIN), run as the agent in a new session without
# a controlling terminal (setsid, stdin /dev/null, stderr dropped, stdout a
# pipe), so it cannot reach the terminal of root. Sets INSTALLED_VERSION to a
# strict X.Y.Z match or empty, never to the raw output. Without the installer
# or --claude-binary an existing CLI (agent-controlled) is never executed.
read_claude_version() {
    local out
    INSTALLED_VERSION=
    if out=$(as_agent /usr/bin/setsid -w /usr/bin/timeout -k 5 30 "${1:-$CLAUDE_BIN}" --version \
        2>/dev/null </dev/null | head -c 256) &&
        [[ "${out%%$'\n'*}" =~ $CLAUDE_VERSION_RE ]]; then
        INSTALLED_VERSION=${BASH_REMATCH[1]}
    fi
}

# Print the version read by read_claude_version (first run only).
report_claude_version() {
    read_claude_version
    if [ -n "$INSTALLED_VERSION" ]; then
        say "provider CLI: installed (version $INSTALLED_VERSION)"
    else
        say "provider CLI: installed (version unknown)"
    fi
}

# Stream the source file (root's stdin, opened once by the caller) to a new
# file of the agent. The opened file must be the one validated earlier.
copy_claude_binary() {
    [ -f /dev/stdin ] && [ "$(stat -L -c %d:%i -- /dev/stdin)" = "$CLAUDE_SRC_ID" ] &&
        as_agent tee -- "$1" >/dev/null
}

# Copy --claude-binary (opened by root, read only) to a new temporary file
# of the agent in LOCAL_BIN_DIR (name checked; a failed mktemp or an
# unexpected name stops via cli_fail), check its size against the validated
# one and chmod 0755, all as the agent. Sets CLAUDE_TMP. Returns 1 after a
# failed copy, size check or chmod, with the temporary file removed.
stage_claude_binary() {
    CLAUDE_TMP=$(as_agent mktemp -- "$LOCAL_BIN_DIR/.claude.XXXXXX") ||
        cli_fail "cannot create a temporary file in $LOCAL_BIN_DIR" "provider CLI not installed"
    tmp_name_ok "$CLAUDE_TMP" "$LOCAL_BIN_DIR" .claude. ||
        cli_fail "unexpected temporary file name" "provider CLI not installed"
    if ! { [ ! -L "$CLAUDE_SRC" ] && [ -f "$CLAUDE_SRC" ] &&
        copy_claude_binary "$CLAUDE_TMP" 2>/dev/null <"$CLAUDE_SRC" &&
        [ "$(as_agent stat -c %s -- "$CLAUDE_TMP")" = "$CLAUDE_SRC_SIZE" ] &&
        as_agent chmod 0755 -- "$CLAUDE_TMP"; }; then
        as_agent rm -f -- "$CLAUDE_TMP"
        return 1
    fi
}

# HTTPS GET of the fixed installer URL as the agent into $1 (/dev/null for
# the connectivity check, else the agent's temporary file) within $2
# seconds: no curl config file (-q), HTTPS only, also on redirects (at most
# 3), HTTP errors fail, size capped, no output shown, stdin /dev/null.
# The only curl command of this script.
agent_fetch_installer() {
    as_agent /usr/bin/timeout -k 5 "$(($2 + 10))" /usr/bin/curl -q --silent --fail --location \
        --proto =https --proto-redir =https --max-redirs 3 --connect-timeout 10 \
        --max-time "$2" --max-filesize "$CLAUDE_INSTALLER_MAX_BYTES" --output "$1" \
        --url "$CLAUDE_INSTALLER_URL" </dev/null >/dev/null 2>&1
}

# Install a missing Claude CLI online with the official installer, every
# step as the agent: connectivity check, download to a new file of the
# agent (name checked), size and "#!" checked, then that file is run with
# bash (an argument, never stdin or a pipe) in a new session without
# terminal, stdin /dev/null, output dropped, under a fixed time limit.
# Root never runs or opens the download. Any failure removes the temporary
# file and stops (exit 1) with a fixed message. With --upgrade the same
# installer moves an existing CLI to the pinned CLAUDE_VERSION; the version
# is then only read into INSTALLED_VERSION (checked by the caller).
install_claude_online() {
    local tmp size offline
    offline="provider CLI not installed. Install it offline with --claude-binary"
    offline+=" /absolute/path/to/claude, or run the online install on a bastion or host"
    offline+=" with internet access. The earlier steps are done and kept; rerun with one"
    offline+=" of these to finish the setup"
    if [ "$UPGRADE" -eq 0 ]; then
        say "provider CLI: $CLAUDE_BIN missing; installing it online with the official"
        say "  installer as $AGENT_USER ($CLAUDE_VERSION)"
    fi
    if ! agent_fetch_installer /dev/null "$CLAUDE_PROBE_SECONDS"; then
        cli_fail "cannot reach the official Claude CLI installer over HTTPS as $AGENT_USER" \
            "$offline"
    fi
    tmp=$(as_agent mktemp -- "$LOCAL_DIR/.claude-install.XXXXXX") ||
        cli_fail "cannot create a temporary file in $LOCAL_DIR" "provider CLI not installed"
    tmp_name_ok "$tmp" "$LOCAL_DIR" .claude-install. ||
        cli_fail "unexpected temporary file name" "provider CLI not installed"
    if ! { agent_fetch_installer "$tmp" "$CLAUDE_FETCH_SECONDS" &&
        size=$(as_agent stat -c %s -- "$tmp") &&
        [[ "$size" =~ ^[0-9]{1,10}$ ]] && [ "$size" -gt 0 ] &&
        [ "$size" -le "$CLAUDE_INSTALLER_MAX_BYTES" ] &&
        [ "$(as_agent head -c 2 -- "$tmp")" = '#!' ]; }; then
        as_agent rm -f -- "$tmp"
        cli_fail "downloading the official Claude CLI installer failed (or it is empty," \
            "too large or not a script); temporary file removed" "provider CLI not installed"
    fi
    if ! as_agent /usr/bin/setsid -w /usr/bin/timeout -k 10 "$CLAUDE_INSTALL_SECONDS" \
        /usr/bin/bash -- "$tmp" "$CLAUDE_VERSION" </dev/null >/dev/null 2>&1; then
        as_agent rm -f -- "$tmp"
        cli_fail "the official Claude CLI installer failed or timed out; temporary file" \
            "removed" "provider CLI not installed (rerun to retry, or use --claude-binary)"
    fi
    if ! as_agent test -e "$CLAUDE_BIN"; then
        as_agent rm -f -- "$tmp"
        cli_fail "the official Claude CLI installer finished but $CLAUDE_BIN is missing;" \
            "temporary file removed" "provider CLI not installed"
    fi
    if [ "$UPGRADE" -eq 1 ]; then
        read_claude_version
    else
        say "provider CLI installed: $CLAUDE_BIN (official installer)"
        report_claude_version
    fi
    as_agent rm -f -- "$tmp" || say "warning: temporary file $tmp left in place"
}

# ~/.local and ~/.local/bin of the agent: a symlink or non-directory stops
# (exit 1) before any download; missing ones are created as the agent.
prepare_local_dirs() {
    local d
    for d in "$LOCAL_DIR" "$LOCAL_BIN_DIR"; do
        if as_agent test -L "$d"; then
            cli_fail "$d is a symlink; remove it first" "provider CLI not installed"
        fi
        if as_agent test -e "$d" && ! as_agent test -d "$d"; then
            cli_fail "$d is not a directory; remove it first" "provider CLI not installed"
        fi
    done
    for d in "$LOCAL_DIR" "$LOCAL_BIN_DIR"; do
        if ! as_agent test -d "$d"; then
            as_agent mkdir -m 0700 -- "$d" ||
                cli_fail "cannot create $d" "provider CLI not installed"
        fi
    done
}

# --upgrade --claude-version X.Y.Z: run the official installer with the pin
# (install_claude_online, after the deploy copy and venv were upgraded), then
# the new CLI must report exactly that version. Its output is never shown.
upgrade_provider_cli() {
    say "provider CLI: upgrading $CLAUDE_BIN to version $CLAUDE_VERSION with the"
    say "  official installer as $AGENT_USER"
    prepare_local_dirs
    install_claude_online
    if [ -z "$INSTALLED_VERSION" ] || [ "$INSTALLED_VERSION" != "$CLAUDE_VERSION" ]; then
        cli_fail "$CLAUDE_BIN does not report the requested version after the installer" \
            "provider CLI not installed"
    fi
    say "provider CLI: upgraded (version $CLAUDE_VERSION)"
}

# --upgrade --claude-binary PATH: replace (or install) the Claude CLI offline,
# after the deploy copy and venv were upgraded. The file is copied to a new
# temporary file of the agent (stage_claude_binary), that copy is run once
# and must report a strict X.Y.Z version, and only then renamed over
# CLAUDE_BIN as the agent (mv -T: atomic, a symlink is replaced as a link, a
# directory is never replaced). Any failure removes the temporary file and
# leaves the old CLI as it was; the old CLI is never run.
upgrade_provider_cli_offline() {
    say "provider CLI: upgrading $CLAUDE_BIN from --claude-binary as $AGENT_USER"
    prepare_local_dirs
    stage_claude_binary ||
        cli_fail "copying --claude-binary failed (or its size changed); temporary file" \
            "removed" "provider CLI not installed"
    read_claude_version "$CLAUDE_TMP"
    if [ -z "$INSTALLED_VERSION" ]; then
        as_agent rm -f -- "$CLAUDE_TMP"
        cli_fail "the --claude-binary file does not report an X.Y.Z version (--version);" \
            "temporary file removed" "provider CLI not installed"
    fi
    if ! as_agent mv -f -T -- "$CLAUDE_TMP" "$CLAUDE_BIN" 2>/dev/null; then
        as_agent rm -f -- "$CLAUDE_TMP"
        cli_fail "cannot put the new provider CLI in place as $CLAUDE_BIN (a directory is" \
            "never replaced); temporary file removed" "provider CLI not installed"
    fi
    say "provider CLI: upgraded (version $INSTALLED_VERSION, from --claude-binary)"
}

# --upgrade, last step (after the final /home/stack check passed): run
# "ostack-agent doctor" of the upgraded venv once as the agent, with the
# clean environment of as_agent, in a new session without terminal, stdin
# /dev/null, under the fixed time limit DOCTOR_SECONDS and without any
# option. Its stdout and stderr go through a pipe (the agent never gets
# root's terminal) and are shown unparsed, only printable ASCII, tabs and
# newlines kept, at most DOCTOR_MAX_BYTES. Only its exit code is used: 0
# passed, 1 FAIL reported, anything else did not complete (never echoed).
# The upgrade is never rolled back.
run_upgrade_doctor() {
    local rc
    say "upgrade: running ostack-agent doctor as $AGENT_USER"
    set +e
    as_agent /usr/bin/setsid -w /usr/bin/timeout -k 5 "$DOCTOR_SECONDS" "$VENV_DIR/bin/ostack-agent" doctor </dev/null 2>&1 |
        /usr/bin/tr -cd '\011\012\040-\176' | /usr/bin/head -c "$DOCTOR_MAX_BYTES"
    rc=${PIPESTATUS[0]}
    set -e
    case "$rc" in
        0) say "upgrade: ostack-agent doctor passed" ;;
        1) fail 1 "upgrade done, but ostack-agent doctor reported FAIL (see above); fix it," \
            "then run 'ostack-agent doctor' as $AGENT_USER (the upgrade is not rolled back)" ;;
        *) fail 1 "upgrade done, but ostack-agent doctor did not complete (time limit or" \
            "missing command); run 'ostack-agent doctor' as $AGENT_USER (the upgrade is not" \
            "rolled back)" ;;
    esac
}

# Claude CLI of the agent at CLAUDE_BIN: an existing one is kept (no network
# access, never run); a missing one is installed from --claude-binary (root
# only reads the source, the agent writes every file in its home) or online
# with the official installer (install_claude_online). The final step
# is a hard link (ln fails when CLAUDE_BIN appeared meanwhile, so it is
# never overwritten), then the temporary name is removed.
setup_provider_cli() {
    if agent_exists "$CLAUDE_BIN"; then
        say "provider CLI $CLAUDE_BIN exists; skipped (not overwritten)"
        say "provider CLI: installed (version not checked; an existing CLI is never run)"
        return 0
    fi
    prepare_local_dirs
    if [ -z "$CLAUDE_SRC" ]; then
        install_claude_online
        return 0
    fi
    if ! { stage_claude_binary && as_agent ln -T -- "$CLAUDE_TMP" "$CLAUDE_BIN"; }; then
        as_agent rm -f -- "$CLAUDE_TMP"
        fail 1 "installing the provider CLI failed (an existing $CLAUDE_BIN is never" \
            "overwritten); temporary file removed"
    fi
    as_agent rm -f -- "$CLAUDE_TMP" || say "warning: temporary file $CLAUDE_TMP left in place"
    say "provider CLI installed: $CLAUDE_BIN (from --claude-binary)"
    report_claude_version
}

parse_args "$@"
check_upgrade
check_claude_version
check_claude_binary
check_wheelhouse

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
resolve_build_commit
readonly BUILD_COMMIT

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

if [ "$UPGRADE" -eq 1 ] && ! id -u -- "$AGENT_USER" >/dev/null 2>&1; then
    fail 1 "user $AGENT_USER does not exist; run without --upgrade first; nothing was changed"
fi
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
if [ "$UPGRADE" -eq 1 ]; then
    # The bundle is verified before the deploy copy is replaced.
    [ -z "$WHEELHOUSE" ] || stage_wheelhouse
    upgrade_deploy_copy
    upgrade_venv
    remove_wheel_stage
    if [ "$CLAUDE_VERSION_GIVEN" -eq 1 ]; then
        upgrade_provider_cli
    elif [ -n "$CLAUDE_SRC" ]; then
        upgrade_provider_cli_offline
    fi
else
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
        tar -C "$REPO_DIR" --exclude=__pycache__ --exclude='*.egg-info' --exclude="$BUILD_COMMIT_REL" \
            -cf - -- "${DEPLOY_ITEMS[@]}" |
            as_agent tar -C "$DEPLOY_DIR" --no-same-permissions -xf -
        say "deploy copy created in $DEPLOY_DIR"
        write_build_commit "$DEPLOY_DIR" ||
            fail 1 "writing the build commit into $DEPLOY_DIR failed; remove that deploy" \
                "copy as $AGENT_USER and rerun"
    fi

    # Staged only when pip will run (an existing venv is kept as it is).
    if [ -n "$WHEELHOUSE" ]; then
        if agent_exists "$VENV_DIR"; then
            say "wheelhouse: not used (the existing venv is kept; no pip is run)"
        else
            stage_wheelhouse
        fi
    fi
    setup_venv
    remove_wheel_stage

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
    setup_provider_cli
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
if [ "$UPGRADE" -eq 1 ]; then
    run_upgrade_doctor
fi
