"""Tests for ``runtime/remove-runtime-user.sh`` (remove the runtime OS user).

The whole script runs without root: a probe copy replaces only the
AGENT_HOME, PUB_DIR and TMP_ROOT constants with paths under tmp_path and
defines fake functions for ``id``, ``getent``, ``pgrep``, ``stat`` (owner
per path: FAKE_CLAUDE_UID / FAKE_SOCKS_UID under TMP_ROOT, else
FAKE_DIR_UID) and ``userdel`` (and
logging wrappers around ``rm``/``rmdir``, which then run for real on the
tmp_path directory). Every fake appends its argv to FAKE_LOG; the write
commands also print a ``[fake:<name>]`` marker on stdout so their position
after the summary and the prompt is checked. Usage errors, ``--help`` and
the non-root refusal run the real script, which stops before any change.
"""

import os
import re
import shutil
import stat
import subprocess  # nosec B404 - test runs a local script with fixed argv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "remove-runtime-user.sh"
BASH = shutil.which("bash") or "/bin/bash"
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)
HOME_LINE = "readonly AGENT_HOME=/home/ostack-agent\n"
PUB_LINE = "readonly PUB_DIR=/var/lib/ostack-agent\n"
TMP_LINE = "readonly TMP_ROOT=/tmp\n"
TMP_RM_LINE = (
    'rm -rf --one-file-system -- "$path" || fail 1 "cannot remove $path; remove it manually"'
)
UMASK_LINE = "umask 077\n"
WRITES = ("userdel", "rm", "rmdir")

FAKES = r"""
fake_log() {
    printf '%s\037' "$@" >>"$FAKE_LOG"
    printf '\n' >>"$FAKE_LOG"
}
id() {
    fake_log id "$@"
    [ "$*" = -u ] || return 1
    printf '%s\n' "$FAKE_EUID"
}
getent() {
    fake_log getent "$@"
    [ "$FAKE_USER" = present ] || return "$FAKE_GETENT_RC"
    printf '%s:x:%s:%s::%s:/bin/bash\n' "$FAKE_NAME" "$FAKE_UID" "$FAKE_UID" "$FAKE_HOME"
}
pgrep() {
    fake_log pgrep "$@"
    return "$FAKE_PGREP_RC"
}
stat() {
    local owner=$FAKE_DIR_UID
    fake_log stat "$@"
    case "${!#}" in
        "$FAKE_TMP_ROOT"/cc-socks) owner=$FAKE_SOCKS_UID ;;
        "$FAKE_TMP_ROOT"/*) owner=$FAKE_CLAUDE_UID ;;
    esac
    [ "$owner" != fail ] || return 1
    printf '%s\n' "$owner"
}
userdel() {
    fake_log userdel "$@"
    printf '[fake:userdel]\n'
    return "$FAKE_USERDEL_RC"
}
rm() {
    fake_log rm "$@"
    printf '[fake:rm]\n'
    case "$FAKE_RM" in
        ok) ;;
        fail-tmp) [ "$2" != --one-file-system ] || return 1 ;;
        *) return 1 ;;
    esac
    command rm "$@"
}
rmdir() {
    fake_log rmdir "$@"
    printf '[fake:rmdir]\n'
    command rmdir "$@"
}
"""


def _code_lines():
    """Script lines without comments (full-line and trailing ` # ...`)."""
    lines = []
    for raw in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"\s+#\s.*$", "", line)
        lines.append(line)
    return lines


CODE = _code_lines()


def _probe(tmp_path):
    text = SCRIPT.read_text(encoding="utf-8")
    for line in (HOME_LINE, PUB_LINE, TMP_LINE, UMASK_LINE):
        assert text.count(line) == 1, line
    text = text.replace(HOME_LINE, f"readonly AGENT_HOME={tmp_path / 'home'}\n")
    text = text.replace(PUB_LINE, f"readonly PUB_DIR={tmp_path / 'pub'}\n")
    text = text.replace(TMP_LINE, f"readonly TMP_ROOT={tmp_path / 'tmp'}\n")
    text = text.replace(UMASK_LINE, UMASK_LINE + FAKES)
    probe = tmp_path / "remove-runtime-user.sh"
    probe.write_text(text, encoding="utf-8")
    return probe


def _layout(tmp_path, home=True, pub=True, pub_file=True):
    (tmp_path / "tmp").mkdir()
    if home:
        (tmp_path / "home" / ".config" / "ostack-agent").mkdir(parents=True)
    if pub:
        (tmp_path / "pub").mkdir()
        if pub_file:
            (tmp_path / "pub" / "ostack-ro.pub").write_text("ssh-ed25519 AAAA fake\n")


def _run(tmp_path, stdin="ostack-agent\n", args=(), probe=None, extra_env=None, **fake):
    probe = probe or _probe(tmp_path)
    log = tmp_path / "calls.log"
    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "FAKE_EUID": fake.get("euid", "0"),
        "FAKE_USER": fake.get("user", "present"),
        "FAKE_GETENT_RC": str(fake.get("getent_rc", 2)),
        "FAKE_NAME": fake.get("name", "ostack-agent"),
        "FAKE_UID": fake.get("uid", "1501"),
        "FAKE_HOME": fake.get("home", str(tmp_path / "home")),
        "FAKE_PGREP_RC": str(fake.get("pgrep_rc", 1)),
        "FAKE_DIR_UID": fake.get("dir_uid", "0"),
        "FAKE_TMP_ROOT": str(tmp_path / "tmp"),
        "FAKE_CLAUDE_UID": fake.get("claude_uid", "1501"),
        "FAKE_SOCKS_UID": fake.get("socks_uid", "1501"),
        "FAKE_USERDEL_RC": str(fake.get("userdel_rc", 0)),
        "FAKE_RM": fake.get("rm", "ok"),
        **(extra_env or {}),
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(probe), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
        cwd=str(tmp_path),
    )
    calls = []
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            calls.append(line.split("\x1f")[:-1])
    return result, calls


def _writes(calls):
    return [c for c in calls if c[0] in WRITES]


def _run_real(args, tmp_path):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(SCRIPT), *args],
        input="ostack-agent\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"HOME": str(tmp_path), "PATH": "/usr/sbin:/usr/bin:/bin"},
        cwd=str(tmp_path),
    )


# 1. static checks


def test_bash_syntax_ok():
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr


def test_shellcheck_clean():
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        venv = ROOT / ".venv" / "bin" / "shellcheck"
        shellcheck = str(venv) if venv.exists() else None
    if shellcheck is None:
        pytest.skip("shellcheck not installed")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [shellcheck, "-s", "bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_executable_and_shebang():
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    assert SCRIPT.read_text(encoding="utf-8").splitlines()[0] == "#!/bin/bash"


def test_strict_mode_umask_locale_path():
    assert "set -euo pipefail" in CODE
    assert "umask 077" in CODE
    assert "export LC_ALL=C" in CODE
    assert "export PATH=/usr/sbin:/usr/bin" in CODE


def test_fixed_constants():
    assert "readonly AGENT_USER=ostack-agent" in CODE
    assert "readonly AGENT_HOME=/home/ostack-agent" in CODE
    assert "readonly PUB_DIR=/var/lib/ostack-agent" in CODE
    assert 'readonly PUB_FILE="$PUB_DIR/ostack-ro.pub"' in CODE


@pytest.mark.parametrize(
    "pattern",
    [
        r"\brm\s+(-\S+\s+)*-[a-zA-Z]*[rR]",
        r"--recursive",
        r"\beval\b",
        r"\bbash\s+-c\b",
        r"\bsh\s+-c\b",
        r"(^|[;&|(]\s*|\s)sudo\s",
        r"--force\b",
        r"--yes\b",
        r"/home/stack/",
        r"\bOSTACK_[A-Z_]*\b|\bAGENT_USER=\$|\bAGENT_HOME=\$|\bPUB_DIR=\$",
    ],
)
def test_forbidden_constructs_absent(pattern):
    # The one recursive rm: the fixed /tmp directories of the user's uid.
    code = [line for line in CODE if line != TMP_RM_LINE]
    assert [line for line in code if re.search(pattern, line)] == []


def test_only_recursive_rm_is_the_tmp_dir_line():
    assert CODE.count(TMP_RM_LINE) == 1
    assert "readonly TMP_ROOT=/tmp" in CODE
    assert [line for line in CODE if "TMP_ROOT/" in line and "for path in" in line] == [
        'for path in "$TMP_ROOT/claude-$AGENT_UID" "$TMP_ROOT/cc-socks"; do'
    ]


def test_write_commands_use_fixed_argv():
    assert [line for line in CODE if re.search(r"^userdel\b", line)] == [
        'userdel --remove -- "$AGENT_USER" ||'
    ]
    assert [line for line in CODE if re.search(r"^rm\b", line)] == [
        TMP_RM_LINE,
        'rm -f -- "$PUB_FILE" || fail 1 "cannot remove $PUB_FILE; remove it manually"',
    ]
    assert [line for line in CODE if re.search(r"^rmdir\b", line)] == [
        'rmdir -- "$PUB_DIR" || fail 1 "cannot remove $PUB_DIR; remove it manually"'
    ]


# 2. real script: usage, help, non-root


@pytest.mark.parametrize(
    "args",
    [
        ["--yes"],
        ["-y"],
        ["secret-value-xyz"],
        ["--user", "other"],
        ["--help", "secret-value-xyz"],
        ["-h", "-h"],
        [""],
    ],
)
def test_usage_error_exit_2_without_echo(tmp_path, args):
    result = _run_real(args, tmp_path)
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "remove-runtime-user: unknown argument; see --help\n"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help(tmp_path, flag):
    result = _run_real([flag], tmp_path)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: remove-runtime-user.sh [-h|--help]\n")
    assert "create-reader-credential.sh --revoke" in result.stdout
    assert result.stderr == ""


@NOT_ROOT
def test_real_script_refuses_non_root(tmp_path):
    result = _run_real([], tmp_path)
    assert result.returncode == 2
    assert result.stderr == "remove-runtime-user: must be run as root\n"
    assert result.stdout == ""


def test_probe_refuses_non_root_before_any_check(tmp_path):
    _layout(tmp_path)
    result, calls = _run(tmp_path, euid="1000")
    assert result.returncode == 2
    assert calls == [["id", "-u"]]
    assert (tmp_path / "pub" / "ostack-ro.pub").exists()


# 3. full removal


def test_removes_user_and_pub_dir_in_order(tmp_path):
    _layout(tmp_path)
    pub = tmp_path / "pub"
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert calls == [
        ["id", "-u"],
        ["getent", "passwd", "--", "ostack-agent"],
        ["pgrep", "-u", "ostack-agent"],
        ["stat", "-c", "%u", "--", str(pub)],
        ["userdel", "--remove", "--", "ostack-agent"],
        ["rm", "-f", "--", str(pub / "ostack-ro.pub")],
        ["rmdir", "--", str(pub)],
    ]
    out = result.stdout
    prompt = out.index("Type ostack-agent to confirm: ")
    assert out.index("This removes:") < out.index("It does not touch:") < prompt
    assert prompt < out.index("[fake:userdel]") < out.index("[fake:rm]")
    assert out.index("[fake:rm]") < out.index("[fake:rmdir]") < out.index("removed.")
    assert not pub.exists()
    assert result.stderr == ""


def test_summary_and_next_steps_text(tmp_path):
    _layout(tmp_path)
    result, _ = _run(tmp_path)
    out = result.stdout
    for text in (
        "the OS user ostack-agent and its private group",
        f"its whole home {tmp_path / 'home'}",
        "provider token, clouds.yaml, ssh keys, Claude CLI and audit log",
        "its mail spool /var/spool/mail/ostack-agent",
        f"{tmp_path / 'pub'} (the published public key ostack-ro.pub)",
        "the Keystone user and application credential of the agent",
        "node-wrapper/uninstall.yml",
        "/home/stack",
        "Run runtime/create-reader-credential.sh --revoke (as stack) first",
        "optionally delete the Keystone user of the agent",
    ):
        assert text in out, text


def test_user_only_without_pub_dir(tmp_path):
    _layout(tmp_path, pub=False)
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert _writes(calls) == [["userdel", "--remove", "--", "ostack-agent"]]
    assert "published public key" not in result.stdout


def test_pub_dir_without_key_file(tmp_path):
    _layout(tmp_path, pub_file=False)
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert [c[0] for c in _writes(calls)] == ["userdel", "rm", "rmdir"]
    assert not (tmp_path / "pub").exists()


# 4. idempotent / directory only


def test_nothing_to_remove_without_prompt(tmp_path):
    result, calls = _run(tmp_path, stdin="", user="absent")
    assert result.returncode == 0
    assert result.stdout == "nothing to remove\n"
    assert "confirm" not in result.stdout
    assert _writes(calls) == []
    assert [c[0] for c in calls] == ["id", "getent"]


def test_user_absent_only_dir_offered(tmp_path):
    _layout(tmp_path, home=False)
    result, calls = _run(tmp_path, user="absent")
    assert result.returncode == 0, result.stderr
    assert "the OS user" not in result.stdout
    assert "published public key" in result.stdout
    assert "Type ostack-agent to confirm: " in result.stdout
    assert [c[0] for c in calls] == ["id", "getent", "stat", "rm", "rmdir"]
    assert not (tmp_path / "pub").exists()


def test_user_absent_dir_present_still_needs_confirmation(tmp_path):
    _layout(tmp_path, home=False)
    result, calls = _run(tmp_path, stdin="yes\n", user="absent")
    assert result.returncode == 1
    assert _writes(calls) == []
    assert (tmp_path / "pub" / "ostack-ro.pub").exists()


# 5. refusals before the prompt


def _setup_pub_symlink(tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "pub").symlink_to(tmp_path / "elsewhere")


def _setup_pub_not_dir(tmp_path):
    (tmp_path / "pub").write_text("x\n")


def _setup_pub_extra_entry(tmp_path):
    (tmp_path / "pub" / "other").write_text("x\n")


def _setup_pub_hidden_entry(tmp_path):
    (tmp_path / "pub" / ".ostack-ro.pub.abc123").write_text("x\n")


def _setup_pub_file_symlink(tmp_path):
    (tmp_path / "pub" / "ostack-ro.pub").unlink()
    (tmp_path / "target").write_text("x\n")
    (tmp_path / "pub" / "ostack-ro.pub").symlink_to(tmp_path / "target")


def _setup_pub_file_dangling(tmp_path):
    (tmp_path / "pub" / "ostack-ro.pub").unlink()
    (tmp_path / "pub" / "ostack-ro.pub").symlink_to(tmp_path / "missing")


def _setup_pub_file_dir(tmp_path):
    (tmp_path / "pub" / "ostack-ro.pub").unlink()
    (tmp_path / "pub" / "ostack-ro.pub").mkdir()


def _setup_home_symlink(tmp_path):
    shutil.rmtree(tmp_path / "home")
    (tmp_path / "real-home").mkdir()
    (tmp_path / "home").symlink_to(tmp_path / "real-home")


REFUSALS = {
    "uid-0": ({"uid": "0"}, None, "ostack-agent has uid 0"),
    "uid-00": ({"uid": "00"}, None, "ostack-agent has uid 0"),
    "system-user": ({"uid": "999"}, None, "is a system user"),
    "uid-not-number": ({"uid": "abc"}, None, "unexpected uid"),
    "other-home": ({"home": "/home/other"}, None, "is not"),
    "other-name": ({"name": "other"}, None, "unexpected passwd entry"),
    "getent-error": ({"user": "absent", "getent_rc": 1}, None, "cannot read the passwd"),
    "home-symlink": ({}, _setup_home_symlink, "is a symlink"),
    "processes": ({"pgrep_rc": 0}, None, "end its sessions first"),
    "pgrep-error": ({"pgrep_rc": 3}, None, "cannot check the processes"),
    "pub-symlink": ({}, _setup_pub_symlink, "is a symlink"),
    "pub-not-dir": ({}, _setup_pub_not_dir, "is not a directory"),
    "pub-not-root": ({"dir_uid": "1501"}, None, "is not owned by root"),
    "pub-extra": ({}, _setup_pub_extra_entry, "other entries"),
    "pub-hidden": ({}, _setup_pub_hidden_entry, "other entries"),
    "pubfile-symlink": ({}, _setup_pub_file_symlink, "is not a regular file"),
    "pubfile-dangling": ({}, _setup_pub_file_dangling, "is not a regular file"),
    "pubfile-dir": ({}, _setup_pub_file_dir, "is not a regular file"),
}


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_refusal_before_prompt_changes_nothing(tmp_path, case):
    fake, setup, message = REFUSALS[case]
    _layout(tmp_path, pub=case not in ("pub-not-dir", "pub-symlink"))
    if setup is not None:
        setup(tmp_path)
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    result, calls = _run(tmp_path, **fake)
    assert result.returncode == 1
    assert message in result.stderr
    assert result.stderr.endswith("; nothing was changed\n")
    assert "confirm" not in result.stdout
    assert "This removes:" not in result.stdout
    assert _writes(calls) == []
    after = sorted(str(p) for p in tmp_path.rglob("*") if p.name != "calls.log")
    assert [p for p in after if not p.endswith("remove-runtime-user.sh")] == [
        p for p in before if not p.endswith("remove-runtime-user.sh")
    ]


# 6. confirmation


@pytest.mark.parametrize(
    "stdin",
    [
        "",
        "\n",
        "yes\n",
        "y\n",
        "ostack-agent \n",
        " ostack-agent\n",
        "Ostack-agent\n",
        "ostack-agent\r\n",
        "ostack-agent",
        "secret-answer-xyz\n",
        "\nostack-agent\n",
    ],
)
def test_wrong_confirmation_changes_nothing(tmp_path, stdin):
    _layout(tmp_path)
    result, calls = _run(tmp_path, stdin=stdin)
    assert result.returncode == 1
    assert result.stderr == "remove-runtime-user: not confirmed; nothing was changed\n"
    assert _writes(calls) == []
    assert "secret-answer-xyz" not in result.stdout + result.stderr
    assert (tmp_path / "pub" / "ostack-ro.pub").exists()


# 7. removal failures


def test_userdel_failure_keeps_pub_dir(tmp_path):
    _layout(tmp_path)
    result, calls = _run(tmp_path, userdel_rc=8)
    assert result.returncode == 1
    assert result.stderr == (
        "remove-runtime-user: userdel failed or was incomplete; "
        f"{tmp_path / 'pub'} was not removed; check ostack-agent and "
        f"{tmp_path / 'home'} manually\n"
    )
    assert _writes(calls) == [["userdel", "--remove", "--", "ostack-agent"]]
    assert (tmp_path / "pub" / "ostack-ro.pub").exists()
    assert "removed.\n" not in result.stdout


def test_userdel_exit_12_home_not_removed_is_a_failure(tmp_path):
    # userdel exit 12: the user is gone but its home could not be removed.
    _layout(tmp_path)
    result, calls = _run(tmp_path, userdel_rc=12)
    assert result.returncode == 1
    assert "userdel failed or was incomplete" in result.stderr
    assert _writes(calls) == [["userdel", "--remove", "--", "ostack-agent"]]
    assert (tmp_path / "pub" / "ostack-ro.pub").exists()


def test_mail_spool_line_only_with_user(tmp_path):
    _layout(tmp_path, home=False)
    result, _ = _run(tmp_path, user="absent")
    assert result.returncode == 0, result.stderr
    assert "mail spool" not in result.stdout


def test_rm_failure_exit_1(tmp_path):
    _layout(tmp_path)
    result, calls = _run(tmp_path, rm="fail")
    assert result.returncode == 1
    assert "cannot remove" in result.stderr
    assert [c[0] for c in _writes(calls)] == ["userdel", "rm"]
    assert (tmp_path / "pub").exists()


def test_rmdir_failure_exit_1(tmp_path):
    _layout(tmp_path)
    # A file created after the checks makes rmdir fail; the script never
    # falls back to a recursive removal.
    probe_rm = 'command rm "$@"'
    probe = _probe(tmp_path)
    text = probe.read_text(encoding="utf-8")
    assert text.count(probe_rm) == 1
    late = tmp_path / "pub" / "late"
    probe.write_text(text.replace(probe_rm, f'{probe_rm} && printf x >"{late}"'), encoding="utf-8")
    result, calls = _run(tmp_path, probe=probe)
    assert result.returncode == 1
    assert "cannot remove" in result.stderr
    assert late.exists()
    assert [c[0] for c in _writes(calls)] == ["userdel", "rm", "rmdir"]


# 8. scope: only the fixed user and paths


@pytest.mark.parametrize("with_tmp", [False, True])
def test_commands_never_leave_fixed_paths(tmp_path, with_tmp):
    _layout(tmp_path)
    tmp_dirs = {str(tmp_path / "tmp" / "claude-1501"), str(tmp_path / "tmp" / "cc-socks")}
    if with_tmp:
        _tmp_layout(tmp_path)
    result, calls = _run(tmp_path)
    assert result.returncode == 0
    allowed = {"ostack-agent", str(tmp_path / "pub"), str(tmp_path / "pub" / "ostack-ro.pub")}
    allowed |= tmp_dirs
    for call in calls:
        assert "/home/stack" not in " ".join(call), call
        assert "sudo" not in call, call
        for arg in call[1:]:
            if arg.startswith("-"):
                continue
            if arg.startswith("/") or arg == "ostack-agent" or arg == "passwd":
                assert arg in allowed or arg == "passwd", call
        if call[0] == "rm" and call[-1] in tmp_dirs:
            assert call == ["rm", "-rf", "--one-file-system", "--", call[-1]], call
        elif call[0] in ("rm", "rmdir"):
            assert not any(a.startswith("-") and "r" in a.lower() for a in call[1:]), call
    if with_tmp:
        assert sorted(c[-1] for c in calls if c[0] == "rm" and c[-1] in tmp_dirs) == sorted(
            tmp_dirs
        )


def test_environment_cannot_select_another_user(tmp_path):
    _layout(tmp_path)
    other = tmp_path / "other"
    result, calls = _run(
        tmp_path,
        extra_env={
            "AGENT_USER": "stack",
            "AGENT_HOME": "/home/stack",
            "PUB_DIR": str(other),
            "PUB_FILE": str(other / "x"),
        },
    )
    assert result.returncode == 0, result.stderr
    assert ["userdel", "--remove", "--", "ostack-agent"] in calls
    for call in calls:
        assert (
            "stack" not in call and "/home/stack" not in call and str(other) not in " ".join(call)
        )


# 9. Claude CLI directories in /tmp


def _tmp_layout(tmp_path, claude=True, socks=True):
    """claude-1501 and cc-socks with content, including a symlink to an outside file."""
    outside = tmp_path / "outside.txt"
    if not outside.exists():
        outside.write_text("keep\n")
    if claude:
        d = tmp_path / "tmp" / "claude-1501"
        (d / "proj" / "tasks").mkdir(parents=True)
        (d / "proj" / "tasks" / "out.txt").write_text("x\n")
        (d / "link").symlink_to(outside)
        (d / "dirlink").symlink_to(tmp_path / "pub")
    if socks:
        d = tmp_path / "tmp" / "cc-socks"
        d.mkdir()
        (d / "s.sock").write_text("")
        (d / "link").symlink_to(outside)


def test_tmp_dirs_removed_after_userdel_before_pub_dir(tmp_path):
    _layout(tmp_path)
    _tmp_layout(tmp_path)
    tmp = tmp_path / "tmp"
    claude, socks = tmp / "claude-1501", tmp / "cc-socks"
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert _writes(calls) == [
        ["userdel", "--remove", "--", "ostack-agent"],
        ["rm", "-rf", "--one-file-system", "--", str(claude)],
        ["rm", "-rf", "--one-file-system", "--", str(socks)],
        ["rm", "-f", "--", str(tmp_path / "pub" / "ostack-ro.pub")],
        ["rmdir", "--", str(tmp_path / "pub")],
    ]
    # Checked once before the prompt and once again right before removal.
    assert [c for c in calls if c[0] == "stat" and c[-1] == str(claude)] == [
        ["stat", "-c", "%u", "--", str(claude)]
    ] * 2
    assert not claude.exists() and not socks.exists()
    assert (tmp_path / "outside.txt").read_text() == "keep\n"
    assert sorted(p.name for p in tmp.iterdir()) == []
    out = result.stdout
    assert f"  - {claude} (Claude CLI temporary files of ostack-agent)\n" in out
    assert f"  - {socks} (Claude CLI temporary files of ostack-agent)\n" in out
    assert out.index("This removes:") < out.index(str(claude)) < out.index("It does not touch:")
    assert "not removed" not in out
    assert out.index("Type ostack-agent to confirm: ") < out.index("[fake:userdel]")
    assert result.stderr == ""


def test_summary_unchanged_without_tmp_dirs(tmp_path):
    _layout(tmp_path)
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "Claude CLI temporary files" not in result.stdout
    assert "not removed" not in result.stdout
    assert [c for c in calls if c[0] == "stat"] == [
        ["stat", "-c", "%u", "--", str(tmp_path / "pub")]
    ]


@pytest.mark.parametrize("which", ["claude", "socks"])
def test_tmp_dir_of_other_owner_not_removed(tmp_path, which):
    _layout(tmp_path)
    _tmp_layout(tmp_path)
    name = "claude-1501" if which == "claude" else "cc-socks"
    other = "cc-socks" if which == "claude" else "claude-1501"
    path = tmp_path / "tmp" / name
    result, calls = _run(tmp_path, **{f"{which}_uid": "1600"})
    assert result.returncode == 0, result.stderr
    assert path.is_dir() and any(path.iterdir())
    assert not (tmp_path / "tmp" / other).exists()
    assert ["rm", "-rf", "--one-file-system", "--", str(path)] not in calls
    out = result.stdout
    line = f"  - not removed (not owned by ostack-agent / not a directory): {path}\n"
    assert line in out
    assert out.index("It does not touch:") < out.index(line) < out.index("Type ostack-agent")
    assert f"{path} (Claude CLI temporary files" not in out


def test_tmp_dir_stat_failure_not_removed(tmp_path):
    _layout(tmp_path)
    _tmp_layout(tmp_path, socks=False)
    path = tmp_path / "tmp" / "claude-1501"
    result, calls = _run(tmp_path, claude_uid="fail")
    assert result.returncode == 0, result.stderr
    assert path.is_dir()
    assert f"not removed (not owned by ostack-agent / not a directory): {path}" in result.stdout
    assert [c[0] for c in _writes(calls)] == ["userdel", "rm", "rmdir"]


def test_tmp_dir_symlink_not_followed(tmp_path):
    _layout(tmp_path)
    target = tmp_path / "target-dir"
    target.mkdir()
    (target / "keep.txt").write_text("keep\n")
    path = tmp_path / "tmp" / "claude-1501"
    path.symlink_to(target)
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert path.is_symlink()
    assert (target / "keep.txt").read_text() == "keep\n"
    assert f"not removed (not owned by ostack-agent / not a directory): {path}" in result.stdout
    assert not [c for c in calls if c[0] == "rm" and c[-1] == str(path)]
    assert not [c for c in calls if c[0] == "stat" and c[-1] == str(path)]


def test_tmp_dir_dangling_symlink_not_removed(tmp_path):
    _layout(tmp_path)
    path = tmp_path / "tmp" / "cc-socks"
    path.symlink_to(tmp_path / "missing")
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert path.is_symlink()
    assert f"not removed (not owned by ostack-agent / not a directory): {path}" in result.stdout
    assert not [c for c in calls if c[0] == "rm" and c[-1] == str(path)]


def test_tmp_regular_file_not_removed(tmp_path):
    _layout(tmp_path)
    path = tmp_path / "tmp" / "claude-1501"
    path.write_text("x\n")
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert path.read_text() == "x\n"
    assert f"not removed (not owned by ostack-agent / not a directory): {path}" in result.stdout
    assert not [c for c in calls if c[0] == "rm" and c[-1] == str(path)]


def test_claude_dir_of_other_uid_never_touched(tmp_path):
    _layout(tmp_path)
    other = tmp_path / "tmp" / "claude-1600"
    other.mkdir()
    (other / "f").write_text("x\n")
    padded = tmp_path / "tmp" / "claude-01501"
    padded.mkdir()
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (other / "f").exists() and padded.is_dir()
    for call in calls:
        assert str(other) not in call and str(padded) not in call, call
    assert "claude-1600" not in result.stdout and "claude-01501" not in result.stdout


def test_uid_with_leading_zero_uses_decimal_path(tmp_path):
    _layout(tmp_path)
    _tmp_layout(tmp_path, socks=False)
    result, calls = _run(tmp_path, uid="01501")
    assert result.returncode == 0, result.stderr
    assert ["rm", "-rf", "--one-file-system", "--", str(tmp_path / "tmp" / "claude-1501")] in calls
    assert not (tmp_path / "tmp" / "claude-1501").exists()


@pytest.mark.parametrize("stdin", ["", "yes\n", "ostack-agent \n"])
def test_tmp_dirs_kept_without_confirmation(tmp_path, stdin):
    _layout(tmp_path)
    _tmp_layout(tmp_path)
    result, calls = _run(tmp_path, stdin=stdin)
    assert result.returncode == 1
    assert _writes(calls) == []
    assert (tmp_path / "tmp" / "claude-1501" / "proj" / "tasks" / "out.txt").exists()
    assert (tmp_path / "tmp" / "cc-socks" / "s.sock").exists()


def test_user_absent_tmp_never_touched(tmp_path):
    _layout(tmp_path, home=False)
    _tmp_layout(tmp_path)
    result, calls = _run(tmp_path, user="absent")
    assert result.returncode == 0, result.stderr
    assert [c[0] for c in calls] == ["id", "getent", "stat", "rm", "rmdir"]
    for call in calls:
        assert not any(str(tmp_path / "tmp") in a for a in call), call
    assert (tmp_path / "tmp" / "claude-1501").is_dir()
    assert (tmp_path / "tmp" / "cc-socks").is_dir()
    assert "Claude CLI temporary files" not in result.stdout
    assert "not removed" not in result.stdout


def test_user_absent_only_tmp_dirs_nothing_to_remove(tmp_path):
    (tmp_path / "tmp").mkdir()
    _tmp_layout(tmp_path)
    result, calls = _run(tmp_path, stdin="", user="absent")
    assert result.returncode == 0
    assert result.stdout == "nothing to remove\n"
    assert [c[0] for c in calls] == ["id", "getent"]
    assert (tmp_path / "tmp" / "claude-1501").is_dir()


@pytest.mark.parametrize("rc", [8, 12])
def test_userdel_failure_keeps_tmp_dirs(tmp_path, rc):
    _layout(tmp_path)
    _tmp_layout(tmp_path)
    result, calls = _run(tmp_path, userdel_rc=rc)
    assert result.returncode == 1
    assert _writes(calls) == [["userdel", "--remove", "--", "ostack-agent"]]
    assert (tmp_path / "tmp" / "claude-1501").is_dir()
    assert (tmp_path / "tmp" / "cc-socks").is_dir()


def test_tmp_rm_failure_exit_1_keeps_pub_dir(tmp_path):
    _layout(tmp_path)
    _tmp_layout(tmp_path)
    claude = tmp_path / "tmp" / "claude-1501"
    result, calls = _run(tmp_path, rm="fail-tmp")
    assert result.returncode == 1
    assert result.stderr == f"remove-runtime-user: cannot remove {claude}; remove it manually\n"
    assert _writes(calls) == [
        ["userdel", "--remove", "--", "ostack-agent"],
        ["rm", "-rf", "--one-file-system", "--", str(claude)],
    ]
    assert (tmp_path / "pub" / "ostack-ro.pub").exists()
    assert "removed.\n" not in result.stdout


def _probe_with_hook(tmp_path, hook):
    """Probe whose fake userdel also runs ``hook`` (a change after the checks)."""
    probe = _probe(tmp_path)
    text = probe.read_text(encoding="utf-8")
    marker = "    printf '[fake:userdel]\\n'\n"
    assert text.count(marker) == 1
    probe.write_text(text.replace(marker, marker + f"    {hook}\n"), encoding="utf-8")
    return probe


def test_tmp_dir_replaced_by_symlink_after_checks_not_removed(tmp_path):
    _layout(tmp_path)
    _tmp_layout(tmp_path, socks=False)
    claude = tmp_path / "tmp" / "claude-1501"
    target = tmp_path / "target-dir"
    target.mkdir()
    (target / "keep.txt").write_text("keep\n")
    hook = f'command rm -r -- "{claude}" && ln -s -- "{target}" "{claude}"'
    result, calls = _run(tmp_path, probe=_probe_with_hook(tmp_path, hook))
    assert result.returncode == 1
    assert result.stderr == (
        f"remove-runtime-user: {claude} changed after the checks and was not removed; "
        "check it manually\n"
    )
    assert claude.is_symlink()
    assert (target / "keep.txt").exists()
    assert [c[0] for c in _writes(calls)] == ["userdel"]
    assert (tmp_path / "pub" / "ostack-ro.pub").exists()


def test_tmp_dir_gone_after_checks_is_skipped(tmp_path):
    _layout(tmp_path)
    _tmp_layout(tmp_path)
    claude = tmp_path / "tmp" / "claude-1501"
    result, calls = _run(tmp_path, probe=_probe_with_hook(tmp_path, f'command rm -r -- "{claude}"'))
    assert result.returncode == 0, result.stderr
    assert [c[-1] for c in _writes(calls)] == [
        "ostack-agent",
        str(tmp_path / "tmp" / "cc-socks"),
        str(tmp_path / "pub" / "ostack-ro.pub"),
        str(tmp_path / "pub"),
    ]


def test_help_names_tmp_dirs(tmp_path):
    result = _run_real(["--help"], tmp_path)
    assert result.returncode == 0
    assert "/tmp/claude-<uid>" in result.stdout  # noqa: S108  # nosec B108 - help text
    assert "/tmp/cc-socks" in result.stdout  # noqa: S108  # nosec B108 - help text
