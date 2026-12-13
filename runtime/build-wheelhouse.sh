#!/bin/bash
# build-wheelhouse.sh: download an offline bundle ("wheelhouse") of the
# dependencies of ostack-agent for a RHEL 9 runtime host (CPython 3.9,
# x86_64, glibc 2.34). Run by a developer, not as root, on a machine with
# network access, usually through "make wheelhouse"; the directory is then
# copied to the runtime host. The project itself is not in the bundle: the
# deploy copy is still built from the source checkout.
#
# Steps:
#   1. the output directory (default <repo>/wheelhouse, where <repo> is the
#      parent directory of this script, not the current directory) must not
#      exist in any form (directory, empty directory, file or symlink): a
#      bundle is never overwritten or merged. It is created with mode 0755.
#   2. a new staging directory (mktemp -d under /tmp, mode 0700, never
#      inside <repo>) receives a copy of pyproject.toml, README.md and src/
#      of <repo> (symlinks copied as symlinks). pip prepares the project
#      metadata in that copy, so no build file (src/*.egg-info, build/) is
#      ever written to the checkout.
#   3. one "python -m pip download" (argument list, no shell) with
#      --only-binary=:all: and the target tags (cp, 3.9, cp39, manylinux
#      x86_64 up to glibc 2.34) for "<staging>[osc,tui]" plus the build
#      requirements setuptools>=61 and wheel, so that a later
#      "pip install --no-index" of the deploy copy needs no network. The
#      dev extra is not included. The interpreter is <repo>/.venv/bin/python
#      when present (the same venv as the Makefile), otherwise
#      /usr/bin/python3; no option or variable selects another one.
#   4. SHA256SUMS (sha256sum format, the *.whl files in name order) is
#      written in the output directory; the bundle must hold a wheel of
#      openstacksdk, PyYAML, typer, setuptools and wheel.
# Any failure after step 1 removes the directory this run created (only
# that directory) and exits 1. The staging directory of step 2 is always
# removed on exit (success, failure, INT/TERM/HUP), only when this run
# created it and it is not a symlink; when that removal fails, one fixed
# warning line is printed and the exit code is unchanged. The pip output
# is shown as it is.
#
# Options: --output DIR, -h|--help. No argument value is ever echoed except
# the output path printed after success.
#
# Exit codes: 0 bundle written, 1 refused or failed, 2 usage error.
set -euo pipefail
export PATH=/usr/bin:/bin
export LC_ALL=C
umask 022

REPO=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
readonly REPO
readonly VENV_PYTHON="$REPO/.venv/bin/python"
readonly SYSTEM_PYTHON=/usr/bin/python3
# Parent of the staging copy of the project; TMPDIR is not used.
readonly STAGING_PARENT=/tmp
# Target tags: RHEL 9 has glibc 2.34; manylinux2014 also covers
# manylinux2010 and manylinux1 in pip.
readonly PLATFORMS=(
    manylinux_2_34_x86_64
    manylinux_2_28_x86_64
    manylinux_2_24_x86_64
    manylinux_2_17_x86_64
    manylinux2014_x86_64
)
# Wheel name prefixes (case-insensitive) that a usable bundle must hold.
readonly CORE=(openstacksdk pyyaml typer setuptools wheel)

OUTPUT=
CREATED=0
DONE=0
STAGING=
STAGED=0

say() {
    printf '%s\n' "$*"
}

fail() {
    local code=$1
    shift
    printf 'build-wheelhouse: %s\n' "$*" >&2
    exit "$code"
}

usage() {
    say "usage: build-wheelhouse.sh [--output DIR] [-h|--help]"
    say "Downloads the wheels of ostack-agent's dependencies (extras osc and tui)"
    say "plus setuptools and wheel for CPython 3.9 on x86_64 RHEL 9 into a new"
    say "directory (default: wheelhouse/ in the repository) and writes SHA256SUMS."
    say "Run as a normal user with network access; never as root."
}

parse_args() {
    local seen=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            -h | --help)
                [ "$#" -eq 1 ] && [ "$seen" -eq 0 ] || fail 2 "--help takes no other argument"
                usage
                exit 0
                ;;
            --output)
                [ "$seen" -eq 0 ] || fail 2 "--output given more than once"
                [ "$#" -ge 2 ] || fail 2 "--output needs a value"
                [ -n "$2" ] || fail 2 "--output value is empty"
                OUTPUT=$2
                seen=1
                shift 2
                ;;
            *)
                fail 2 "unknown argument; see --help"
                ;;
        esac
    done
    if [ -z "$OUTPUT" ]; then
        OUTPUT="$REPO/wheelhouse"
    fi
    case "$OUTPUT" in
        /*) ;;
        *) OUTPUT="$PWD/$OUTPUT" ;;
    esac
}

check_not_root() {
    [ "$(id -u)" != 0 ] || fail 1 "must not be run as root"
}

pick_python() {
    if [ -x "$VENV_PYTHON" ]; then
        PYTHON=$VENV_PYTHON
    else
        PYTHON=$SYSTEM_PYTHON
    fi
    [ -x "$PYTHON" ] || fail 1 "no python found (.venv/bin/python or /usr/bin/python3)"
}

cleanup() {
    if [ "$STAGED" = 1 ] && [ -d "$STAGING" ] && [ ! -L "$STAGING" ]; then
        rm -rf -- "$STAGING" ||
            printf 'build-wheelhouse: cannot remove the temporary copy of the project; remove it manually\n' >&2
    fi
    if [ "$CREATED" = 1 ] && [ "$DONE" = 0 ] && [ -d "$OUTPUT" ] && [ ! -L "$OUTPUT" ]; then
        rm -rf -- "$OUTPUT" ||
            printf 'build-wheelhouse: cannot remove the partial bundle; remove it manually\n' >&2
    fi
}

create_output() {
    if [ -e "$OUTPUT" ] || [ -L "$OUTPUT" ]; then
        fail 1 "the output path already exists; remove it or choose another --output"
    fi
    mkdir -m 0755 -- "$OUTPUT" 2>/dev/null ||
        fail 1 "cannot create the output directory (does its parent exist?)"
    CREATED=1
}

stage_project() {
    local real
    STAGING=$(mktemp -d -- "$STAGING_PARENT/build-wheelhouse.XXXXXXXXXX" 2>/dev/null) ||
        fail 1 "cannot create a staging directory; the partial bundle was removed"
    STAGED=1
    real=$(cd -- "$STAGING" && pwd -P) ||
        fail 1 "cannot use the staging directory; the partial bundle was removed"
    case "$real/" in
        "${REPO%/}"/*) fail 1 "the staging directory is inside the repository; the partial bundle was removed" ;;
    esac
    chmod 0700 -- "$STAGING" ||
        fail 1 "cannot use the staging directory; the partial bundle was removed"
    cp -R -P -- "$REPO/pyproject.toml" "$REPO/README.md" "$REPO/src" "$STAGING/" ||
        fail 1 "cannot copy the project to the staging directory; the partial bundle was removed"
}

download() {
    local args=(
        -m pip download
        --disable-pip-version-check
        --no-input
        --only-binary=:all:
        --implementation cp
        --python-version 3.9
        --abi cp39
    )
    local platform
    for platform in "${PLATFORMS[@]}"; do
        args+=(--platform "$platform")
    done
    args+=(--dest "$OUTPUT" -- "${STAGING}[osc,tui]" "setuptools>=61" wheel)
    "$PYTHON" "${args[@]}" || fail 1 "pip download failed; the partial bundle was removed"
}

write_sums() {
    local wheels name core found
    shopt -s nullglob
    wheels=("$OUTPUT"/*.whl)
    shopt -u nullglob
    [ "${#wheels[@]}" -gt 0 ] || fail 1 "pip downloaded no wheel; the partial bundle was removed"
    for core in "${CORE[@]}"; do
        found=0
        shopt -s nocasematch
        for name in "${wheels[@]}"; do
            if [[ "${name##*/}" == "$core"-*.whl ]]; then
                found=1
                break
            fi
        done
        shopt -u nocasematch
        [ "$found" = 1 ] ||
            fail 1 "the bundle lacks a required wheel ($core); the partial bundle was removed"
    done
    (
        cd -- "$OUTPUT" || exit 1
        names=()
        for name in "${wheels[@]}"; do
            names+=("${name##*/}")
        done
        sha256sum -- "${names[@]}" >SHA256SUMS
    ) || fail 1 "cannot write SHA256SUMS; the partial bundle was removed"
    WHEEL_COUNT=${#wheels[@]}
}

main() {
    parse_args "$@"
    check_not_root
    pick_python
    trap cleanup EXIT
    trap 'exit 1' INT TERM HUP
    create_output
    stage_project
    download
    write_sums
    DONE=1
    say "wheelhouse: $WHEEL_COUNT wheels and SHA256SUMS in $OUTPUT"
    say "Copy this directory to the runtime host (CPython 3.9, x86_64)."
}

main "$@"
