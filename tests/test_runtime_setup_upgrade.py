"""Tests for ``runtime/setup-runtime-user.sh --upgrade`` (deploy copy + venv).

The whole script runs without root: a probe copy replaces only the
AGENT_HOME constant with a directory under tmp_path and defines fake
functions for the commands that need root or a real user (``id``,
``getent``, ``useradd``, ``chown``, ``chmod``, ...). The fake ``runuser``
records every argv and then runs it for real through ``env -i`` (pip, venv
creation and the /home/stack read check are answered by the fake), so every
file in the "home" is written by a command that went through runuser.
Usage errors run the real script, which stops before any change.
The network is never used: the curl call of the agent is answered by
fake_curl, which writes a fake official installer (FAKE_BODY).
FAKE_CLI_FAIL makes the agent command of that name fail when its argv names
~/.local/bin (the offline CLI upgrade); FAKE_CLI_MKTEMP replaces the output
of the agent's mktemp in ~/.local/bin.
"ostack-agent doctor" at the end of --upgrade is run for real through
env -i, setsid and timeout, with FAKE_DOCTOR (a script outside the home that
logs its argv, environment and stdio, then exits with a set code) in place
of ~/venv/bin/ostack-agent.
"""

import os
import shutil
import subprocess  # nosec B404 - test runs a local script with fixed argv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "setup-runtime-user.sh"
BASH = shutil.which("bash") or "/bin/bash"
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)
HOME_LINE = "readonly AGENT_HOME=/home/ostack-agent\n"
UMASK_LINE = "umask 077\n"

# Fakes, inserted after "umask 077" of the probe copy. Each appends
# "<name>\x1f<argv...>\x1f\n" to FAKE_LOG.
FAKES = r"""
fake_log() {
    printf '%s\037' "$@" >>"$FAKE_LOG"
    printf '\n' >>"$FAKE_LOG"
}
id() {
    fake_log id "$@"
    case "$*" in
        -u) printf '0\n' ;;
        "-u -- ostack-agent")
            [ "$FAKE_USER" = present ] || return 1
            printf '%s\n' "$FAKE_UID"
            ;;
        "-ng -- ostack-agent") printf 'ostack-agent\n' ;;
        "-nG -- ostack-agent") printf '%s\n' "$FAKE_GROUPS" ;;
        *) return 1 ;;
    esac
}
getent() {
    fake_log getent "$@"
    printf 'ostack-agent:x:1501:1501::%s:/bin/bash\n' "$FAKE_HOME"
}
grep() { fake_log grep "$@"; return 1; }
useradd() { fake_log useradd "$@"; return 1; }
chown() { fake_log chown "$@"; }
chmod() { fake_log chmod "$@"; }
install() { fake_log install "$@"; return 1; }
mktemp() { fake_log mktemp "$@"; return 1; }
mv() { fake_log mv "$@"; return 1; }
rm() { fake_log rm "$@"; return 1; }
fake_curl() {
    local out= url= prev= x
    for x in "$@"; do
        case "$prev" in
            --output) out=$x ;;
            --url) url=$x ;;
        esac
        prev=$x
    done
    printf '%s %s\n' "$url" "$out" >>"$FAKE_CURL_LOG"
    if [ "$out" = /dev/null ]; then
        [ "$FAKE_CURL" != offline ]
        return
    fi
    [ "$FAKE_CURL" != fetch-fail ] || return 22
    printf '%s' "$FAKE_BODY" >"$out"
}
runuser() {
    fake_log runuser "$@"
    local a=("$@")
    shift 8
    if [ -n "$FAKE_CLI_FAIL" ] && [ "$1" = "$FAKE_CLI_FAIL" ] &&
        [[ "$*" == *"$FAKE_HOME/.local/bin/"* ]]; then
        [ "$1" != tee ] || /usr/bin/cat >/dev/null
        return 1
    fi
    case "$1" in
        /usr/bin/setsid)
            if [[ "${7:-}" == */venv/bin/ostack-agent ]]; then
                set -- "${@:1:6}" "$FAKE_DOCTOR" "${@:8}"
                "${a[@]:3:5}" "$@"
                return
            fi
            ;;
        /usr/bin/timeout)
            if [ "${5:-}" = /usr/bin/curl ]; then
                fake_curl "$@"
                return
            fi
            ;;
        mktemp)
            if [ -n "$FAKE_MKTEMP" ] && [ "$2" = -d ]; then
                printf '%s\n' "$FAKE_MKTEMP"
                return 0
            fi
            if [ -n "$FAKE_CLI_MKTEMP" ] && [[ "$3" == */.local/bin/* ]]; then
                printf '%s\n' "$FAKE_CLI_MKTEMP"
                return 0
            fi
            ;;
        */bin/pip)
            if [ "$FAKE_PIP_RC" = force ]; then
                [[ " $* " != *" --force-reinstall "* ]]
                return
            fi
            return "$FAKE_PIP_RC"
            ;;
        /usr/bin/python3)
            /usr/bin/mkdir -p -- "$4/bin"
            return 0
            ;;
        test)
            if [ "${2:-}" = -r ] && [[ "${3:-}" == /home/stack/* ]]; then
                [ "$FAKE_STACK" = readable ]
                return
            fi
            ;;
        tar)
            if [ "$FAKE_TAR" = fail ]; then
                /usr/bin/cat >/dev/null
                return 2
            fi
            ;;
        mv)
            if [ "$FAKE_MV" = fail-new ] && [[ "$4" == */.ostack-agent.new.* ]]; then
                return 1
            fi
            ;;
    esac
    "${a[@]:3}"
}
"""

# Files the upgrade must never touch (relative to the agent home).
PROTECTED = {
    ".config/ostack-agent/config.yaml": ("platform: rhosp\n", 0o600),
    ".config/ostack-agent/provider-token": ("fake-token-value\n", 0o600),
    ".config/openstack/clouds.yaml": ("clouds: {}\n", 0o644),
    ".ssh/id_ed25519_ostack_ro": ("fake private key\n", 0o600),
    ".ssh/id_ed25519_ostack_ro.pub": ("ssh-ed25519 AAAA fake\n", 0o644),
    ".ssh/known_hosts": ("node-0 ssh-ed25519 AAAA\n", 0o600),
    ".ssh/config": ("Host node-0\n", 0o600),
    ".local/bin/claude": ("#!/bin/sh\nexit 0\n", 0o755),
    ".local/state/ostack-agent/audit.jsonl": ('{"event": "question"}\n', 0o600),
}
# Never named by any command of the upgrade ({home} = the agent home).
FORBIDDEN_IN_CALLS = (
    "{home}/.ssh",
    "{home}/.config",
    "{home}/.local",
    "/var/lib/ostack-agent",
    "clouds.yaml",
)


PARSE_LINE = 'parse_args "$@"\n'


def _repo(tmp_path, prepare=None, overrides=""):
    """Fake checkout with the probe script; ``prepare(repo)`` may add files
    (e.g. ``.git``) and ``overrides`` (bash) is inserted before the main
    program, after every function of the script."""
    repo = tmp_path / "repo"
    files = {
        "src/ostack_agent/__init__.py": "VERSION = 'new'\n",
        "src/ostack_agent/__pycache__/x.cpython-39.pyc": "bytecode\n",
        ".claude/skills/openstack-info/SKILL.md": "new skill\n",
        ".claude/settings.json": "dev only\n",
        "tests/test_x.py": "dev only\n",
        "pyproject.toml": "[project]\nname = 'ostack-agent'\n",
        "README.md": "readme\n",
        "config.example.yaml": "platform: rhosp\n",
        "access-rules.example.yaml": "rules: []\n",
    }
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count(HOME_LINE) == 1 and text.count(UMASK_LINE) == 1
    home = tmp_path / "home"
    text = text.replace(HOME_LINE, f"readonly AGENT_HOME={home}\n")
    text = text.replace(UMASK_LINE, UMASK_LINE + FAKES)
    assert text.count(PARSE_LINE) == 1
    text = text.replace(PARSE_LINE, overrides + PARSE_LINE)
    if prepare is not None:
        prepare(repo)
    probe = repo / "runtime" / "setup-runtime-user.sh"
    probe.parent.mkdir(parents=True)
    probe.write_text(text, encoding="utf-8")
    return probe


def _home(tmp_path, deploy=True, venv=True):
    home = tmp_path / "home"
    home.mkdir()
    for rel, (content, mode) in PROTECTED.items():
        path = home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)
    if deploy:
        old = home / "ostack-agent"
        (old / "src" / "ostack_agent").mkdir(parents=True)
        (old / "src" / "ostack_agent" / "__init__.py").write_text("VERSION = 'old'\n")
        (old / "OLD_ONLY").write_text("old\n")
    if venv:
        (home / "venv" / "bin").mkdir(parents=True)
    return home


def _snapshot(home, cli=True):
    """Protected files and dirs; without the Claude CLI when ``cli`` is false."""
    snap = {}
    skip = () if cli else (".local/bin/claude", ".local/bin")
    for rel in PROTECTED:
        if rel in skip:
            continue
        st = (home / rel).stat()
        snap[rel] = ((home / rel).read_bytes(), st.st_mode, st.st_mtime_ns)
    for rel in (".ssh", ".config/openstack", ".config/ostack-agent", ".local/bin"):
        if rel in skip:
            continue
        st = (home / rel).stat()
        snap[rel] = (sorted(p.name for p in (home / rel).iterdir()), st.st_mode, st.st_mtime_ns)
    return snap


def _run(tmp_path, args=("--upgrade",), **fake):
    probe = _repo(tmp_path, fake.get("prepare"), fake.get("overrides", ""))
    home = tmp_path / "home"
    log = tmp_path / "calls.log"
    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "FAKE_HOME": str(home),
        "FAKE_USER": fake.get("user", "present"),
        "FAKE_UID": fake.get("uid", "1501"),
        "FAKE_GROUPS": fake.get("groups", "ostack-agent"),
        "FAKE_PIP_RC": str(fake.get("pip_rc", 0)),
        "FAKE_STACK": fake.get("stack", "unreadable"),
        "FAKE_TAR": fake.get("tar", "ok"),
        "FAKE_MV": fake.get("mv", "ok"),
        "FAKE_MKTEMP": fake.get("mktemp", ""),
        "FAKE_CLI_FAIL": fake.get("cli_fail", ""),
        "FAKE_CLI_MKTEMP": fake.get("cli_mktemp", ""),
        "SUDO_UID": str(os.getuid()),
        "FAKE_CURL": fake.get("curl", "ok"),
        "FAKE_CURL_LOG": str(tmp_path / "curl.log"),
        "FAKE_BODY": _installer(tmp_path, fake.get("installer", "ok")),
        "FAKE_DOCTOR": _doctor(tmp_path, fake.get("doctor", 0)),
        # Never passed on to the doctor (clean environment of as_agent).
        "OS_CLOUD": "fake-cloud",
        "OS_PASSWORD": "fake-password",
        "OSTACK_AGENT_SESSION": "1",
        "CLAUDECODE": "1",
        "SUDO_USER": "fake-admin",
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(probe), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
        cwd=str(tmp_path),
    )
    calls = []
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            calls.append(line.split("\x1f")[:-1])
    return result, calls, home


def _agent_prefix(home):
    """The fixed runuser arguments of as_agent (clean environment)."""
    return [
        "-u",
        "ostack-agent",
        "--",
        "/usr/bin/env",
        "-i",
        f"HOME={home}",
        "PATH=/usr/bin",
        "LC_ALL=C",
    ]


def _agent(calls, home):
    """argv of every runuser call (after the fixed clean-env prefix)."""
    prefix = _agent_prefix(home)
    out = []
    for call in calls:
        if call[0] == "runuser":
            assert call[1:9] == prefix, call
            out.append(call[9:])
    return out


def _root(calls):
    return [c for c in calls if c[0] not in ("runuser", "id", "getent", "grep")]


def _pip(agent, home):
    pip = f"{home}/venv/bin/pip"
    return [c for c in agent if c[0] == pip]


def _assert_protected_untouched(calls, before, home):
    assert _snapshot(home) == before
    for call in calls:
        joined = " ".join(call)
        for bad in FORBIDDEN_IN_CALLS:
            assert bad.format(home=home) not in joined, call
        assert "ssh-keygen" not in joined, call
        assert "curl" not in joined, call
    # Root writes: only the ownership and mode of the home itself.
    assert _root(calls) == [["chown", "ostack-agent:", str(home)], ["chmod", "0700", str(home)]]


def _leftovers(home):
    return sorted(p.name for p in home.iterdir() if p.name.startswith(".ostack-agent.new."))


def test_upgrade_swaps_deploy_copy_and_reinstalls_package(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    deploy = home / "ostack-agent"
    assert (deploy / "src" / "ostack_agent" / "__init__.py").read_text() == "VERSION = 'new'\n"
    assert not (deploy / "OLD_ONLY").exists()
    assert not (deploy / "src" / "ostack_agent" / "__pycache__").exists()
    assert (deploy / ".claude" / "skills" / "openstack-info" / "SKILL.md").exists()
    assert not (deploy / ".claude" / "settings.json").exists()
    assert not (deploy / "tests").exists()
    assert not (home / "ostack-agent.previous").exists()
    assert _leftovers(home) == []
    agent = _agent(calls, home)
    assert _pip(agent, home) == [
        [
            f"{home}/venv/bin/pip",
            "install",
            "--quiet",
            "--no-input",
            "--upgrade",
            f"{deploy}[osc,tui]",
        ],
        [
            f"{home}/venv/bin/pip",
            "install",
            "--quiet",
            "--no-input",
            "--force-reinstall",
            "--no-deps",
            str(deploy),
        ],
    ]
    # Rename order: old copy aside, new copy in, old copy removed after pip.
    mvs = [c for c in agent if c[0] in ("mv", "rm")]
    assert mvs[0] == ["mv", "-T", "--", str(deploy), f"{home}/ostack-agent.previous"]
    assert mvs[1][:3] == ["mv", "-T", "--"] and mvs[1][4] == str(deploy)
    assert mvs[1][3].startswith(f"{home}/.ostack-agent.new.")
    assert mvs[2] == ["rm", "-rf", "--", f"{home}/ostack-agent.previous"]
    assert agent.index(mvs[2]) > agent.index(_pip(agent, home)[-1])
    # No venv creation for an existing venv, no ssh-keygen, no CLI.
    assert not any(c[0] == "/usr/bin/python3" for c in agent)
    _assert_protected_untouched(calls, before, home)
    assert "OK: ostack-agent cannot read the checked /home/stack secrets" in result.stdout
    assert "the audit log were not touched" in result.stdout


def test_upgrade_no_extras_reinstalls_without_extras(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, ("--no-extras", "--upgrade"))
    assert result.returncode == 0, result.stderr
    deploy = f"{home}/ostack-agent"
    pip = _pip(_agent(calls, home), home)
    assert pip[0][-2:] == ["--upgrade", deploy]
    assert pip[1][-3:] == ["--force-reinstall", "--no-deps", deploy]
    assert "extras skipped (--no-extras)" in result.stdout
    _assert_protected_untouched(calls, before, home)


def test_upgrade_pip_failure_keeps_previous_copy(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, pip_rc=1)
    assert result.returncode == 1
    prev = home / "ostack-agent.previous"
    assert (prev / "OLD_ONLY").exists()
    assert (home / "ostack-agent" / "src" / "ostack_agent" / "__init__.py").read_text() == (
        "VERSION = 'new'\n"
    )
    assert f"previous deploy copy kept in {prev}" in result.stderr
    assert PREVIOUS_ADVICE in _flat(result.stderr)
    agent = _agent(calls, home)
    assert not any(c[0] == "rm" and str(prev) in c for c in agent)
    assert len(_pip(agent, home)) == 1
    assert "OK:" not in result.stdout
    _assert_protected_untouched(calls, before, home)


PREVIOUS_ADVICE = "(check it, remove it as ostack-agent, then rerun --upgrade)"


def test_upgrade_failed_force_reinstall_keeps_previous_copy(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, pip_rc="force")
    assert result.returncode == 1
    prev = home / "ostack-agent.previous"
    assert (prev / "OLD_ONLY").exists()
    pip = _pip(_agent(calls, home), home)
    assert len(pip) == 2 and "--force-reinstall" in pip[1]
    assert f"previous deploy copy kept in {prev}" in result.stderr
    assert PREVIOUS_ADVICE in _flat(result.stderr)
    _assert_protected_untouched(calls, before, home)


def test_upgrade_missing_venv_pip_failure_keeps_and_names_previous_copy(tmp_path):
    home = _home(tmp_path, venv=False)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, pip_rc=1)
    assert result.returncode == 1
    prev = home / "ostack-agent.previous"
    assert (prev / "OLD_ONLY").exists()
    assert not (home / "venv").exists()
    assert f"previous deploy copy kept in {prev}" in result.stderr
    assert "partial venv removed" in result.stderr
    assert PREVIOUS_ADVICE in _flat(result.stderr)
    assert "rerun to retry" not in result.stderr
    agent = _agent(calls, home)
    assert not any(c[0] == "rm" and str(prev) in c for c in agent)
    _assert_protected_untouched(calls, before, home)


def _flat(text):
    return " ".join(text.split())


def test_upgrade_rerun_with_previous_copy_left_stops_without_change(tmp_path):
    home = _home(tmp_path)
    (home / "ostack-agent.previous").mkdir()
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path)
    assert result.returncode == 1
    assert "ostack-agent.previous exists" in result.stderr
    assert "nothing was changed" in result.stderr
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    agent = _agent(calls, home)
    assert not any(c[0] in ("mktemp", "tar", "mv", "rm") for c in agent)
    assert _pip(agent, home) == []
    assert _leftovers(home) == []
    _assert_protected_untouched(calls, before, home)


def test_upgrade_failed_extraction_keeps_old_copy_and_removes_temp(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, tar="fail")
    assert result.returncode == 1
    assert "extracting the new deploy copy failed; temporary directory removed" in result.stderr
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert not (home / "ostack-agent.previous").exists()
    assert _leftovers(home) == []
    agent = _agent(calls, home)
    assert not any(c[0] == "mv" for c in agent)
    assert _pip(agent, home) == []
    _assert_protected_untouched(calls, before, home)


def test_upgrade_failed_rename_restores_old_copy(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, mv="fail-new")
    assert result.returncode == 1
    assert "cannot put the new deploy copy in place" in result.stderr
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert not (home / "ostack-agent.previous").exists()
    assert _leftovers(home) == []
    assert _pip(_agent(calls, home), home) == []
    _assert_protected_untouched(calls, before, home)


@pytest.mark.parametrize("kind", ["symlink", "dangling", "file"])
def test_upgrade_refuses_deploy_symlink_or_file_without_change(tmp_path, kind):
    home = _home(tmp_path, deploy=False)
    target = tmp_path / "elsewhere"
    target.mkdir()
    deploy = home / "ostack-agent"
    if kind == "symlink":
        deploy.symlink_to(target)
    elif kind == "dangling":
        deploy.symlink_to(tmp_path / "missing")
    else:
        deploy.write_text("x\n")
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path)
    assert result.returncode == 1
    expected = "is a symlink" if kind != "file" else "is not a directory"
    assert expected in result.stderr
    assert "nothing was changed" in result.stderr
    assert deploy.is_symlink() == (kind != "file")
    assert list(target.iterdir()) == []
    agent = _agent(calls, home)
    assert not any(c[0] in ("mktemp", "tar", "mv", "rm") for c in agent)
    assert _leftovers(home) == []
    _assert_protected_untouched(calls, before, home)


def test_upgrade_missing_deploy_copy_and_venv_are_created(tmp_path):
    home = _home(tmp_path, deploy=False, venv=False)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    deploy = home / "ostack-agent"
    assert (deploy / "src" / "ostack_agent" / "__init__.py").read_text() == "VERSION = 'new'\n"
    assert not (home / "ostack-agent.previous").exists()
    agent = _agent(calls, home)
    assert ["/usr/bin/python3", "-m", "venv", f"{home}/venv"] in agent
    assert _pip(agent, home) == [
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", f"{deploy}[osc,tui]"]
    ]
    assert "venv created in" in result.stdout
    _assert_protected_untouched(calls, before, home)


def test_upgrade_without_user_stops_without_any_change(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, user="missing")
    assert result.returncode == 1
    assert result.stderr == (
        "setup-runtime-user: user ostack-agent does not exist; run without --upgrade first;"
        " nothing was changed\n"
    )
    assert [c for c in calls if c[0] not in ("id", "grep")] == []
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert _snapshot(home) == before


@pytest.mark.parametrize(
    ("fake", "message"),
    [
        ({"uid": "0"}, "ostack-agent has uid 0"),
        ({"groups": "ostack-agent wheel"}, "ostack-agent is in group wheel"),
        ({"groups": "ostack-agent stack"}, "ostack-agent has supplementary group stack"),
    ],
)
def test_upgrade_still_checks_existing_user(tmp_path, fake, message):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, **fake)
    assert result.returncode == 1
    assert message in result.stderr
    assert [c for c in calls if c[0] not in ("id", "grep", "getent")] == []
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert _snapshot(home) == before


def test_upgrade_final_stack_check_still_fails(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, stack="readable")
    assert result.returncode == 1
    assert "FAIL: ostack-agent can read /home/stack/overcloudrc" in result.stdout
    assert "fix the permissions under /home/stack" in result.stderr
    agent = _agent(calls, home)
    assert ["test", "-r", "/home/stack/overcloudrc"] in agent
    _assert_protected_untouched(calls, before, home)


# Usage errors: the real script, before the root check and any change; no
# value is echoed.

MARK = "MARKER-5d2c81"


def _run_real(args, tmp_path):
    env = {"HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PATH": "/usr/sbin:/usr/bin:/bin"}
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
        cwd=str(tmp_path),
    )


CONFLICT = "setup-runtime-user: --claude-version cannot be used with --claude-binary (see --help)\n"
PIN_ONLY = "setup-runtime-user: --upgrade --claude-version must be X.Y.Z (see --help)\n"


@pytest.mark.parametrize(
    ("args", "stderr"),
    [
        (["--upgrade", "--upgrade"], "setup-runtime-user: --upgrade given more than once\n"),
        (["--upgrade", "--claude-binary", f"/{MARK}", "--claude-version", "2.1.5"], CONFLICT),
        (["--claude-version", "2.1.5", "--claude-binary", f"/{MARK}", "--upgrade"], CONFLICT),
        (["--claude-binary", f"/{MARK}", "--upgrade", "--claude-version", "2.1.5"], CONFLICT),
        (
            ["--upgrade", "--claude-binary", f"/{MARK}", "--claude-binary", f"/{MARK}"],
            "setup-runtime-user: --claude-binary given more than once\n",
        ),
        (["--upgrade", "--claude-version", "latest"], PIN_ONLY),
        (["--claude-version", "stable", "--upgrade"], PIN_ONLY),
        (["--upgrade", "--claude-version", MARK], PIN_ONLY),
        (["--upgrade", "--claude-version", "2.1"], PIN_ONLY),
        (["--upgrade", "--claude-version", "2.1.5 "], PIN_ONLY),
        (["--upgrade", "--claude-version", "2.1.5\n"], PIN_ONLY),
        (["--upgrade", "--claude-version", "v2.1.5"], PIN_ONLY),
        (["--upgrade", "--no-extras", "--claude-version", "stable"], PIN_ONLY),
        (
            ["--upgrade", "--claude-version", "2.1.5", "--claude-version", "2.1.5"],
            "setup-runtime-user: --claude-version given more than once\n",
        ),
        (
            ["--upgrade", "--claude-version"],
            "setup-runtime-user: --claude-version needs a value (see --help)\n",
        ),
    ],
)
def test_upgrade_usage_errors_exit_2_not_echoed(tmp_path, args, stderr):
    result = _run_real(args, tmp_path)
    assert result.returncode == 2
    assert result.stderr == stderr
    assert result.stdout == ""
    assert MARK not in result.stderr
    assert list(tmp_path.iterdir()) == []


@NOT_ROOT
@pytest.mark.parametrize(
    "args",
    [
        ["--upgrade"],
        ["--upgrade", "--no-extras"],
        ["--upgrade", "--claude-version", "2.1.5"],
    ],
)
def test_upgrade_non_root_exits_2_without_changes(tmp_path, args):
    result = _run_real(args, tmp_path)
    assert result.returncode == 2
    assert result.stderr == "setup-runtime-user: must be run as root; nothing was changed\n"
    assert list(tmp_path.iterdir()) == []


def test_help_and_header_document_upgrade(tmp_path):
    result = _run_real(["--upgrade", "--help"], tmp_path)
    assert result.returncode == 0
    assert (
        "       setup-runtime-user.sh --upgrade [--no-extras] [--claude-version X.Y.Z |\n"
        "                             --claude-binary PATH]\n"
    ) in result.stdout
    assert "  --upgrade    update the deploy copy and the venv of an existing" in result.stdout
    help_text = " ".join(result.stdout.split())
    assert "the Claude CLI only with --claude-version X.Y.Z (official installer" in help_text
    assert "with --upgrade only X.Y.Z, the version the Claude CLI is upgraded to" in help_text
    assert (
        "or --claude-binary PATH (offline; the file must report an X.Y.Z version before it"
        " atomically replaces the CLI)"
    ) in help_text
    assert "(with --upgrade: replaced after the file reports a version)" in help_text
    header = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)
    text = " ".join(" ".join(header).replace("#", " ").split())
    for phrase in (
        "--upgrade updates an existing installation",
        'run without --upgrade first"',
        "~/ostack-agent.previous",
        "mv -T",
        "--force-reinstall --no-deps",
        "The previous copy is removed only after pip succeeds",
        "never touches ~/.config/ostack-agent",
        "The final /home/stack check still runs.",
        "~/.local/bin/claude (unless --claude-version or --claude-binary is given)",
        "--upgrade --claude-version X.Y.Z also moves the Claude CLI to that pinned version",
        "(only a strict X.Y.Z, no stable/latest; exit 2 before any change)",
        "its version must be exactly the pin",
        "the upgraded deploy copy and venv are kept",
        "--upgrade --claude-binary PATH upgrades the Claude CLI offline from that file",
        "(not with --claude-version, exit 2)",
        'the same checks as a first run before any host change (else exit 1 "nothing was',
        "must report a strict X.Y.Z version; only then it is renamed over ~/.local/bin/claude",
        "(mv -T, atomic; a symlink left by the official installer is replaced as a link,",
        "keeps the old CLI unchanged (exit 1, fixed message)",
        "The old CLI is never run, no network access is made and no claude.previous copy",
        "with --upgrade only X.Y.Z",
    ):
        assert phrase in text, phrase


def test_upgrade_paths_are_fixed_constants():
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'readonly PREV_DEPLOY_DIR="$AGENT_HOME/ostack-agent.previous"\n' in text
    assert 'readonly NEW_DEPLOY_TEMPLATE="$AGENT_HOME/.ostack-agent.new.XXXXXX"\n' in text
    for name in ("PREV_DEPLOY_DIR", "NEW_DEPLOY_TEMPLATE"):
        assert text.count(f"{name}=") == 1, name
        assert f"${{{name}:" not in text
        assert f"export {name}" not in text


# --upgrade --claude-version X.Y.Z: the Claude CLI moved to a pinned version
# with the official installer (fake curl and fake installer, no network).

INSTALLER_URL = "https://claude.ai/install.sh"
PIN = "2.1.7"
NOISE = "installer-noise SECRET-TOKEN"

# Fake official installer (written by fake_curl, run by the script as the
# agent under env -i, so HOME is the test home): logs how it was run, then
# lays out the CLI like the real one (a symlink in ~/.local/bin to a version
# file) for the requested version, or misbehaves as MODE says.
FAKE_INSTALLER = r"""#!/bin/bash
printf 'args=%s|stdin=%s\n' "$*" "$(readlink /proc/self/fd/0)" >>'{log}'
echo "{noise}"
echo "{noise}" >&2
version=$1
case '{mode}' in
    fail) exit 3 ;;
    noop) exit 0 ;;
    remove) rm -f -- "$HOME/.local/bin/claude"; exit 0 ;;
    other) version=9.9.9 ;;
esac
d="$HOME/.local/share/claude/versions"
mkdir -p -- "$d"
if [ '{mode}' = garbage ]; then
    printf '#!/bin/sh\necho "{noise}"\n' >"$d/$version"
else
    printf '#!/bin/sh\nprintf "%s (Claude Code)\\n"\n' "$version" >"$d/$version"
fi
chmod 0755 "$d/$version"
ln -sfn -- "$d/$version" "$HOME/.local/bin/claude"
"""


# Fake "ostack-agent doctor" (FAKE_DOCTOR, outside the home): logs its argv,
# initial environment and stdio, prints a doctor table with terminal control
# bytes and a stderr line, then exits with the code given to _run(doctor=).
FAKE_DOCTOR = r"""#!/bin/bash
fd0=$(readlink /proc/$$/fd/0)
fd1=$(readlink /proc/$$/fd/1)
fd2=$(readlink /proc/$$/fd/2)
{{
    printf 'args=%s\n' "$*"
    printf 'stdin=%s\nstdout=%s\nstderr=%s\n' "$fd0" "$fd1" "$fd2"
    printf 'env=%s\n' "$(tr '\0' ' ' </proc/$$/environ)"
    printf 'cwd=%s\n' "$PWD"
}} >>'{log}'
printf 'PASS  config    config.yaml valid\n'
printf 'FAIL  clouds    \033]0;title\007\033[31mred\033[0m\r\n'
printf 'doctor-stderr-line\n' >&2
exit {rc}
"""
DOCTOR_TABLE = "PASS  config    config.yaml valid\nFAIL  clouds    ]0;title[31mred[0m\n"
DOCTOR_PASSED = "upgrade: ostack-agent doctor passed\n"
DOCTOR_FAIL = (
    "setup-runtime-user: upgrade done, but ostack-agent doctor reported FAIL (see above); fix"
    " it, then run 'ostack-agent doctor' as ostack-agent (the upgrade is not rolled back)\n"
)
DOCTOR_INCOMPLETE = (
    "setup-runtime-user: upgrade done, but ostack-agent doctor did not complete (time limit"
    " or missing command); run 'ostack-agent doctor' as ostack-agent (the upgrade is not"
    " rolled back)\n"
)


def _doctor(tmp_path, rc):
    """Path of the fake doctor exiting with ``rc``; "missing" = no such file."""
    if rc == "missing":
        return str(tmp_path / "no-such-doctor")
    path = tmp_path / "fake-doctor"
    path.write_text(FAKE_DOCTOR.format(log=tmp_path / "doctor.log", rc=int(rc)), encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _doctor_log(tmp_path):
    log = tmp_path / "doctor.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _doctor_calls(calls):
    return [c for c in calls if any(x.endswith("/bin/ostack-agent") for x in c)]


def _installer(tmp_path, mode):
    log = tmp_path / "installer.log"
    return FAKE_INSTALLER.format(log=log, mode=mode, noise=NOISE)


def _curl_log(tmp_path):
    log = tmp_path / "curl.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _installer_log(tmp_path):
    log = tmp_path / "installer.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _install_leftovers(home):
    local = home / ".local"
    return sorted(p.name for p in local.iterdir() if p.name.startswith(".claude-install."))


def _assert_cli_path_rest_untouched(calls, before, home, tmp_path):
    """Everything but the Claude CLI is untouched; curl only to the fixed URL."""
    assert _snapshot(home, cli=False) == before
    for call in calls:
        joined = " ".join(call)
        for bad in ("{home}/.ssh", "{home}/.config", "/var/lib/ostack-agent", "clouds.yaml"):
            assert bad.format(home=home) not in joined, call
        assert f"{home}/.local/state" not in joined, call
        assert "ssh-keygen" not in joined, call
        if "/usr/bin/curl" in call:
            assert call[0] == "runuser", call
            assert call[call.index("--url") + 1] == INSTALLER_URL, call
    for line in _curl_log(tmp_path):
        assert line.split(" ")[0] == INSTALLER_URL
    assert _root(calls) == [["chown", "ostack-agent:", str(home)], ["chmod", "0700", str(home)]]


UPGRADE_CLI_TAIL = (
    "; provider CLI not upgraded (the upgraded deploy copy and venv are kept; rerun --upgrade"
    " --claude-version X.Y.Z to retry)\n"
)


def _assert_deploy_and_venv_upgraded(calls, home):
    deploy = home / "ostack-agent"
    assert (deploy / "src" / "ostack_agent" / "__init__.py").read_text() == "VERSION = 'new'\n"
    assert not (home / "ostack-agent.previous").exists()
    assert len(_pip(_agent(calls, home), home)) == 2


def test_upgrade_claude_version_runs_official_installer_and_checks_pin(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home, cli=False)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-version", PIN))
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    _assert_deploy_and_venv_upgraded(calls, home)
    claude = home / ".local" / "bin" / "claude"
    assert claude.is_symlink()
    assert os.readlink(claude) == f"{home}/.local/share/claude/versions/{PIN}"
    assert f"provider CLI: upgraded (version {PIN})" in result.stdout
    assert "OK: ostack-agent cannot read the checked /home/stack secrets" in result.stdout
    assert "the audit log were not touched" in result.stdout
    assert "the Claude CLI\n" not in result.stdout
    assert NOISE not in result.stdout + result.stderr
    agent = _agent(calls, home)
    # Download: connectivity check, then a new file of the agent in ~/.local.
    curl_log = _curl_log(tmp_path)
    assert curl_log[0] == f"{INSTALLER_URL} /dev/null"
    assert len(curl_log) == 2
    tmp = curl_log[1].split(" ")[1]
    assert tmp.startswith(f"{home}/.local/.claude-install.")
    assert ["mktemp", "--", f"{home}/.local/.claude-install.XXXXXX"] in agent
    # The installer file runs with bash as an argument, the pin, stdin /dev/null.
    run = [
        "/usr/bin/setsid",
        "-w",
        "/usr/bin/timeout",
        "-k",
        "10",
        "900",
        "/usr/bin/bash",
        "--",
        tmp,
        PIN,
    ]
    assert run in agent
    assert _installer_log(tmp_path) == [f"args={PIN}|stdin=/dev/null"]
    version = ["/usr/bin/setsid", "-w", "/usr/bin/timeout", "-k", "5", "30", str(claude)]
    assert [c for c in agent if c[:7] == version] == [version + ["--version"]]
    assert ["rm", "-f", "--", tmp] in agent
    assert _install_leftovers(home) == []
    # The CLI step comes after the deploy copy and the venv were upgraded.
    first_cli = next(i for i, c in enumerate(agent) if f"{home}/.local" in " ".join(c))
    prev_rm = agent.index(["rm", "-rf", "--", f"{home}/ostack-agent.previous"])
    assert prev_rm < first_cli
    assert agent.index(_pip(agent, home)[-1]) < first_cli
    _assert_cli_path_rest_untouched(calls, before, home, tmp_path)


def test_upgrade_claude_version_with_no_extras(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home, cli=False)
    result, calls, _ = _run(tmp_path, ("--no-extras", "--claude-version", PIN, "--upgrade"))
    assert result.returncode == 0, result.stderr
    assert f"provider CLI: upgraded (version {PIN})" in result.stdout
    assert _pip(_agent(calls, home), home)[0][-1] == f"{home}/ostack-agent"
    _assert_cli_path_rest_untouched(calls, before, home, tmp_path)


@pytest.mark.parametrize(
    ("fake", "reason", "installer_ran"),
    [
        (
            {"curl": "offline"},
            "cannot reach the official Claude CLI installer over HTTPS as ostack-agent",
            False,
        ),
        (
            {"curl": "fetch-fail"},
            "downloading the official Claude CLI installer failed (or it is empty, too large"
            " or not a script); temporary file removed",
            False,
        ),
        (
            {"installer": "fail"},
            "the official Claude CLI installer failed or timed out; temporary file removed",
            True,
        ),
        (
            {"installer": "remove"},
            "the official Claude CLI installer finished but {home}/.local/bin/claude is"
            " missing; temporary file removed",
            True,
        ),
        (
            {"installer": "other"},
            "{home}/.local/bin/claude does not report the requested version after the installer",
            True,
        ),
        (
            {"installer": "noop"},
            "{home}/.local/bin/claude does not report the requested version after the installer",
            True,
        ),
        (
            {"installer": "garbage"},
            "{home}/.local/bin/claude does not report the requested version after the installer",
            True,
        ),
    ],
)
def test_upgrade_claude_version_failures_exit_1_keep_upgrade(tmp_path, fake, reason, installer_ran):
    home = _home(tmp_path)
    before = _snapshot(home, cli=False)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-version", PIN), **fake)
    assert result.returncode == 1
    assert result.stderr == "setup-runtime-user: " + reason.format(home=home) + UPGRADE_CLI_TAIL
    assert NOISE not in result.stdout + result.stderr
    assert "9.9.9" not in result.stdout + result.stderr
    assert "provider CLI: upgraded" not in result.stdout
    assert "OK:" not in result.stdout
    _assert_deploy_and_venv_upgraded(calls, home)
    assert bool(_installer_log(tmp_path)) == installer_ran
    assert _install_leftovers(home) == []
    _assert_cli_path_rest_untouched(calls, before, home, tmp_path)


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_upgrade_claude_version_refuses_local_bin_symlink_or_file(tmp_path, kind):
    home = _home(tmp_path)
    bin_dir = home / ".local" / "bin"
    shutil.rmtree(bin_dir)
    target = tmp_path / "elsewhere"
    target.mkdir()
    if kind == "symlink":
        bin_dir.symlink_to(target)
    else:
        bin_dir.write_text("x\n")
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-version", PIN))
    assert result.returncode == 1
    what = "is a symlink" if kind == "symlink" else "is not a directory"
    assert result.stderr == (
        f"setup-runtime-user: {bin_dir} {what}; remove it first" + UPGRADE_CLI_TAIL
    )
    assert _curl_log(tmp_path) == []
    assert not any("/usr/bin/curl" in c or ".claude-install." in " ".join(c) for c in calls)
    assert list(target.iterdir()) == []
    assert bin_dir.is_symlink() == (kind == "symlink")
    _assert_deploy_and_venv_upgraded(calls, home)


def test_upgrade_claude_version_creates_missing_local_bin(tmp_path):
    home = _home(tmp_path)
    shutil.rmtree(home / ".local" / "bin")
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-version", PIN))
    assert result.returncode == 0, result.stderr
    agent = _agent(calls, home)
    assert ["mkdir", "-m", "0700", "--", f"{home}/.local/bin"] in agent
    assert (home / ".local" / "bin" / "claude").is_symlink()
    assert f"provider CLI: upgraded (version {PIN})" in result.stdout


def test_upgrade_without_claude_version_never_runs_installer(tmp_path):
    _home(tmp_path)
    result, calls, _ = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert _curl_log(tmp_path) == []
    assert _installer_log(tmp_path) == []
    assert "provider CLI" not in result.stdout
    assert "the Claude CLI\n  and the audit log were not touched" in result.stdout


# Follow-up 2a: the name of the temporary deploy directory is checked on the
# name alone (no "/") and on its parent directory.


@pytest.mark.parametrize(
    "name",
    [
        "{home}/.ostack-agent.new.ab/cde",
        "{home}/.ostack-agent.new.abc",
        "{home}/.ostack-agent.new.abcdefg",
        "{home}/.ostack-agent.new.abc-de",
        "{home}/sub/.ostack-agent.new.abcdef",
        "/elsewhere/.ostack-agent.new.abcdef",
        "{home}/.ostack-agent.old.abcdef",
        "abcdef",
    ],
)
def test_upgrade_unexpected_temp_dir_name_stops_without_change(tmp_path, name):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, mktemp=name.format(home=tmp_path / "home"))
    assert result.returncode == 1
    assert result.stderr == (
        "setup-runtime-user: unexpected temporary directory name; deploy copy not changed\n"
    )
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert not (home / "ostack-agent.previous").exists()
    agent = _agent(calls, home)
    assert not any(c[0] in ("tar", "mv", "rm") for c in agent)
    assert _pip(agent, home) == []
    _assert_protected_untouched(calls, before, home)


# --upgrade --claude-binary PATH: the Claude CLI replaced offline from a file
# (no curl, no installer, the old CLI never run).

NEW_VERSION = "2.1.9"
# Fake CLI file brought by the operator: prints its version (or garbage) and
# noise on stderr that must never be shown.
NEW_CLI = "#!/bin/sh\necho '{noise}' >&2\nprintf '%s\\n' '{out}'\nexit {rc}\n"
OFFLINE_TAIL = (
    "; provider CLI not upgraded (the upgraded deploy copy and venv are kept; rerun --upgrade"
    " --claude-binary PATH to retry)\n"
)


def _new_cli(tmp_path, out=f"{NEW_VERSION} (Claude Code)", rc=0, mode=0o755):
    path = tmp_path / "media" / "claude"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(NEW_CLI.format(noise=NOISE, out=out, rc=rc), encoding="utf-8")
    path.chmod(mode)
    return path


def _old_cli_runs_marker(home, tmp_path):
    """Replace the old CLI with one that leaves a marker when it is run."""
    marker = tmp_path / "old-cli-ran"
    claude = home / ".local" / "bin" / "claude"
    claude.write_text(f"#!/bin/sh\ntouch '{marker}'\necho 1.0.0\n", encoding="utf-8")
    claude.chmod(0o755)
    return marker


def _cli_state(home):
    claude = home / ".local" / "bin" / "claude"
    st = os.lstat(claude)
    body = os.readlink(claude) if claude.is_symlink() else claude.read_bytes()
    return (claude.is_symlink(), body, st.st_mode, st.st_ino)


def _cli_leftovers(home):
    return sorted(
        p.name for p in (home / ".local" / "bin").iterdir() if p.name.startswith(".claude.")
    )


def _assert_offline_rest_untouched(calls, before, home, tmp_path):
    _assert_cli_path_rest_untouched(calls, before, home, tmp_path)
    assert _curl_log(tmp_path) == []
    assert _installer_log(tmp_path) == []
    for call in calls:
        joined = " ".join(call)
        assert "/usr/bin/curl" not in joined, call
        assert ".claude-install." not in joined, call


@pytest.mark.parametrize("order", ["upgrade-first", "binary-first"])
def test_upgrade_claude_binary_replaces_cli_after_version_check(tmp_path, order):
    home = _home(tmp_path)
    before = _snapshot(home, cli=False)
    marker = _old_cli_runs_marker(home, tmp_path)
    src = _new_cli(tmp_path)
    src_before = (src.read_bytes(), src.stat().st_mode, src.stat().st_mtime_ns)
    if order == "upgrade-first":
        args = ("--upgrade", "--claude-binary", str(src))
    else:
        args = ("--claude-binary", str(src), "--no-extras", "--upgrade")
    result, calls, _ = _run(tmp_path, args)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    _assert_deploy_and_venv_upgraded(calls, home)
    claude = home / ".local" / "bin" / "claude"
    assert not claude.is_symlink()
    assert claude.read_bytes() == src.read_bytes()
    assert claude.stat().st_mode & 0o7777 == 0o755
    assert (src.read_bytes(), src.stat().st_mode, src.stat().st_mtime_ns) == src_before
    assert not marker.exists()
    assert _cli_leftovers(home) == []
    assert f"provider CLI: upgraded (version {NEW_VERSION}, from --claude-binary)" in result.stdout
    assert "OK: ostack-agent cannot read the checked /home/stack secrets" in result.stdout
    assert "the Claude CLI\n" not in result.stdout
    assert "the audit log were not touched" in result.stdout
    assert NOISE not in result.stdout + result.stderr
    agent = _agent(calls, home)
    bin_dir = f"{home}/.local/bin"
    writes = [c for c in agent if bin_dir in " ".join(c) and c[0] != "test"]
    tmp = writes[1][-1]
    assert tmp.startswith(f"{bin_dir}/.claude.") and len(tmp) == len(f"{bin_dir}/.claude.") + 6
    assert writes == [
        ["mktemp", "--", f"{bin_dir}/.claude.XXXXXX"],
        ["tee", "--", tmp],
        ["stat", "-c", "%s", "--", tmp],
        ["chmod", "0755", "--", tmp],
        ["/usr/bin/setsid", "-w", "/usr/bin/timeout", "-k", "5", "30", tmp, "--version"],
        ["mv", "-f", "-T", "--", tmp, str(claude)],
    ]
    # The old CLI is never run.
    assert not any(str(claude) in c and "--version" in c for c in agent)
    # The CLI step comes after the deploy copy and the venv were upgraded.
    first_cli = next(i for i, c in enumerate(agent) if f"{home}/.local" in " ".join(c))
    assert agent.index(["rm", "-rf", "--", f"{home}/ostack-agent.previous"]) < first_cli
    assert agent.index(_pip(agent, home)[-1]) < first_cli
    _assert_offline_rest_untouched(calls, before, home, tmp_path)


def test_upgrade_claude_binary_replaces_installer_symlink_as_link(tmp_path):
    home = _home(tmp_path)
    claude = home / ".local" / "bin" / "claude"
    claude.unlink()
    versions = home / ".local" / "share" / "claude" / "versions"
    versions.mkdir(parents=True)
    old = versions / "2.1.3"
    old.write_text("#!/bin/sh\necho 2.1.3\n", encoding="utf-8")
    old.chmod(0o755)
    claude.symlink_to(old)
    src = _new_cli(tmp_path)
    result, _, _ = _run(tmp_path, ("--upgrade", "--claude-binary", str(src)))
    assert result.returncode == 0, result.stderr
    assert not claude.is_symlink()
    assert claude.read_bytes() == src.read_bytes()
    assert old.read_text(encoding="utf-8") == "#!/bin/sh\necho 2.1.3\n"
    assert f"provider CLI: upgraded (version {NEW_VERSION}, from --claude-binary)" in result.stdout


def test_upgrade_claude_binary_installs_missing_cli(tmp_path):
    home = _home(tmp_path)
    shutil.rmtree(home / ".local" / "bin")
    before = _snapshot(home, cli=False)
    src = _new_cli(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-binary", str(src)))
    assert result.returncode == 0, result.stderr
    claude = home / ".local" / "bin" / "claude"
    assert claude.read_bytes() == src.read_bytes()
    assert ["mkdir", "-m", "0700", "--", f"{home}/.local/bin"] in _agent(calls, home)
    assert f"provider CLI: upgraded (version {NEW_VERSION}, from --claude-binary)" in result.stdout
    _assert_offline_rest_untouched(calls, before, home, tmp_path)


@pytest.mark.parametrize(
    ("fake", "cli", "reason"),
    [
        (
            {"cli_fail": "mktemp"},
            {},
            "cannot create a temporary file in {home}/.local/bin",
        ),
        (
            {"cli_mktemp": "{home}/.local/bin/sub/.claude.abcdef"},
            {},
            "unexpected temporary file name",
        ),
        (
            {"cli_fail": "tee"},
            {},
            "copying --claude-binary failed (or its size changed); temporary file removed",
        ),
        (
            {"cli_fail": "stat"},
            {},
            "copying --claude-binary failed (or its size changed); temporary file removed",
        ),
        (
            {"cli_fail": "chmod"},
            {},
            "copying --claude-binary failed (or its size changed); temporary file removed",
        ),
        (
            {},
            {"out": NOISE},
            "the --claude-binary file does not report an X.Y.Z version (--version); temporary"
            " file removed",
        ),
        (
            {},
            {"rc": 1},
            "the --claude-binary file does not report an X.Y.Z version (--version); temporary"
            " file removed",
        ),
        (
            {"cli_fail": "mv"},
            {},
            "cannot put the new provider CLI in place as {home}/.local/bin/claude (a directory is"
            " never replaced); temporary file removed",
        ),
    ],
)
def test_upgrade_claude_binary_failures_keep_old_cli(tmp_path, fake, cli, reason):
    home = _home(tmp_path)
    before = _snapshot(home, cli=False)
    marker = _old_cli_runs_marker(home, tmp_path)
    old = _cli_state(home)
    src = _new_cli(tmp_path, **cli)
    fake = {k: v.format(home=home) for k, v in fake.items()}
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-binary", str(src)), **fake)
    assert result.returncode == 1
    assert result.stderr == "setup-runtime-user: " + reason.format(home=home) + OFFLINE_TAIL
    assert _cli_state(home) == old
    assert not marker.exists()
    assert _cli_leftovers(home) == []
    assert NOISE not in result.stdout + result.stderr
    assert "provider CLI: upgraded" not in result.stdout
    assert "OK:" not in result.stdout
    _assert_deploy_and_venv_upgraded(calls, home)
    _assert_offline_rest_untouched(calls, before, home, tmp_path)


def test_upgrade_claude_binary_never_replaces_a_directory(tmp_path):
    home = _home(tmp_path)
    claude = home / ".local" / "bin" / "claude"
    claude.unlink()
    claude.mkdir()
    (claude / "keep").write_text("x\n", encoding="utf-8")
    src = _new_cli(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-binary", str(src)))
    assert result.returncode == 1
    assert result.stderr == (
        f"setup-runtime-user: cannot put the new provider CLI in place as {claude} (a directory"
        " is never replaced); temporary file removed" + OFFLINE_TAIL
    )
    assert claude.is_dir() and [p.name for p in claude.iterdir()] == ["keep"]
    assert _cli_leftovers(home) == []
    _assert_deploy_and_venv_upgraded(calls, home)


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_upgrade_claude_binary_refuses_local_bin_symlink_or_file(tmp_path, kind):
    home = _home(tmp_path)
    bin_dir = home / ".local" / "bin"
    shutil.rmtree(bin_dir)
    target = tmp_path / "elsewhere"
    target.mkdir()
    if kind == "symlink":
        bin_dir.symlink_to(target)
    else:
        bin_dir.write_text("x\n")
    src = _new_cli(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-binary", str(src)))
    assert result.returncode == 1
    what = "is a symlink" if kind == "symlink" else "is not a directory"
    assert result.stderr == f"setup-runtime-user: {bin_dir} {what}; remove it first" + OFFLINE_TAIL
    assert list(target.iterdir()) == []
    assert not any(
        c[0] in ("mktemp", "tee") and ".local" in " ".join(c) for c in _agent(calls, home)
    )
    _assert_deploy_and_venv_upgraded(calls, home)


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("relative", "--claude-binary must be an absolute path; nothing was changed"),
        ("symlink", "--claude-binary is a symlink; give the file itself; nothing was changed"),
        ("missing", "--claude-binary file not found; nothing was changed"),
        ("directory", "--claude-binary is not a regular file; nothing was changed"),
        (
            "not-executable",
            "--claude-binary is not a readable executable file; nothing was changed",
        ),
        ("group-writable", "--claude-binary is writable by group or others; nothing was changed"),
        ("empty", "--claude-binary is empty or larger than 1 GiB; nothing was changed"),
    ],
)
def test_upgrade_claude_binary_invalid_file_changes_nothing(tmp_path, kind, message):
    home = _home(tmp_path)
    before = _snapshot(home)
    src = _new_cli(tmp_path)
    arg = str(src)
    if kind == "relative":
        arg = "media/claude"
    elif kind == "symlink":
        link = tmp_path / "media" / "link"
        link.symlink_to(src)
        arg = str(link)
    elif kind == "missing":
        arg = str(tmp_path / "media" / "absent")
    elif kind == "directory":
        arg = str(tmp_path / "media")
    elif kind == "not-executable":
        src.chmod(0o644)
    elif kind == "group-writable":
        src.chmod(0o775)
    elif kind == "empty":
        src.write_bytes(b"")
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-binary", arg))
    assert result.returncode == 1
    assert result.stderr == f"setup-runtime-user: {message}\n"
    assert result.stdout == ""
    assert calls == []
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert not (home / "ostack-agent.previous").exists()
    assert _snapshot(home) == before


def test_upgrade_claude_binary_other_owner_changes_nothing(tmp_path):
    """Owned by neither root nor SUDO_UID (the test user is given another uid)."""
    home = _home(tmp_path)
    before = _snapshot(home)
    src = _new_cli(tmp_path)
    probe = _repo(tmp_path)
    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(tmp_path / "calls.log"),
        "SUDO_UID": str(os.getuid() + 1),
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(probe), "--upgrade", "--claude-binary", str(src)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
        cwd=str(tmp_path),
    )
    assert result.returncode == 1
    assert result.stderr == (
        "setup-runtime-user: --claude-binary is not owned by root or the invoking user"
        " (SUDO_UID); nothing was changed\n"
    )
    assert not (tmp_path / "calls.log").exists()
    assert _snapshot(home) == before


def test_upgrade_claude_binary_real_script_relative_path_not_echoed(tmp_path):
    result = _run_real(["--upgrade", "--claude-binary", MARK], tmp_path)
    assert result.returncode == 1
    assert result.stderr == (
        "setup-runtime-user: --claude-binary must be an absolute path; nothing was changed\n"
    )
    assert MARK not in result.stdout + result.stderr
    assert list(tmp_path.iterdir()) == []


# --upgrade ends with "ostack-agent doctor" as the agent (item 2d).


def _doctor_argv(home):
    return [
        "/usr/bin/setsid",
        "-w",
        "/usr/bin/timeout",
        "-k",
        "5",
        "300",
        f"{home}/venv/bin/ostack-agent",
        "doctor",
    ]


def test_upgrade_runs_doctor_once_as_agent_after_final_check(tmp_path):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    # Exactly one doctor call, through runuser with the clean env prefix.
    assert _doctor_calls(calls) == [["runuser"] + _agent_prefix(home) + _doctor_argv(home)]
    agent = _agent(calls, home)
    assert agent[-1] == _doctor_argv(home)
    # After the final /home/stack check and after pip.
    last_stack = max(i for i, c in enumerate(agent) if c[:2] == ["test", "-r"])
    assert last_stack < len(agent) - 1
    assert agent.index(_pip(agent, home)[-1]) < len(agent) - 1
    # Fixed argv, stdin /dev/null, output through a pipe (never a terminal),
    # environment exactly HOME/PATH/LC_ALL (no OS_*, session or sudo vars).
    log = _doctor_log(tmp_path)
    assert log[0] == "args=doctor"
    assert log[1] == "stdin=/dev/null"
    assert log[2].startswith("stdout=pipe:")
    assert log[3] == log[2].replace("stdout=", "stderr=")
    assert log[4] == f"env=HOME={home} PATH=/usr/bin LC_ALL=C "
    assert log[5] == "cwd=/"
    assert len(log) == 6
    # Output shown as is (only control bytes dropped), then the fixed line.
    ok = "OK: ostack-agent cannot read the checked /home/stack secrets\n"
    start = "upgrade: running ostack-agent doctor as ostack-agent\n"
    shown = DOCTOR_TABLE + "doctor-stderr-line\n"
    assert result.stdout.endswith(ok + start + shown + DOCTOR_PASSED)
    assert "\x1b" not in result.stdout and "\r" not in result.stdout and "\x07" not in result.stdout
    _assert_protected_untouched(calls, before, home)


@pytest.mark.parametrize(
    ("doctor", "stderr"),
    [
        (1, DOCTOR_FAIL),
        (2, DOCTOR_INCOMPLETE),
        (124, DOCTOR_INCOMPLETE),
        (137, DOCTOR_INCOMPLETE),
        ("missing", DOCTOR_INCOMPLETE),
    ],
)
def test_upgrade_doctor_failure_exits_1_without_rollback(tmp_path, doctor, stderr):
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, doctor=doctor)
    assert result.returncode == 1
    assert result.stderr == stderr
    # The raw exit code is never echoed (the fixed messages have no digit).
    assert not any(ch.isdigit() for ch in result.stderr)
    assert DOCTOR_PASSED not in result.stdout
    assert len(_doctor_calls(calls)) == 1
    # The upgrade is kept: new deploy copy in place, previous copy removed.
    deploy = home / "ostack-agent"
    assert (deploy / "src" / "ostack_agent" / "__init__.py").read_text() == "VERSION = 'new'\n"
    assert not (home / "ostack-agent.previous").exists()
    agent = _agent(calls, home)
    assert agent[-1] == _doctor_argv(home)
    _assert_protected_untouched(calls, before, home)


@pytest.mark.parametrize(
    ("args", "fake"),
    [
        (("--upgrade",), {"stack": "readable"}),
        (("--upgrade",), {"pip_rc": 1}),
        (("--upgrade",), {"pip_rc": "force"}),
        (("--upgrade",), {"tar": "fail"}),
        (("--upgrade",), {"mv": "fail-new"}),
        (("--upgrade", "--claude-version", PIN), {"installer": "fail"}),
        (("--upgrade", "--claude-version", PIN), {"curl": "offline"}),
        (("--upgrade", "--claude-version", PIN), {"stack": "readable"}),
    ],
)
def test_upgrade_doctor_not_run_after_failed_step(tmp_path, args, fake):
    _home(tmp_path)
    result, calls, _ = _run(tmp_path, args, **fake)
    assert result.returncode == 1
    assert _doctor_calls(calls) == []
    assert _doctor_log(tmp_path) == []
    assert "ostack-agent doctor" not in result.stdout + result.stderr


def test_upgrade_claude_version_runs_doctor_after_cli_step(tmp_path):
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--claude-version", PIN))
    assert result.returncode == 0, result.stderr
    agent = _agent(calls, home)
    assert agent[-1] == _doctor_argv(home)
    cli = max(i for i, c in enumerate(agent) if f"{home}/.local" in " ".join(c))
    assert cli < len(agent) - 1
    assert result.stdout.index(f"provider CLI: upgraded (version {PIN})") < result.stdout.index(
        DOCTOR_PASSED
    )


def test_doctor_step_is_fixed_in_the_script():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "readonly DOCTOR_SECONDS=300\n" in text
    assert "readonly DOCTOR_MAX_BYTES=65536\n" in text
    run = (
        'as_agent /usr/bin/setsid -w /usr/bin/timeout -k 5 "$DOCTOR_SECONDS"'
        ' "$VENV_DIR/bin/ostack-agent" doctor </dev/null 2>&1 |'
    )
    assert text.count(run) == 1
    # ostack-agent is only ever run there (never by root, never with --json).
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    runs = [ln for ln in code if "bin/ostack-agent" in ln]
    assert [ln.strip() for ln in runs] == [run]
    assert "--json" not in text
    assert text.count("run_upgrade_doctor") == 2
    tail = text[text.index('say "OK: $AGENT_USER cannot read the checked /home/stack secrets"') :]
    assert tail.split("\n")[1:4] == [
        'if [ "$UPGRADE" -eq 1 ]; then',
        "    run_upgrade_doctor",
        "fi",
    ]


def test_help_and_header_document_doctor(tmp_path):
    result = _run_real(["--upgrade", "--help"], tmp_path)
    assert result.returncode == 0
    help_text = " ".join(result.stdout.split())
    assert (
        "ends with one run of 'ostack-agent doctor' as ostack-agent (exit 1 when it reports"
        " FAIL or does not complete; the upgrade is not rolled back)"
    ) in help_text
    header = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)
    text = " ".join(" ".join(header).replace("#", " ").split())
    for phrase in (
        "--upgrade ends, only after every step above and the final /home/stack check passed,"
        ' with one run of "ostack-agent doctor" of the upgraded venv as the agent',
        "fixed time limit DOCTOR_SECONDS, no option): root never runs ostack-agent itself",
        "shown through a pipe, never root's terminal, and is not parsed",
        'Exit 0 prints "upgrade: ostack-agent doctor passed" (exit 0)',
        "the upgrade is kept, never rolled back",
        "A first run (no --upgrade) never runs doctor",
    ):
        assert phrase in text, phrase
