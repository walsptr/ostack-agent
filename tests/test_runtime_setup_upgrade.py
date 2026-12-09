"""Tests for ``runtime/setup-runtime-user.sh --upgrade`` (deploy copy + venv).

The whole script runs without root: a probe copy replaces only the
AGENT_HOME constant with a directory under tmp_path and defines fake
functions for the commands that need root or a real user (``id``,
``getent``, ``useradd``, ``chown``, ``chmod``, ...). The fake ``runuser``
records every argv and then runs it for real through ``env -i`` (pip, venv
creation and the /home/stack read check are answered by the fake), so every
file in the "home" is written by a command that went through runuser.
Usage errors run the real script, which stops before any change.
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
runuser() {
    fake_log runuser "$@"
    local a=("$@")
    shift 8
    case "$1" in
        */bin/pip)
            if [ "$FAKE_PIP_RC" = force ]; then
                [ "$5" != --force-reinstall ]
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


def _repo(tmp_path):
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


def _snapshot(home):
    snap = {}
    for rel in PROTECTED:
        st = (home / rel).stat()
        snap[rel] = ((home / rel).read_bytes(), st.st_mode, st.st_mtime_ns)
    for rel in (".ssh", ".config/openstack", ".config/ostack-agent", ".local/bin"):
        st = (home / rel).stat()
        snap[rel] = (sorted(p.name for p in (home / rel).iterdir()), st.st_mode, st.st_mtime_ns)
    return snap


def _run(tmp_path, args=("--upgrade",), **fake):
    probe = _repo(tmp_path)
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


def _agent(calls, home):
    """argv of every runuser call (after the fixed clean-env prefix)."""
    prefix = [
        "-u",
        "ostack-agent",
        "--",
        "/usr/bin/env",
        "-i",
        f"HOME={home}",
        "PATH=/usr/bin",
        "LC_ALL=C",
    ]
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


CONFLICT = (
    "setup-runtime-user: --upgrade cannot be used with --claude-binary or --claude-version"
    " (see --help)\n"
)


@pytest.mark.parametrize(
    ("args", "stderr"),
    [
        (["--upgrade", "--upgrade"], "setup-runtime-user: --upgrade given more than once\n"),
        (["--upgrade", "--claude-binary", f"/{MARK}"], CONFLICT),
        (["--claude-binary", f"/{MARK}", "--upgrade"], CONFLICT),
        (["--upgrade", "--claude-version", "latest"], CONFLICT),
        (["--upgrade", "--claude-version", MARK], CONFLICT),
        (["--upgrade", "--no-extras", "--claude-version", "stable"], CONFLICT),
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
@pytest.mark.parametrize("args", [["--upgrade"], ["--upgrade", "--no-extras"]])
def test_upgrade_non_root_exits_2_without_changes(tmp_path, args):
    result = _run_real(args, tmp_path)
    assert result.returncode == 2
    assert result.stderr == "setup-runtime-user: must be run as root; nothing was changed\n"
    assert list(tmp_path.iterdir()) == []


def test_help_and_header_document_upgrade(tmp_path):
    result = _run_real(["--upgrade", "--help"], tmp_path)
    assert result.returncode == 0
    assert "       setup-runtime-user.sh --upgrade [--no-extras]" in result.stdout
    assert "  --upgrade    update the deploy copy and the venv of an existing" in result.stdout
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
        "not accepted with --claude-binary or --claude-version",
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
