"""Tests for runtime/setup-runtime-user.sh (dedicated runtime OS user).

The script needs root and changes the host, so most tests inspect its text
(comments stripped). Execution tests of the whole script only cover the
paths that stop before any change (usage errors, --help, non-root). The venv
step runs the script's own functions with a fake ``runuser`` that records
every argv, so the pip command line is locked without root or host changes.
"""

import base64
import os
import re
import shutil
import stat
import subprocess  # nosec B404 - test runs a local script with fixed argv
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "setup-runtime-user.sh"
VARS_FILE = ROOT / "node-wrapper" / "install-vars.yml"
BASH = shutil.which("bash") or "/bin/bash"
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)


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
TEXT = "\n".join(CODE)


def _lines_with(pattern):
    return [line for line in CODE if re.search(pattern, line)]


def _run(args, tmp_path, extra_env=None):
    env = {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": "/usr/sbin:/usr/bin:/bin",
        **(extra_env or {}),
    }
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
        cwd=str(tmp_path),
    )


# 1. syntax / lint


def test_bash_syntax_ok():
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr


def test_shellcheck_clean():
    shellcheck = shutil.which("shellcheck")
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


# 2. header and shell options


def test_executable_and_shebang():
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    assert SCRIPT.read_text(encoding="utf-8").splitlines()[0] == "#!/bin/bash"


def test_strict_mode_umask_locale_path():
    assert "set -euo pipefail" in CODE
    assert "umask 077" in CODE
    assert "export LC_ALL=C" in CODE
    assert "export PATH=/usr/sbin:/usr/bin" in CODE


def test_user_name_is_constant():
    assert "readonly AGENT_USER=ostack-agent" in CODE
    assert "readonly AGENT_HOME=/home/ostack-agent" in CODE


# 3. forbidden content


@pytest.mark.parametrize(
    "pattern",
    [
        r"\busermod\b",
        r"(^|\s)-G\b",
        r"--groups\b",
        r"NOPASSWD",
        r"(^|[;&|(]\s*|\s)sudo\s",
        r"\beval\b",
        r"\bwget\b",
        r"\bbash\s+-c\b",
        r"\bsh\s+-c\b",
        r"\bgpasswd\b",
        r"\bvisudo\b",
    ],
)
def test_forbidden_constructs_absent(pattern):
    assert _lines_with(pattern) == []


def test_no_write_to_sudoers():
    for line in _lines_with(r"sudoers"):
        assert not re.search(r">|\btee\b|\bcp\b|\binstall\b|\bmv\b|\bln\b|\bsed\b", line), line


# Lines about Python wheels of --wheelhouse (not the group wheel).
_PYTHON_WHEEL_LINES = {
    "readonly WHEEL_CORE=(openstacksdk pyyaml typer setuptools wheel)",
    'fail 1 "--wheelhouse SHA256SUMS names a wheel that is missing, a symlink or not" \\',
    'fail 1 "--wheelhouse lacks a required wheel ($core); nothing was changed"',
}


def test_wheel_only_in_read_only_membership_check():
    lines = [line for line in _lines_with(r"\bwheel\b") if line not in _PYTHON_WHEEL_LINES]
    assert lines, "existing user must be checked for wheel membership"
    for line in lines:
        assert re.search(r"\[ \"\$g\" != wheel \]|^for g in \$\(id -nG ", line), line
        assert "useradd" not in line


def test_no_permission_change_under_home_stack():
    for line in _lines_with(r"/home/stack"):
        assert not re.search(r"\b(chmod|chown|chgrp|setfacl|rm|mv)\b", line), line
    for line in _lines_with(r"\b(chmod|chown|chgrp|setfacl)\b"):
        assert "stack" not in line.replace("ostack", ""), line


def test_useradd_once_without_extra_groups():
    lines = _lines_with(r"\buseradd\b")
    assert len(lines) == 1
    assert TEXT.count("useradd") == 1
    start = CODE.index(lines[0])
    command = " ".join(CODE[start : start + 2])
    assert "--user-group" in command
    assert '--home-dir "$AGENT_HOME"' in command
    assert not re.search(r"(^|\s)-G\b|--groups|wheel|stack\b", command.replace("ostack", ""))


# 4. permissions and clouds.yaml handling


def test_chmod_0700_home_ssh_openstack_config():
    assert 'chmod 0700 "$AGENT_HOME"' in CODE
    assert 'readonly SSH_DIR="$AGENT_HOME/.ssh"' in CODE
    assert 'readonly OS_CONFIG_DIR="$AGENT_HOME/.config/openstack"' in CODE
    assert re.search(r'for d in "\$SSH_DIR" "\$OS_CONFIG_DIR"; do', TEXT)
    assert 'as_agent chmod 0700 "$d"' in CODE


def test_clouds_yaml_mode_600():
    assert 'readonly CLOUDS_FILE="$OS_CONFIG_DIR/clouds.yaml"' in CODE
    assert 'as_agent chmod 600 "$CLOUDS_FILE"' in CODE


def test_clouds_yaml_ownership_verified_not_changed():
    assert 'if ! as_agent test -O "$CLOUDS_FILE"; then' in CODE
    assert 'if ! as_agent test -f "$CLOUDS_FILE"; then' in CODE
    assert 'if as_agent test -L "$CLOUDS_FILE"; then' in CODE
    assert _index('as_agent test -O "$CLOUDS_FILE"') < _index('as_agent chmod 600 "$CLOUDS_FILE"')
    for line in _lines_with(r"\b(chown|chgrp)\b"):
        assert "CLOUDS_FILE" not in line and "clouds" not in line, line


def test_clouds_yaml_never_read_or_written():
    clouds = r"clouds\.yaml|\$CLOUDS_FILE|\$\{CLOUDS_FILE\}"
    for line in _lines_with(clouds):
        assert not re.search(r"\b(cat|head|tail|less|more|grep|awk|sed|cp|tee|dd)\b", line), line
        assert not re.search(r">|<", line), line
        if re.search(r"\b(echo|printf|say)\b", line):
            assert "$(" not in line and "`" not in line, line


def test_only_validated_public_key_printed():
    assert _lines_with(r"\bcat\b") == []
    # The agent's .pub is read as the agent; root reads only its own copy.
    assert _lines_with(r"\bhead\b") == [
        # --wheelhouse: root reads SHA256SUMS of the bundle (size checked).
        'content=$(head -c "$((WHEEL_SUMS_MAX_BYTES + 1))" -- "$sums" 2>/dev/null'
        " | tr '\\000' '?'",
        'pub=$(as_agent head -c 1024 -- "$SSH_KEY.pub")',
        'current=$(head -c 2048 -- "$PUB_FILE" && printf x) ||',
        "2>/dev/null </dev/null | head -c 256) &&",
        '[ "$(as_agent head -c 2 -- "$tmp")" = \'#!\' ]; }; then',
        # Size cap of the doctor output (a pipe, no file is opened).
        "/usr/bin/tr -cd '\\011\\012\\040-\\176' | /usr/bin/head -c \"$DOCTOR_MAX_BYTES\"",
    ]
    # Build commit: root reads files of the checkout's .git with one
    # O_NOFOLLOW|O_NONBLOCK dd open (size checked from the bytes read).
    assert _lines_with(r"\bdd\b") == [
        'data=$(/usr/bin/timeout -k 1 5 /usr/bin/dd if="$1" iflag=nofollow,nonblock,fullblock \\'
    ]
    assert 'if [[ ! "$pub" =~ $PUBKEY_RE ]]; then' in CODE
    assert _index('if [[ ! "$pub" =~ $PUBKEY_RE ]]') < _index('say "$pub"')


def _pubkey_matches(value):
    line = next(x for x in CODE if x.startswith("readonly PUBKEY_RE="))
    probe = f'{line}\n[[ "$1" =~ $PUBKEY_RE ]]\n'
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-c", probe, "probe", value],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result.returncode == 0


def _fake_blob(seed=1):
    """Base64 of a well-formed (fake, scrubbed) ed25519 public key blob."""
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(
        (seed * 7 + i * 13) % 256 for i in range(32)
    )
    return base64.b64encode(blob).decode("ascii")


FAKE_KEY = _fake_blob()
FAKE_PUB = f"ssh-ed25519 {FAKE_KEY} ostack-agent-ro"
PREFIX = "AAAAC3NzaC1lZDI1NTE5AAAAI"


class _VarsLoader(yaml.SafeLoader):
    """SafeLoader that also accepts Ansible's ``!unsafe`` tag on scalars."""


_VarsLoader.add_constructor("!unsafe", lambda loader, node: loader.construct_scalar(node))


def _install_vars():
    loader = _VarsLoader(VARS_FILE.read_text(encoding="utf-8"))
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def _playbook_pubkey_ok(value):
    return re.fullmatch(_install_vars()["ostack_pubkey_regex"], value) is not None


PUBKEY_ACCEPTED = [
    FAKE_PUB,
    f"ssh-ed25519 {FAKE_KEY}",
    f"ssh-ed25519 {_fake_blob(5)} ostack-agent@example-host",
    f"ssh-ed25519 {_fake_blob(9)} a_b.c-d",
    f"ssh-ed25519 {PREFIX}{'+/' * 21}A",
]
PUBKEY_REJECTED = [
    "",
    "ssh-ed25519",
    f"ssh-ed25519 {FAKE_KEY}\nssh-ed25519 {FAKE_KEY}",
    f"ssh-ed25519 {FAKE_KEY} ok\nextra line",
    f"ssh-ed25519 {FAKE_KEY}\n",
    f"ssh-ed25519 {FAKE_KEY}\r",
    f"ssh-ed25519 {FAKE_KEY} x\x1b[2J",
    f"ssh-ed25519 {FAKE_KEY} a\tb",
    f"ssh-ed25519 {FAKE_KEY} two words",
    f"ssh-ed25519 {FAKE_KEY} ",
    f"ssh-ed25519  {FAKE_KEY}",
    f"ssh-ed25519 {PREFIX}{'A' * 42}",
    f"ssh-ed25519 {PREFIX}{'A' * 44}",
    f"ssh-ed25519 {PREFIX}{'A' * 42}=",
    f"ssh-ed25519 AAAAB3NzaC1yc2EAAAAI{'A' * 48}",
    "ssh-ed25519 AAAA x",
    "ssh-rsa AAAAB3NzaC1yc2E ostack-agent-ro",
    f"ssh-rsa {FAKE_KEY}",
    f'command="x" ssh-ed25519 {FAKE_KEY}',
    "-----BEGIN OPENSSH PRIVATE KEY-----",
]


@pytest.mark.parametrize("value", PUBKEY_ACCEPTED)
def test_pubkey_pattern_accepts_and_playbook_agrees(value):
    assert _pubkey_matches(value) is True
    # Every key the script publishes must also pass install.yml's check.
    assert _playbook_pubkey_ok(value) is True


@pytest.mark.parametrize("value", PUBKEY_REJECTED)
def test_pubkey_pattern_rejects(value):
    assert _pubkey_matches(value) is False


def test_pubkey_pattern_is_the_strict_one():
    assert (
        "readonly PUBKEY_RE='^ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI[A-Za-z0-9+/]{43}"
        "( [A-Za-z0-9_.@-]+)?$'"
    ) in CODE


# 5. idempotency guards and deploy list


def _index(fragment):
    for i, line in enumerate(CODE):
        if fragment in line:
            return i
    raise AssertionError(fragment)


def test_user_existence_checked_before_useradd():
    assert _index('if id -u -- "$AGENT_USER"') < _index("useradd ")


def test_existence_checked_before_deploy_venv_and_key():
    deploy = _index('if agent_exists "$DEPLOY_DIR"; then')
    tars = [i for i, line in enumerate(CODE) if line.startswith("tar -C ")]
    assert len(tars) == 1 and deploy < tars[0]
    # --upgrade: symlink and previous-copy checks come before its extraction.
    upgrade_tar = _index('if ! tar -C "$REPO_DIR"')
    assert _index('if as_agent test -L "$DEPLOY_DIR"; then') < upgrade_tar
    assert _index('if agent_exists "$PREV_DEPLOY_DIR"; then') < upgrade_tar
    assert _index('if agent_exists "$VENV_DIR"; then') < _index('-m venv "$VENV_DIR"')
    assert _index('if agent_exists "$SSH_KEY"; then') < _index("ssh-keygen")
    assert 'as_agent test -e "$1" || as_agent test -L "$1"' in CODE


def test_failed_venv_setup_removed_and_fails():
    venv = _index('if ! as_agent "$PYTHON" -m venv "$VENV_DIR" ||')
    assert CODE[venv + 1] == (
        '! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "${PIP_SOURCE[@]}"'
        ' "$PIP_TARGET"; then'
    )
    assert CODE[venv + 2] == 'as_agent rm -rf -- "$VENV_DIR"'
    # --upgrade with the old deploy copy moved aside: name it.
    assert CODE[venv + 3] == 'if [ "${HAVE_PREV:-0}" -eq 1 ]; then'
    assert CODE[venv + 4].startswith("fail_previous_kept ")
    assert CODE[venv + 5] == "fi"
    assert CODE[venv + 6] == 'if [ "$INSTALL_EXTRAS" -eq 1 ]; then'
    assert CODE[venv + 7].startswith("fail 1 ")
    assert CODE[venv + 10] == "fi"
    assert CODE[venv + 11].startswith("fail 1 ")
    assert _lines_with(r"\brm\b") == [
        # remove_wheel_stage: the agent's copy of --wheelhouse
        'if as_agent rm -rf -- "$WHEEL_STAGE"; then',
        'as_agent rm -rf -- "$VENV_DIR"',
        # upgrade_deploy_copy: failed extraction, build commit write or
        # rename, temporary dir only
        'as_agent rm -rf -- "$tmp"',
        'as_agent rm -rf -- "$tmp"',
        'as_agent rm -rf -- "$tmp"',
        'as_agent rm -rf -- "$tmp"',
        # upgrade_venv: previous copy, only after pip succeeded
        'if as_agent rm -rf -- "$PREV_DEPLOY_DIR"; then',
        'rm -f -- "$tmp"',
        # stage_claude_binary: failed copy, size check or chmod
        'as_agent rm -f -- "$CLAUDE_TMP"',
        # install_claude_online: download, installer and missing CLI failures
        'as_agent rm -f -- "$tmp"',
        'as_agent rm -f -- "$tmp"',
        'as_agent rm -f -- "$tmp"',
        'as_agent rm -f -- "$tmp" || say "warning: temporary file $tmp left in place"',
        # upgrade_provider_cli_offline: no version, failed rename
        'as_agent rm -f -- "$CLAUDE_TMP"',
        'as_agent rm -f -- "$CLAUDE_TMP"',
        # setup_provider_cli (--claude-binary)
        'as_agent rm -f -- "$CLAUDE_TMP"',
        'as_agent rm -f -- "$CLAUDE_TMP" || say "warning: temporary file $CLAUDE_TMP left'
        ' in place"',
    ]


def test_existing_user_with_supplementary_group_refused():
    assert 'primary=$(id -ng -- "$AGENT_USER")' in CODE
    loop = _index('for g in $(id -nG -- "$AGENT_USER"); do')
    assert CODE[loop + 2].startswith('[ "$g" = "$primary" ] || fail 1 ')


def test_deploy_list_excludes_dev_items():
    start = _index("readonly DEPLOY_ITEMS=(")
    end = CODE.index(")", start)
    items = CODE[start + 1 : end]
    assert items == [
        "src",
        ".claude/skills",
        "runtime",
        "pyproject.toml",
        "README.md",
        "config.example.yaml",
        "access-rules.example.yaml",
    ]
    for item in items:
        assert not re.search(r"settings|tests|docs|\.git", item), item


def test_user_owned_steps_run_as_agent_with_clean_env():
    assert 'runuser -u "$AGENT_USER" -- /usr/bin/env -i \\' in CODE
    for fragment in ("-m venv", 'pip" install', "ssh-keygen", 'tar -C "$DEPLOY_DIR"'):
        line = CODE[_index(fragment)]
        assert re.match(r"(if )?!? ?as_agent ", line), line


# Paths inside the agent's home (variables derived from AGENT_HOME, loop var d).
_HOME_REF = re.compile(
    r"\$\{?(AGENT_HOME|DEPLOY_DIR|VENV_DIR|SSH_DIR|OS_CONFIG_DIR|CLOUDS_FILE|SSH_KEY|d"
    r"|LOCAL_DIR|LOCAL_BIN_DIR|CLAUDE_BIN|PREV_DEPLOY_DIR|NEW_DEPLOY_TEMPLATE"
    r"|WHEEL_STAGE|WHEEL_STAGE_TEMPLATE)\b"
)
# Root lines allowed to name the home: the home dir itself (in root-owned /home).
_ROOT_HOME_ALLOWED = {
    'HOME="$AGENT_HOME" PATH=/usr/bin LC_ALL=C "$@"',
    '[ "$home" = "$AGENT_HOME" ] || fail 1 "$AGENT_USER home is not $AGENT_HOME"',
    'useradd --create-home --home-dir "$AGENT_HOME" --user-group \\',
    'if [ -L "$AGENT_HOME" ] || [ ! -d "$AGENT_HOME" ]; then',
    'chown "$AGENT_USER": "$AGENT_HOME"',
    'chmod 0700 "$AGENT_HOME"',
    # remove_wheel_stage: a string test of the variable only (no file access).
    '[ -n "${WHEEL_STAGE:-}" ] || return 0',
}
# tmp_name_ok only compares strings (the agent's mktemp output), cli_fail
# only prints: no file access by root. write_build_commit touches the deploy
# copy only as the agent (locked by test_write_build_commit_only_as_agent in
# test_runtime_setup_build_commit.py).
_AGENT_PREFIX = re.compile(
    r"^(as_agent |agent_exists |tmp_name_ok |write_build_commit |say |fail |cli_fail "
    r"|readonly |for d in "
    r"|(pub|tmp|out|size|CLAUDE_TMP)=\$\(as_agent )"
)


def _root_home_violations(lines):
    bad = []
    for line in lines:
        if line in _ROOT_HOME_ALLOWED or not _HOME_REF.search(line):
            continue
        for seg in re.split(r"&&|\|\||;\s*then\b|;\s*do\b|\|", line):
            seg = re.sub(r"^\s*(el)?if\s+", "", seg).strip()
            seg = re.sub(r"^!\s*", "", seg)
            if seg and _HOME_REF.search(seg) and not _AGENT_PREFIX.match(seg):
                bad.append(line)
                break
    return bad


def test_no_root_command_touches_paths_inside_agent_home():
    assert _root_home_violations(CODE) == []


@pytest.mark.parametrize(
    "line",
    [
        'chown -h "$AGENT_USER": "$CLOUDS_FILE"',
        'if [ -e "$DEPLOY_DIR" ] || [ -L "$DEPLOY_DIR" ]; then',
        '[ "$(stat -c %h -- "$CLOUDS_FILE")" -eq 1 ] || fail 1 "x"',
        'mkdir -p "$d"',
        'cp -R src "$DEPLOY_DIR"',
    ],
)
def test_root_home_guard_catches_root_writes(line):
    assert _root_home_violations([line]) == [line]


# 6. execution: stops before any change


@NOT_ROOT
def test_non_root_exits_2_without_changes(tmp_path):
    result = _run([], tmp_path)
    assert result.returncode == 2
    assert "root" in result.stderr
    assert result.stdout == ""
    assert list(tmp_path.iterdir()) == []


def test_unknown_argument_not_echoed(tmp_path):
    marker = "MARKER-7f3a9c"
    result = _run([marker], tmp_path)
    assert result.returncode == 2
    assert marker not in result.stdout + result.stderr
    assert "unknown argument" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_help_exits_0(tmp_path):
    result = _run(["--help"], tmp_path)
    assert result.returncode == 0
    assert "usage:" in result.stdout
    assert list(tmp_path.iterdir()) == []


# 7. final check of /home/stack secrets


def test_final_check_overcloudrc_as_agent():
    assert "/home/stack/overcloudrc" in CODE
    assert "/home/stack/.ssh/id_rsa" in CODE
    assert 'if as_agent test -r "$p"; then' in CODE
    assert _index('runuser -u "$AGENT_USER"') < _index('if as_agent test -r "$p"; then')
    assert 'say "FAIL: $AGENT_USER can read $p"' in CODE


# 8. scrubbed: no real hosts or addresses


def test_no_ip_addresses_or_hostnames():
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", TEXT)
    assert not re.search(r"\b[a-z0-9-]+\.(com|net|org|local|lan|corp)\b", TEXT)


# 9. venv and the optional extras (fake runuser, no root, no host change)

AGENT_ENV = [
    "-u",
    "ostack-agent",
    "--",
    "/usr/bin/env",
    "-i",
    "HOME=/home/ostack-agent",
    "PATH=/usr/bin",
    "LC_ALL=C",
]
VENV_PIP = "/home/ostack-agent/venv/bin/pip"
DEPLOY = "/home/ostack-agent/ostack-agent"
PIP_DEFAULT = [VENV_PIP, "install", "--quiet", "--no-input", DEPLOY + "[osc,tui]"]
PIP_NO_EXTRAS = [VENV_PIP, "install", "--quiet", "--no-input", DEPLOY]
VENV_CREATE = ["/usr/bin/python3", "-m", "venv", "/home/ostack-agent/venv"]
RM_VENV = ["rm", "-rf", "--", "/home/ostack-agent/venv"]
MANUAL_HINT = f"/home/ostack-agent/venv/bin/pip install '{DEPLOY}[osc,tui]'"

# Fake runuser: records its argv (fields split by \x1f, one call per line)
# and answers like the host would. Every other script line is the real one.
FAKE_RUNUSER = r"""
runuser() {
    printf '%s\037' "$@" >>"$FAKE_LOG"
    printf '\n' >>"$FAKE_LOG"
    shift 8
    case "$1" in
        test) [ "$FAKE_VENV_EXISTS" = 1 ] ;;
        /usr/bin/python3) return 0 ;;
        */bin/pip) return "$FAKE_PIP_RC" ;;
        */bin/python)
            echo "fake-check-noise"
            echo "fake-check-err" >&2
            return "$FAKE_PYTHON_RC"
            ;;
        *) return 0 ;;
    esac
}
"""


def _raw_function(name):
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"{name}() {{")
    end = lines.index("}", start)
    return "\n".join(lines[start : end + 1])


_EXTRAS_CHECK_RE = re.compile(r"^readonly EXTRAS_CHECK_PY='([^'\n]*)'$", re.MULTILINE)


def _extras_check_line():
    raw = SCRIPT.read_text(encoding="utf-8")
    matches = _EXTRAS_CHECK_RE.findall(raw)
    assert len(matches) == 1
    return _EXTRAS_CHECK_RE.search(raw).group(0)


EXTRAS_CHECK_PY = _EXTRAS_CHECK_RE.search(SCRIPT.read_text(encoding="utf-8")).group(1)


def _venv_probe():
    raw = SCRIPT.read_text(encoding="utf-8")
    constants = re.findall(r"^readonly [A-Z_]+=[^(\n]*$", raw, flags=re.MULTILINE)
    constants.append(_extras_check_line())
    functions = [
        _raw_function(name)
        for name in ("say", "fail", "usage", "as_agent", "agent_exists", "parse_args", "setup_venv")
    ]
    return "\n".join(
        ["set -euo pipefail", *constants, *functions, FAKE_RUNUSER, 'parse_args "$@"', "setup_venv"]
    )


def _run_venv(args, tmp_path, venv_exists=False, pip_rc=0, python_rc=1):
    log = tmp_path / "runuser.log"
    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "FAKE_VENV_EXISTS": "1" if venv_exists else "0",
        "FAKE_PIP_RC": str(pip_rc),
        "FAKE_PYTHON_RC": str(python_rc),
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-c", _venv_probe(), "probe", *args],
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
            argv = line.split("\x1f")[:-1]
            assert argv[:8] == AGENT_ENV, argv
            calls.append(argv[8:])
    return result, calls


def _pip_calls(calls):
    return [c for c in calls if c and c[0] == VENV_PIP]


def test_default_installs_both_extras_in_one_pip_command(tmp_path):
    result, calls = _run_venv([], tmp_path)
    assert result.returncode == 0, result.stderr
    assert _pip_calls(calls) == [PIP_DEFAULT]
    assert calls.index(VENV_CREATE) < calls.index(PIP_DEFAULT)
    assert RM_VENV not in calls
    assert "[osc,tui] extras installed" in result.stdout
    assert result.stderr == ""


def test_no_extras_installs_package_alone(tmp_path):
    result, calls = _run_venv(["--no-extras"], tmp_path)
    assert result.returncode == 0, result.stderr
    assert _pip_calls(calls) == [PIP_NO_EXTRAS]
    assert "extras skipped (--no-extras)" in result.stdout
    assert f"as ostack-agent: {MANUAL_HINT}" in result.stdout


def test_pip_failure_removes_venv_and_suggests_no_extras(tmp_path):
    result, calls = _run_venv([], tmp_path, pip_rc=1)
    assert result.returncode == 1
    assert calls[-2:] == [PIP_DEFAULT, RM_VENV]
    assert "partial venv removed" in result.stderr
    assert "Rerun with --no-extras" in result.stderr
    assert "openstack_cli in config.yaml" in result.stderr
    assert "venv created" not in result.stdout


def test_pip_failure_with_no_extras_removes_venv(tmp_path):
    result, calls = _run_venv(["--no-extras"], tmp_path, pip_rc=1)
    assert result.returncode == 1
    assert calls[-2:] == [PIP_NO_EXTRAS, RM_VENV]
    assert "partial venv removed, rerun to retry" in result.stderr
    assert "--no-extras" not in result.stderr


VENV_PYTHON = "/home/ostack-agent/venv/bin/python"
EXTRAS_CHECK = [VENV_PYTHON, "-I", "-c", EXTRAS_CHECK_PY]
VENV_EXISTS_LINE = "venv /home/ostack-agent/venv exists; skipped (not modified)"
EXTRAS_HINT_LINE = f"to add the extras, as ostack-agent: {MANUAL_HINT}"


@pytest.mark.parametrize("args", [[], ["--no-extras"]])
@pytest.mark.parametrize("python_rc", [1, 2, 126, 127])
def test_existing_venv_missing_extras_prints_old_hint(tmp_path, args, python_rc):
    # Fail closed: any non-zero exit of the check (missing extra, python
    # absent or not executable) prints the old hint, byte-identical.
    result, calls = _run_venv(args, tmp_path, venv_exists=True, python_rc=python_rc)
    assert result.returncode == 0, result.stderr
    assert calls == [["test", "-e", "/home/ostack-agent/venv"], EXTRAS_CHECK]
    assert result.stdout.splitlines() == [VENV_EXISTS_LINE, EXTRAS_HINT_LINE]
    # The check's own stdout/stderr are discarded.
    assert "fake-check" not in result.stdout + result.stderr
    assert result.stderr == ""


@pytest.mark.parametrize("args", [[], ["--no-extras"]])
def test_existing_venv_with_extras_prints_no_hint(tmp_path, args):
    result, calls = _run_venv(args, tmp_path, venv_exists=True, python_rc=0)
    assert result.returncode == 0, result.stderr
    # Not modified: no pip, no new venv, no removal; only the check.
    assert calls == [["test", "-e", "/home/ostack-agent/venv"], EXTRAS_CHECK]
    assert _pip_calls(calls) == []
    assert VENV_CREATE not in calls and RM_VENV not in calls
    assert result.stdout.splitlines() == [
        VENV_EXISTS_LINE,
        "extras [osc,tui] already installed",
    ]
    assert "pip install" not in result.stdout
    assert "fake-check" not in result.stdout + result.stderr
    assert result.stderr == ""


@pytest.mark.parametrize("args", [[], ["--no-extras"]])
@pytest.mark.parametrize("python_rc", [0, 1])
def test_new_venv_never_runs_extras_check(tmp_path, args, python_rc):
    result, calls = _run_venv(args, tmp_path, python_rc=python_rc)
    assert result.returncode == 0, result.stderr
    assert EXTRAS_CHECK not in calls
    assert not [c for c in calls if c and c[0] == VENV_PYTHON]
    if args:
        assert result.stdout.splitlines() == [
            "venv created in /home/ostack-agent/venv with ostack-agent installed;"
            " extras skipped (--no-extras)",
            f"to add them later, as ostack-agent: {MANUAL_HINT}",
        ]
    else:
        assert result.stdout.splitlines() == [
            "venv created in /home/ostack-agent/venv with ostack-agent and the"
            " [osc,tui] extras installed",
        ]


def test_extras_check_is_one_fixed_command():
    assert _lines_with("EXTRAS_CHECK_PY") == [
        _extras_check_line(),
        'if as_agent "$VENV_DIR/bin/python" -I -c "$EXTRAS_CHECK_PY" >/dev/null 2>&1; then',
    ]
    # Stdlib importlib.metadata only: no import of the checked packages, no
    # process, socket, file write, eval or input from argv/env/stdin.
    assert "from importlib import metadata" in EXTRAS_CHECK_PY
    for word in (
        "__import__",
        "import_module",
        "subprocess",
        "socket",
        "urllib",
        "open(",
        "os.",
        "argv",
        "environ",
        "stdin",
        "input(",
        "eval(",
        "exec(",
        "$",
        "`",
        "\\",
    ):
        assert word not in EXTRAS_CHECK_PY, word
    imports = re.findall(r"(?:^|; )((?:from \S+ )?import [^;]+)", EXTRAS_CHECK_PY)
    assert imports == ["import re, sys", "from importlib import metadata"]


def _extras_check_names():
    match = re.search(r"for x in \(([^)]*)\)", EXTRAS_CHECK_PY)
    assert match
    return re.findall(r'"([^"]+)"', match.group(1))


def _requirement_name(item):
    match = re.match(r"[A-Za-z0-9][A-Za-z0-9._\-]*", item)
    assert match, item
    return match.group(0)


def test_extras_check_list_matches_pyproject():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    block = text[text.index("[project.optional-dependencies]") :]
    block = block[: block.index("\n[", 1)]
    expected = []
    for extra in ("osc", "tui"):
        body = re.search(rf"^{extra} = \[\n(.*?)^\]", block, flags=re.MULTILINE | re.DOTALL)
        assert body, extra
        items = re.findall(r'^\s*"([^"]+)",$', body.group(1), flags=re.MULTILINE)
        assert items, extra
        expected += [_requirement_name(item) for item in items]
    assert _extras_check_names() == expected


def _run_check(prefix, cwd):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-c", prefix + EXTRAS_CHECK_PY],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
        cwd=str(cwd),
    )


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def test_extras_check_real_run_matches_availability(tmp_path):
    from importlib import metadata

    have = {_norm(d.metadata["Name"] or "") for d in metadata.distributions()}
    expected = {_norm(n) for n in _extras_check_names()} <= have
    result = _run_check("", tmp_path)
    assert (result.returncode == 0) == expected, result.stderr
    assert result.returncode in (0, 1), result.stderr
    assert result.stdout == ""
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("missing", [None, "python-heatclient", "prompt_toolkit"])
def test_extras_check_real_run_on_fake_distributions(tmp_path, missing):
    # Fake dist-info directories (Name spelled like real wheels) on a path
    # put first: exit 0 only when every distribution is present.
    if missing is not None:
        from importlib import metadata

        have = {_norm(d.metadata["Name"] or "") for d in metadata.distributions()}
        if _norm(missing) in have:
            pytest.skip(f"{missing} is installed in this interpreter")
    site = tmp_path / "site"
    for name in _extras_check_names():
        if name == missing:
            continue
        info = site / f"{name.replace('-', '_')}-99.0.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: {name}\nVersion: 99.0\n", encoding="utf-8"
        )
    prefix = f"import sys; sys.path[:0] = [{str(site)!r}]; "
    result = _run_check(prefix, tmp_path)
    if missing is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
    assert result.stdout == ""
    assert "Traceback" not in result.stderr


def test_pip_extras_constant_and_target():
    assert "readonly PIP_EXTRAS='[osc,tui]'" in CODE
    assert 'readonly PIP_TARGET="${DEPLOY_DIR}${PIP_EXTRAS}"' in CODE
    assert 'readonly PIP_TARGET="$DEPLOY_DIR"' in CODE
    assert _lines_with(r'pip" install') == [
        # PIP_SOURCE: empty, or --no-index --find-links <copy> with --wheelhouse.
        '! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "${PIP_SOURCE[@]}"'
        ' "$PIP_TARGET"; then',
        # upgrade_venv (--upgrade only)
        'elif ! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "${PIP_SOURCE[@]}"'
        ' --upgrade "$PIP_TARGET" ||',
        '! as_agent "$VENV_DIR/bin/pip" install --quiet --no-input "${PIP_SOURCE[@]}"'
        ' --force-reinstall --no-deps "$DEPLOY_DIR"; then',
    ]


def test_header_documents_extras_and_option():
    header = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)
    text = " ".join(" ".join(header).replace("#", " ").split())
    for phrase in ("[osc]", "[tui]", "--no-extras", "existing venv is never changed"):
        assert phrase in text, phrase


def test_root_check_after_argument_parsing():
    assert _index('parse_args "$@"') < _index('if [ "$(id -u)" -ne 0 ]; then')


def test_help_mentions_no_extras(tmp_path):
    result = _run(["--help"], tmp_path)
    assert result.returncode == 0
    assert result.stdout.splitlines()[:2] == [
        "usage: setup-runtime-user.sh [--no-extras] [--claude-binary PATH |",
        "                             --claude-version stable|latest|X.Y.Z] [-h|--help]",
    ]
    assert "--no-extras  install the package without the [osc,tui] extras" in result.stdout
    assert result.stderr == ""


def test_help_after_no_extras_exits_0(tmp_path):
    result = _run(["--no-extras", "--help"], tmp_path)
    assert result.returncode == 0
    assert "usage:" in result.stdout


def test_no_extras_twice_rejected(tmp_path):
    result = _run(["--no-extras", "--no-extras"], tmp_path)
    assert result.returncode == 2
    assert result.stderr == "setup-runtime-user: --no-extras given more than once\n"
    assert result.stdout == ""
    assert list(tmp_path.iterdir()) == []


def test_unknown_argument_after_no_extras_not_echoed(tmp_path):
    marker = "MARKER-2b81e4"
    result = _run(["--no-extras", marker], tmp_path)
    assert result.returncode == 2
    assert marker not in result.stdout + result.stderr
    assert "unknown argument" in result.stderr
    assert list(tmp_path.iterdir()) == []


@NOT_ROOT
def test_no_extras_non_root_exits_2_without_changes(tmp_path):
    result = _run(["--no-extras"], tmp_path)
    assert result.returncode == 2
    assert "must be run as root" in result.stderr
    assert result.stdout == ""
    assert list(tmp_path.iterdir()) == []


# 10. public key copy for install.yml (fake runuser and root commands, no root,
# no host change). The test replaces only the PUB_DIR constant of its probe
# with a directory under tmp_path; the script itself has no way to change it.

PUB_DIR = "/var/lib/ostack-agent"
PUB_FILE = PUB_DIR + "/ostack-ro.pub"
SSH_PUB = "/home/ostack-agent/.ssh/id_ed25519_ostack_ro.pub"
READ_PUB = ["runuser", "head", "-c", "1024", "--", SSH_PUB]
ROOT_WRITES = ("install", "mktemp", "chown", "chmod", "mv")

# Every fake appends "<name>\x1f<argv...>\x1f\n" to FAKE_LOG. runuser answers
# for the agent's .pub (FAKE_PUB_KIND: file, link or missing; content
# FAKE_PUB); stat reports FAKE_DIR_UID as the owner of PUB_DIR and root as
# the owner of the copy; the other root commands act on the tmp_path tree
# (chown only records, the test does not run as root).
FAKE_PUB_COMMANDS = r"""
_log() {
    printf '%s\037' "$@" >>"$FAKE_LOG"
    printf '\n' >>"$FAKE_LOG"
}
runuser() {
    shift 8
    _log runuser "$@"
    case "$1 $2" in
        "test -f") [ "$FAKE_PUB_KIND" = file ] ;;
        "test -L") [ "$FAKE_PUB_KIND" = link ] ;;
        "head -c") printf '%s\n' "$FAKE_PUB" ;;
        *) return 1 ;;
    esac
}
stat() {
    _log stat "$@"
    case "$2" in
        %u) printf '%s\n' "$FAKE_DIR_UID" ;;
        %u:%g:%a) printf '0:0:%s\n' "$(command stat -c %a -- "$4")" ;;
        *) return 1 ;;
    esac
}
install() {
    _log install "$@"
    command mkdir -p -- "${@: -1}"
    command chmod 0755 -- "${@: -1}"
}
mktemp() {
    _log mktemp "$@"
    command mktemp "$@"
}
chown() {
    _log chown "$@"
}
chmod() {
    _log chmod "$@"
    command chmod "$@"
}
mv() {
    _log mv "$@"
    [ "$FAKE_MV_RC" = 0 ] || return "$FAKE_MV_RC"
    command mv "$@"
}
"""


def _publish_probe(pub_dir):
    raw = SCRIPT.read_text(encoding="utf-8")
    # Scalar constants (PUBKEY_RE included), not the arrays.
    constants = re.findall(r"^readonly [A-Z_]+=(?!\().*$", raw, flags=re.MULTILINE)
    fixed = f"readonly PUB_DIR={PUB_DIR}"
    assert constants.count(fixed) == 1
    constants = [f"readonly PUB_DIR={pub_dir}" if c == fixed else c for c in constants]
    functions = [_raw_function(name) for name in ("say", "fail", "as_agent", "publish_pubkey")]
    return "\n".join(
        [
            "set -euo pipefail",
            "umask 077",
            *constants,
            *functions,
            FAKE_PUB_COMMANDS,
            "publish_pubkey",
        ]
    )


def _run_publish(tmp_path, pub=FAKE_PUB, kind="file", dir_uid="0", mv_rc=0):
    pub_dir = tmp_path / "var-lib-ostack-agent"
    log = tmp_path / "calls.log"
    if log.exists():
        log.unlink()
    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "FAKE_PUB": pub,
        "FAKE_PUB_KIND": kind,
        "FAKE_DIR_UID": dir_uid,
        "FAKE_MV_RC": str(mv_rc),
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-c", _publish_probe(str(pub_dir)), "probe"],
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
    return result, calls, pub_dir


def _root_writes(calls):
    return [c for c in calls if c[0] in ROOT_WRITES]


def test_publish_new_key_reads_as_agent_validates_then_writes(tmp_path):
    result, calls, pub_dir = _run_publish(tmp_path)
    assert result.returncode == 0, result.stderr
    target = pub_dir / "ostack-ro.pub"
    # Read as the agent first, then every root write.
    assert calls[:3] == [
        ["runuser", "test", "-f", SSH_PUB],
        ["runuser", "test", "-L", SSH_PUB],
        READ_PUB,
    ]
    assert all(c[0] != "runuser" for c in calls[3:])
    writes = _root_writes(calls)
    tmp = writes[2][-1]
    assert writes == [
        ["install", "-d", "-o", "root", "-g", "root", "-m", "0755", "--", str(pub_dir)],
        ["mktemp", "--", f"{pub_dir}/.ostack-ro.pub.XXXXXX"],
        ["chown", "root:root", "--", tmp],
        ["chmod", "0644", "--", tmp],
        ["mv", "-f", "-T", "--", tmp, str(target)],
    ]
    assert tmp.startswith(f"{pub_dir}/.ostack-ro.pub.")
    assert target.read_text(encoding="utf-8") == FAKE_PUB + "\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert stat.S_IMODE(pub_dir.stat().st_mode) == 0o755
    assert sorted(p.name for p in pub_dir.iterdir()) == ["ostack-ro.pub"]
    lines = result.stdout.splitlines()
    assert lines[:2] == ["public key for ostack-ro authorized_keys on the nodes:", FAKE_PUB]
    assert lines[2] == f"public key copy written: {target} (root:root 0644, for install.yml)"
    assert result.stderr == ""


def test_publish_twice_is_unchanged_without_second_write(tmp_path):
    first, _, pub_dir = _run_publish(tmp_path)
    assert first.returncode == 0, first.stderr
    result, calls, _ = _run_publish(tmp_path)
    assert result.returncode == 0, result.stderr
    target = pub_dir / "ostack-ro.pub"
    assert result.stdout.splitlines()[-1] == f"public key copy {target} unchanged"
    names = [c[0] for c in _root_writes(calls)]
    assert names == ["install"]
    assert target.read_text(encoding="utf-8") == FAKE_PUB + "\n"


def test_publish_other_key_is_updated_atomically(tmp_path):
    _run_publish(tmp_path)
    other = f"ssh-ed25519 {_fake_blob(3)} ostack-agent-ro"
    result, calls, pub_dir = _run_publish(tmp_path, pub=other)
    assert result.returncode == 0, result.stderr
    target = pub_dir / "ostack-ro.pub"
    assert [c[0] for c in _root_writes(calls)] == ["install", "mktemp", "chown", "chmod", "mv"]
    assert _root_writes(calls)[-1][:4] == ["mv", "-f", "-T", "--"]
    assert result.stdout.splitlines()[-1].startswith(f"public key copy updated: {target} ")
    assert target.read_text(encoding="utf-8") == other + "\n"
    assert sorted(p.name for p in pub_dir.iterdir()) == ["ostack-ro.pub"]


@pytest.mark.parametrize(
    "content",
    [FAKE_PUB, FAKE_PUB + "\n\n", "\n" + FAKE_PUB + "\n", FAKE_PUB + " \n"],
)
def test_publish_rewrites_copy_that_is_not_exactly_the_key(tmp_path, content):
    pub_dir = tmp_path / "var-lib-ostack-agent"
    pub_dir.mkdir(mode=0o755)
    target = pub_dir / "ostack-ro.pub"
    target.write_text(content, encoding="utf-8")
    target.chmod(0o644)
    result, calls, _ = _run_publish(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "public key copy updated" in result.stdout
    assert target.read_text(encoding="utf-8") == FAKE_PUB + "\n"


def test_publish_rewrites_copy_with_wrong_mode(tmp_path):
    _run_publish(tmp_path)
    target = tmp_path / "var-lib-ostack-agent" / "ostack-ro.pub"
    target.chmod(0o600)
    result, calls, _ = _run_publish(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "public key copy updated" in result.stdout
    assert stat.S_IMODE(target.stat().st_mode) == 0o644


# The .pub is read with $(...), which drops trailing newlines like the one
# every real .pub file ends with; those values are not "invalid files".
@pytest.mark.parametrize("pub", [v for v in PUBKEY_REJECTED if not v.endswith("\n")])
def test_publish_invalid_key_stops_without_writing(tmp_path, pub):
    result, calls, pub_dir = _run_publish(tmp_path, pub=pub)
    assert result.returncode == 1
    assert _root_writes(calls) == []
    assert not pub_dir.exists()
    assert result.stdout == ""
    assert result.stderr == (
        "setup-runtime-user: /home/ostack-agent/.ssh/id_ed25519_ostack_ro.pub is not a plain"
        " ssh-ed25519 public key; not printed, not published\n"
    )


def test_publish_invalid_key_keeps_existing_copy(tmp_path):
    _run_publish(tmp_path)
    target = tmp_path / "var-lib-ostack-agent" / "ostack-ro.pub"
    result, calls, _ = _run_publish(tmp_path, pub=f"ssh-rsa {FAKE_KEY}")
    assert result.returncode == 1
    assert _root_writes(calls) == []
    assert target.read_text(encoding="utf-8") == FAKE_PUB + "\n"


@pytest.mark.parametrize("kind", ["missing", "link"])
def test_publish_missing_or_symlinked_pub_writes_nothing(tmp_path, kind):
    result, calls, pub_dir = _run_publish(tmp_path, kind=kind)
    assert result.returncode == 0, result.stderr
    assert READ_PUB not in calls
    assert _root_writes(calls) == []
    assert not pub_dir.exists()
    assert "not printed" in result.stdout
    assert FAKE_KEY not in result.stdout


def _prepare_bad_dir(tmp_path, kind):
    pub_dir = tmp_path / "var-lib-ostack-agent"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    if kind == "symlink":
        pub_dir.symlink_to(elsewhere)
    elif kind == "file":
        pub_dir.write_text("x", encoding="utf-8")
    elif kind == "dangling":
        pub_dir.symlink_to(tmp_path / "absent")
    return elsewhere


@pytest.mark.parametrize("kind", ["symlink", "dangling", "file"])
def test_publish_refuses_bad_pub_dir(tmp_path, kind):
    elsewhere = _prepare_bad_dir(tmp_path, kind)
    result, calls, _ = _run_publish(tmp_path)
    assert result.returncode == 1
    assert _root_writes(calls) == []
    assert list(elsewhere.iterdir()) == []
    assert not (tmp_path / "absent").exists()
    assert "remove it first" in result.stderr


def test_publish_refuses_pub_dir_not_owned_by_root(tmp_path):
    pub_dir = tmp_path / "var-lib-ostack-agent"
    pub_dir.mkdir(mode=0o700)
    result, calls, _ = _run_publish(tmp_path, dir_uid="1000")
    assert result.returncode == 1
    assert _root_writes(calls) == []
    assert ["stat", "-c", "%u", "--", str(pub_dir)] in calls
    assert list(pub_dir.iterdir()) == []
    assert stat.S_IMODE(pub_dir.stat().st_mode) == 0o700
    assert "not owned by root" in result.stderr


@pytest.mark.parametrize("kind", ["symlink", "dangling", "directory", "fifo"])
def test_publish_refuses_non_regular_target(tmp_path, kind):
    pub_dir = tmp_path / "var-lib-ostack-agent"
    pub_dir.mkdir(mode=0o755)
    target = pub_dir / "ostack-ro.pub"
    other = tmp_path / "other.pub"
    other.write_text("keep\n", encoding="utf-8")
    if kind == "symlink":
        target.symlink_to(other)
    elif kind == "dangling":
        target.symlink_to(tmp_path / "absent")
    elif kind == "directory":
        target.mkdir()
    else:
        os.mkfifo(str(target))
    result, calls, _ = _run_publish(tmp_path)
    assert result.returncode == 1
    assert _root_writes(calls) == []
    assert other.read_text(encoding="utf-8") == "keep\n"
    assert not (tmp_path / "absent").exists()
    assert sorted(p.name for p in pub_dir.iterdir()) == ["ostack-ro.pub"]
    assert "is not a regular file; remove it first" in result.stderr


def test_publish_failed_move_removes_temp_file(tmp_path):
    result, calls, pub_dir = _run_publish(tmp_path, mv_rc=1)
    assert result.returncode == 1
    assert [c[0] for c in _root_writes(calls)] == ["install", "mktemp", "chown", "chmod", "mv"]
    assert list(pub_dir.iterdir()) == []
    assert "temporary file removed" in result.stderr
    assert "public key copy written" not in result.stdout


def test_publish_paths_are_fixed_constants():
    assert f"readonly PUB_DIR={PUB_DIR}" in CODE
    assert 'readonly PUB_FILE="$PUB_DIR/ostack-ro.pub"' in CODE
    # Assigned once, never from the environment or an argument.
    assert len(_lines_with(r"\bPUB_DIR=")) == 1
    assert len(_lines_with(r"\bPUB_FILE=")) == 1
    assert not re.search(r"\$\{PUB_(DIR|FILE):?[-=+?]", TEXT)
    assert "export PUB" not in TEXT
    # The only write to the copy is the final atomic move.
    assert _lines_with(r'>\s*"?\$PUB_(FILE|DIR)\b') == []
    writes = _lines_with(r"\b(mv|cp|tee|dd|ln|install|rm)\b.*\$PUB_FILE")
    assert writes == ['mv -f -T -- "$tmp" "$PUB_FILE"; }; then']


def test_publish_runs_after_ssh_key_and_before_final_check():
    calls = [i for i, line in enumerate(CODE) if line == "publish_pubkey"]
    assert len(calls) == 1
    assert _index("ssh-keygen") < calls[0] < _index('if as_agent test -r "$p"; then')
    assert _index('parse_args "$@"') < calls[0]


def test_install_vars_default_is_the_published_copy():
    assert _install_vars()["ostack_agent_pubkey_file"] == PUB_FILE


def test_header_and_help_document_the_copy(tmp_path):
    header = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)
    text = " ".join(" ".join(header).replace("#", " ").split())
    for phrase in (
        "/var/lib/ostack-agent/ostack-ro.pub",
        "root:root 0755",
        "root:root 0644",
        "read as the agent",
        "node-wrapper/install.yml",
    ):
        assert phrase in text, phrase
    result = _run(["--help"], tmp_path)
    assert result.returncode == 0
    assert f"The agent public key is copied to {PUB_FILE} (root:root 0644)," in result.stdout
    assert "the default ostack_agent_pubkey_file of node-wrapper/install.yml." in result.stdout


# 11. provider CLI (Claude CLI) at ~/.local/bin/claude, offline install with
# --claude-binary. The fake runuser records the agent's argv, then runs it for
# real with /home/ostack-agent mapped to a directory under tmp_path (and the
# output mapped back), so every file in the "home" is written by a command
# that went through runuser ... env -i. No root, no network.

AGENT_BIN_DIR = "/home/ostack-agent/.local/bin"
CLAUDE_BIN = AGENT_BIN_DIR + "/claude"
LOCAL_DIR = "/home/ostack-agent/.local"
FAKE_CLI = "#!/bin/sh\nprintf '%s\\n' '{out}'\nexit {rc}\n"
# Only the CLI just installed is run: new session (no controlling terminal).
VERSION_CALL = [
    "/usr/bin/setsid",
    "-w",
    "/usr/bin/timeout",
    "-k",
    "5",
    "30",
    CLAUDE_BIN,
    "--version",
]
EXISTING_LINES = [
    f"provider CLI {CLAUDE_BIN} exists; skipped (not overwritten)",
    "provider CLI: installed (version not checked; an existing CLI is never run)",
]
SUDO_ENV = {"SUDO_UID": str(os.getuid())}

# The network is never used: any agent argv that contains /usr/bin/curl is
# answered by fake_curl, which logs the URL and output path and (for a real
# output file) writes FAKE_BODY, the fake installer. FAKE_CURL: ok, offline
# (connectivity check fails), fetch-fail (download fails), too-big (the
# download is 1 MiB + 1 byte, as when the server sends no Content-Length).
FAKE_AGENT = r"""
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
        [ "${FAKE_CURL:-ok}" != offline ]
        return
    fi
    [ "${FAKE_CURL:-ok}" != fetch-fail ] || return 22
    printf '%s' "$FAKE_BODY" >"$out"
    if [ "${FAKE_CURL:-ok}" = too-big ]; then
        truncate -s 1048577 -- "$out"
    fi
}
runuser() {
    printf '%s\037' "$@" >>"$FAKE_LOG"
    printf '\n' >>"$FAKE_LOG"
    shift 8
    if [ "$1" = "${FAKE_FAIL:-}" ]; then
        return 1
    fi
    if [ "$1" = ln ] && [ -n "${FAKE_RACE:-}" ]; then
        printf 'theirs\n' >"$FAKE_HOME/.local/bin/claude"
    fi
    local a=() x
    for x in "$@"; do
        a+=("${x//\/home\/ostack-agent/$FAKE_HOME}")
    done
    for x in "${a[@]}"; do
        if [ "$x" = /usr/bin/curl ]; then
            fake_curl "${a[@]}"
            return
        fi
    done
    "${a[@]}" | sed -e "s|$FAKE_HOME|/home/ostack-agent|g"
}
"""


INSTALLER_URL = "https://claude.ai/install.sh"
# Fake official installer (written by fake_curl): logs how it was run, then
# (FAKE_INSTALLER ok) lays out the CLI like the real one, a symlink in
# ~/.local/bin to a version file, and prints noise that must never be shown.
FAKE_INSTALLER = r"""#!/bin/bash
{
    printf 'path=%s\n' "$0"
    printf 'args=%s\n' "$*"
    printf 'stdin=%s\n' "$(readlink /proc/self/fd/0)"
} >>"$FAKE_INSTALLER_LOG"
case "$FAKE_INSTALLER" in
    fail) exit 3 ;;
    noop) exit 0 ;;
esac
d="$FAKE_HOME/.local/share/claude/versions"
mkdir -p "$d"
printf '#!/bin/sh\nprintf "%%s\\n" "2.1.5 (Claude Code)"\n' >"$d/2.1.5"
chmod 0755 "$d/2.1.5"
ln -s "$d/2.1.5" "$FAKE_HOME/.local/bin/claude"
echo "installer-noise SECRET-TOKEN"
echo "installer-noise-stderr" >&2
"""


def _cli_probe(hook=""):
    raw = SCRIPT.read_text(encoding="utf-8")
    constants = re.findall(r"^readonly [A-Z_]+=(?!\().*$", raw, flags=re.MULTILINE)
    names = (
        "say",
        "fail",
        "usage",
        "as_agent",
        "agent_exists",
        "tmp_name_ok",
        "cli_fail",
        "parse_args",
        "check_claude_version",
        "check_claude_binary",
        "read_claude_version",
        "report_claude_version",
        "copy_claude_binary",
        "stage_claude_binary",
        "agent_fetch_installer",
        "install_claude_online",
        "prepare_local_dirs",
        "setup_provider_cli",
    )
    return "\n".join(
        [
            "set -euo pipefail",
            "umask 077",
            *constants,
            *[_raw_function(name) for name in names],
            FAKE_AGENT,
            'parse_args "$@"',
            "check_claude_version",
            "check_claude_binary",
            hook,
            "setup_provider_cli",
        ]
    )


def _fake_cli(path, out="2.1.3 (Claude Code)", rc=0, mode=0o755):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(FAKE_CLI.format(out=out, rc=rc), encoding="utf-8")
    path.chmod(mode)
    return path


def _run_cli(tmp_path, args, fail="", hook="", race=False, curl="ok", body=None, installer="ok"):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    log = tmp_path / "agent.log"
    for name in ("agent.log", "curl.log", "installer.log"):
        if (tmp_path / name).exists():
            (tmp_path / name).unlink()
    env = {
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "FAKE_HOME": str(home),
        "FAKE_FAIL": fail,
        "FAKE_RACE": "1" if race else "",
        "FAKE_CURL": curl,
        "FAKE_CURL_LOG": str(tmp_path / "curl.log"),
        "FAKE_BODY": FAKE_INSTALLER if body is None else body,
        "FAKE_INSTALLER": installer,
        "FAKE_INSTALLER_LOG": str(tmp_path / "installer.log"),
        **SUDO_ENV,
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-c", _cli_probe(hook), "probe", *args],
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
            argv = line.split("\x1f")[:-1]
            assert argv[:8] == AGENT_ENV, argv
            calls.append(argv[8:])
    return result, calls, home


def _names(calls):
    return [c[0] if c[0] != "test" else " ".join(c[:2]) for c in calls]


def _home_files(home):
    return sorted(str(p.relative_to(home)) for p in home.rglob("*"))


def test_cli_offline_install_root_reads_agent_writes_chmod_then_link(tmp_path):
    src = _fake_cli(tmp_path / "media" / "claude")
    result, calls, home = _run_cli(tmp_path, ["--claude-binary", str(src)])
    assert result.returncode == 0, result.stderr
    writes = [c for c in calls if c[0] in ("mkdir", "mktemp", "tee", "stat", "chmod", "ln", "rm")]
    tmp = writes[3][-1]
    assert re.fullmatch(re.escape(AGENT_BIN_DIR) + r"/\.claude\.[A-Za-z0-9]{6}", tmp)
    assert writes == [
        ["mkdir", "-m", "0700", "--", LOCAL_DIR],
        ["mkdir", "-m", "0700", "--", AGENT_BIN_DIR],
        ["mktemp", "--", AGENT_BIN_DIR + "/.claude.XXXXXX"],
        ["tee", "--", tmp],
        ["stat", "-c", "%s", "--", tmp],
        ["chmod", "0755", "--", tmp],
        ["ln", "-T", "--", tmp, CLAUDE_BIN],
        ["rm", "-f", "--", tmp],
    ]
    # Existence and symlink checks come first, the version is read last.
    assert calls[0] == ["test", "-e", CLAUDE_BIN]
    assert calls.index(["test", "-L", LOCAL_DIR]) < calls.index(writes[0])
    assert calls.index(["test", "-L", AGENT_BIN_DIR]) < calls.index(writes[0])
    assert calls[-1] == VERSION_CALL
    target = home / ".local" / "bin" / "claude"
    # Root read the source and streamed it; the agent's copy is identical.
    assert target.read_bytes() == src.read_bytes()
    assert stat.S_IMODE(target.stat().st_mode) == 0o755
    assert stat.S_IMODE((home / ".local").stat().st_mode) == 0o700
    assert stat.S_IMODE((home / ".local" / "bin").stat().st_mode) == 0o700
    assert _home_files(home) == [".local", ".local/bin", ".local/bin/claude"]
    assert result.stdout.splitlines() == [
        f"provider CLI installed: {CLAUDE_BIN} (from --claude-binary)",
        "provider CLI: installed (version 2.1.3)",
    ]
    assert str(src) not in result.stdout + result.stderr
    assert result.stderr == ""


def test_cli_rerun_is_skipped_without_writes(tmp_path):
    src = _fake_cli(tmp_path / "media" / "claude")
    first, _, home = _run_cli(tmp_path, ["--claude-binary", str(src)])
    assert first.returncode == 0, first.stderr
    target = home / ".local" / "bin" / "claude"
    before = target.read_bytes()
    _fake_cli(src, out="9.9.9")
    for args in ([], ["--claude-binary", str(src)]):
        result, calls, _ = _run_cli(tmp_path, args)
        assert result.returncode == 0, result.stderr
        # The existing (agent-controlled) CLI is never executed.
        assert calls == [["test", "-e", CLAUDE_BIN]]
        assert result.stdout.splitlines() == EXISTING_LINES
        assert target.read_bytes() == before
        assert _home_files(home) == [".local", ".local/bin", ".local/bin/claude"]


def test_cli_existing_symlink_from_installer_is_kept(tmp_path):
    home = tmp_path / "home"
    real = _fake_cli(home / ".local" / "share" / "claude" / "versions" / "2.0.0", out="2.0.0")
    (home / ".local" / "bin").mkdir(parents=True)
    (home / ".local" / "bin" / "claude").symlink_to(real)
    src = _fake_cli(tmp_path / "media" / "claude")
    result, calls, _ = _run_cli(tmp_path, ["--claude-binary", str(src)])
    assert result.returncode == 0, result.stderr
    assert calls == [["test", "-e", CLAUDE_BIN]]
    assert (home / ".local" / "bin" / "claude").is_symlink()
    assert result.stdout.splitlines() == EXISTING_LINES
    assert "2.0.0" not in result.stdout


def test_cli_missing_without_option_installs_online(tmp_path):
    result, calls, home = _run_cli(tmp_path, [])
    assert result.returncode == 0, result.stderr
    assert _curl_log(tmp_path)[0] == f"{INSTALLER_URL} /dev/null"
    assert (home / ".local" / "bin" / "claude").is_symlink()


@pytest.mark.parametrize(
    ("out", "rc", "shown"),
    [
        ("2.1.3 (Claude Code)", 0, "2.1.3"),
        ("2.1.3", 0, "2.1.3"),
        ("10.20.300 (Claude Code)", 0, "10.20.300"),
        ("v2.1.3", 0, None),
        ("2.1", 0, None),
        ("2.1.3abc", 0, None),
        ("2.1.3-SECRET-TOKEN", 0, None),
        ("SECRET-TOKEN 2.1.3", 0, None),
        ("", 0, None),
        ("2.1.3 (Claude Code)", 1, None),
    ],
)
def test_cli_version_strict_and_raw_output_never_echoed(tmp_path, out, rc, shown):
    src = _fake_cli(tmp_path / "media" / "claude", out=out, rc=rc)
    result, _, _ = _run_cli(tmp_path, ["--claude-binary", str(src)])
    assert result.returncode == 0, result.stderr
    last = result.stdout.splitlines()[-1]
    if shown:
        assert last == f"provider CLI: installed (version {shown})"
    else:
        assert last == "provider CLI: installed (version unknown)"
    if out and not shown:
        assert out not in result.stdout + result.stderr
    assert "SECRET" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "layout", ["local-link", "bin-link", "bin-dangling", "local-file", "bin-file"]
)
def test_cli_bad_local_dirs_stop_without_writing(tmp_path, layout):
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    home.mkdir()
    if layout == "local-link":
        (home / ".local").symlink_to(elsewhere)
    elif layout == "local-file":
        (home / ".local").write_text("x", encoding="utf-8")
    else:
        (home / ".local").mkdir()
        bin_dir = home / ".local" / "bin"
        if layout == "bin-link":
            bin_dir.symlink_to(elsewhere)
        elif layout == "bin-dangling":
            bin_dir.symlink_to(tmp_path / "absent")
        else:
            bin_dir.write_text("x", encoding="utf-8")
    before = _home_files(home)
    src = _fake_cli(tmp_path / "media" / "claude")
    result, calls, _ = _run_cli(tmp_path, ["--claude-binary", str(src)])
    assert result.returncode == 1
    assert [c for c in calls if c[0] in ("mkdir", "mktemp", "tee", "chmod", "mv")] == []
    assert _home_files(home) == before
    assert list(elsewhere.iterdir()) == []
    assert not (tmp_path / "absent").exists()
    assert "remove it first; provider CLI not installed" in result.stderr
    assert str(src) not in result.stdout + result.stderr


@pytest.mark.parametrize("step", ["tee", "chmod", "ln"])
def test_cli_failed_step_removes_temp_file(tmp_path, step):
    src = _fake_cli(tmp_path / "media" / "claude")
    result, calls, home = _run_cli(tmp_path, ["--claude-binary", str(src)], fail=step)
    assert result.returncode == 1
    assert calls[-1][:3] == ["rm", "-f", "--"]
    assert calls[-1][3].startswith(AGENT_BIN_DIR + "/.claude.")
    assert _home_files(home) == [".local", ".local/bin"]
    assert result.stderr == (
        "setup-runtime-user: installing the provider CLI failed (an existing"
        f" {CLAUDE_BIN} is never overwritten); temporary file removed\n"
    )
    assert "provider CLI installed" not in result.stdout


@pytest.mark.parametrize("swap", ["other-file", "symlink", "removed"])
def test_cli_source_swapped_after_validation_is_refused(tmp_path, swap):
    src = _fake_cli(tmp_path / "media" / "claude")
    other = _fake_cli(tmp_path / "media" / "other", out="6.6.6")
    if swap == "other-file":
        hook = f"command mv -f -- '{other}' '{src}'"
    elif swap == "symlink":
        hook = f"command rm -f -- '{src}'; command ln -s -- '{other}' '{src}'"
    else:
        hook = f"command rm -f -- '{src}'"
    result, calls, home = _run_cli(tmp_path, ["--claude-binary", str(src)], hook=hook)
    assert result.returncode == 1
    # The opened file is not the validated one: nothing reaches the agent.
    assert [c for c in calls if c[0] == "tee"] == []
    assert calls[-1][:3] == ["rm", "-f", "--"]
    assert _home_files(home) == [".local", ".local/bin"]
    assert "temporary file removed" in result.stderr
    assert str(src) not in result.stdout + result.stderr


# Validation of --claude-binary by the whole script: before the root check and
# before any host change, the value is never echoed.

MARK = "MARKER-c1a7e9"


def _cli_source(tmp_path, kind):
    base = tmp_path / MARK
    base.mkdir()
    path = base / "claude"
    if kind == "ok":
        _fake_cli(path)
    elif kind == "symlink":
        path.symlink_to(_fake_cli(base / "real"))
    elif kind == "dangling":
        path.symlink_to(base / "absent")
    elif kind == "directory":
        path.mkdir()
    elif kind == "fifo":
        os.mkfifo(str(path))
    elif kind == "not-executable":
        _fake_cli(path, mode=0o644)
    elif kind == "empty":
        path.write_bytes(b"")
        path.chmod(0o755)
    elif kind == "too-big":
        _fake_cli(path)
        os.truncate(str(path), 1073741824 + 1)
    return path


def _tree(tmp_path):
    return sorted(str(p) for p in tmp_path.rglob("*"))


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("missing", "--claude-binary file not found"),
        ("symlink", "--claude-binary is a symlink"),
        ("dangling", "--claude-binary is a symlink"),
        ("directory", "--claude-binary is not a regular file"),
        ("fifo", "--claude-binary is not a regular file"),
        ("not-executable", "--claude-binary is not a readable executable file"),
        ("empty", "--claude-binary is empty or larger than 1 GiB"),
        ("too-big", "--claude-binary is empty or larger than 1 GiB"),
    ],
)
def test_claude_binary_invalid_file_exit_1_not_echoed(tmp_path, kind, message):
    path = _cli_source(tmp_path, kind)
    before = _tree(tmp_path)
    result = _run(["--claude-binary", str(path)], tmp_path, SUDO_ENV)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("setup-runtime-user: " + message)
    assert result.stderr.rstrip("\n").endswith("; nothing was changed")
    assert result.stderr.count("\n") == 1
    assert MARK not in result.stderr
    assert _tree(tmp_path) == before


def test_claude_binary_relative_path_exit_1_not_echoed(tmp_path):
    _cli_source(tmp_path, "ok")
    result = _run(["--claude-binary", f"{MARK}/claude"], tmp_path)
    assert result.returncode == 1
    assert result.stderr == (
        "setup-runtime-user: --claude-binary must be an absolute path; nothing was changed\n"
    )
    assert result.stdout == ""


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--claude-binary"], "--claude-binary needs a value (see --help)"),
        (["--claude-binary", ""], "--claude-binary needs a value (see --help)"),
        (["--no-extras", "--claude-binary"], "--claude-binary needs a value (see --help)"),
        (
            ["--claude-binary", f"/{MARK}/a", "--claude-binary", f"/{MARK}/b"],
            "--claude-binary given more than once",
        ),
    ],
)
def test_claude_binary_usage_errors_exit_2_not_echoed(tmp_path, args, message):
    result = _run(args, tmp_path)
    assert result.returncode == 2
    assert result.stderr == f"setup-runtime-user: {message}\n"
    assert result.stdout == ""
    assert list(tmp_path.iterdir()) == []


@NOT_ROOT
def test_claude_binary_valid_file_then_root_check(tmp_path):
    path = _cli_source(tmp_path, "ok")
    before = _tree(tmp_path)
    result = _run(["--no-extras", "--claude-binary", str(path)], tmp_path, SUDO_ENV)
    assert result.returncode == 2
    assert result.stderr == "setup-runtime-user: must be run as root; nothing was changed\n"
    assert _tree(tmp_path) == before


def test_claude_binary_value_is_not_an_option(tmp_path):
    # "--claude-binary --help" takes "--help" as the (relative) value.
    result = _run(["--claude-binary", "--help"], tmp_path)
    assert result.returncode == 1
    assert "usage:" not in result.stdout
    assert "must be an absolute path" in result.stderr


def test_claude_paths_are_fixed_constants():
    assert 'readonly LOCAL_DIR="$AGENT_HOME/.local"' in CODE
    assert 'readonly LOCAL_BIN_DIR="$LOCAL_DIR/bin"' in CODE
    assert 'readonly CLAUDE_BIN="$LOCAL_BIN_DIR/claude"' in CODE
    for name in ("LOCAL_DIR", "LOCAL_BIN_DIR", "CLAUDE_BIN", "CLAUDE_VERSION_RE"):
        assert len(_lines_with(rf"\b{name}=")) == 1, name
        assert not re.search(rf"\$\{{{name}:?[-=+?]", TEXT), name
        assert f"export {name}" not in TEXT
    assert "readonly CLAUDE_VERSION_RE='^([0-9]{1,6}\\.[0-9]{1,6}\\.[0-9]{1,6})( |$)'" in CODE
    # The only writes of CLAUDE_BIN: the agent's no-clobber hard link of a
    # first run and the agent's atomic rename of --upgrade --claude-binary
    # (after the temporary copy reported a version).
    writes = _lines_with(r"\b(mv|cp|tee|dd|ln|install|rm|chmod)\b.*\$CLAUDE_BIN")
    assert writes == [
        'if ! as_agent mv -f -T -- "$CLAUDE_TMP" "$CLAUDE_BIN" 2>/dev/null; then',
        'if ! { stage_claude_binary && as_agent ln -T -- "$CLAUDE_TMP" "$CLAUDE_BIN"; }; then',
    ]
    # CLAUDE_BIN (or the temporary copy given as $1) is executed only in
    # read_claude_version, in a new session.
    runs = [line for line in CODE if re.search(r"as_agent [^|]*CLAUDE_BIN\}?\"? --version", line)]
    assert runs == [
        "if out=$(as_agent /usr/bin/setsid -w /usr/bin/timeout -k 5 30"
        ' "${1:-$CLAUDE_BIN}" --version \\'
    ]
    assert CODE.count('read_claude_version "$CLAUDE_TMP"') == 1
    assert _index("if out=$(as_agent /usr/bin/setsid") + 1 == _index(
        "2>/dev/null </dev/null | head -c 256) &&"
    )
    # Called once per install path (offline copy, official installer).
    assert CODE.count("report_claude_version") == 2
    # Root only opens the validated source, on stdin of the copy function.
    assert 'copy_claude_binary "$CLAUDE_TMP" 2>/dev/null <"$CLAUDE_SRC" &&' in CODE
    assert len(_lines_with(r"<\s*\"?\$CLAUDE_SRC")) == 1


def test_claude_steps_ordered_in_main_flow():
    assert CODE.count("check_claude_binary") == 1
    assert CODE.count("setup_provider_cli") == 1
    check = CODE.index("check_claude_binary")
    assert _index('parse_args "$@"') < check < _index('if [ "$(id -u)" -ne 0 ]; then')
    assert check < _index("useradd ")
    setup = CODE.index("setup_provider_cli")
    assert CODE.index("publish_pubkey") < setup < _index('if as_agent test -r "$p"; then')


def test_header_and_help_document_claude_binary(tmp_path):
    header = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)
    text = " ".join(" ".join(header).replace("#", " ").split())
    for phrase in (
        "~/.local/bin/claude",
        "--claude-binary <absolute path>",
        "never overwritten",
        "root only reads it",
        "an existing CLI is never run and no network access is made for it",
    ):
        assert phrase in text, phrase
    result = _run(["--help"], tmp_path)
    assert result.returncode == 0
    assert "  --claude-binary PATH" in result.stdout
    assert f"as {CLAUDE_BIN}" in result.stdout


def test_cli_never_overwrites_a_cli_that_appears_meanwhile(tmp_path):
    src = _fake_cli(tmp_path / "media" / "claude")
    result, calls, home = _run_cli(tmp_path, ["--claude-binary", str(src)], race=True)
    assert result.returncode == 1
    target = home / ".local" / "bin" / "claude"
    assert target.read_text(encoding="utf-8") == "theirs\n"
    assert _home_files(home) == [".local", ".local/bin", ".local/bin/claude"]
    assert calls[-1][:3] == ["rm", "-f", "--"]
    assert VERSION_CALL not in calls
    assert "is never overwritten); temporary file removed" in " ".join(result.stderr.split())


@pytest.mark.parametrize(
    ("extra_env", "mode", "message"),
    [
        ({}, 0o755, "--claude-binary is not owned by root or the invoking user (SUDO_UID)"),
        (
            {"SUDO_UID": str(os.getuid() + 1)},
            0o755,
            "not owned by root or the invoking user (SUDO_UID)",
        ),
        (
            {"SUDO_UID": "x" + str(os.getuid())},
            0o755,
            "not owned by root or the invoking user (SUDO_UID)",
        ),
        (SUDO_ENV, 0o775, "--claude-binary is writable by group or others"),
        (SUDO_ENV, 0o757, "--claude-binary is writable by group or others"),
        (SUDO_ENV, 0o777, "--claude-binary is writable by group or others"),
    ],
)
@NOT_ROOT
def test_claude_binary_owner_and_mode_checked(tmp_path, extra_env, mode, message):
    path = _cli_source(tmp_path, "ok")
    path.chmod(mode)
    before = _tree(tmp_path)
    result = _run(["--claude-binary", str(path)], tmp_path, extra_env)
    assert result.returncode == 1
    assert message in result.stderr
    assert result.stderr.endswith("; nothing was changed\n")
    assert MARK not in result.stderr
    assert result.stdout == ""
    assert _tree(tmp_path) == before


@NOT_ROOT
def test_claude_binary_owned_by_sudo_caller_passes_validation(tmp_path):
    path = _cli_source(tmp_path, "ok")
    path.chmod(0o750)
    result = _run(["--claude-binary", str(path)], tmp_path, SUDO_ENV)
    assert result.returncode == 2
    assert "must be run as root" in result.stderr


# 12. provider CLI online install with the official installer (fake curl and
# installer; the network is never used).


def _curl_call(out, seconds):
    return [
        "/usr/bin/timeout",
        "-k",
        "5",
        str(seconds + 10),
        "/usr/bin/curl",
        "-q",
        "--silent",
        "--fail",
        "--location",
        "--proto",
        "=https",
        "--proto-redir",
        "=https",
        "--max-redirs",
        "3",
        "--connect-timeout",
        "10",
        "--max-time",
        str(seconds),
        "--max-filesize",
        "1048576",
        "--output",
        out,
        "--url",
        INSTALLER_URL,
    ]


PROBE_CALL = _curl_call("/dev/null", 20)
INSTALL_TMP_RE = re.escape(LOCAL_DIR) + r"/\.claude-install\.[A-Za-z0-9]{6}"


def _install_call(tmp, version="stable"):
    return [
        "/usr/bin/setsid",
        "-w",
        "/usr/bin/timeout",
        "-k",
        "10",
        "900",
        "/usr/bin/bash",
        "--",
        tmp,
        version,
    ]


def _curl_log(tmp_path):
    log = tmp_path / "curl.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _installer_log(tmp_path):
    log = tmp_path / "installer.log"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _is_curl(call):
    return "/usr/bin/curl" in call


ONLINE_START = [
    f"provider CLI: {CLAUDE_BIN} missing; installing it online with the official",
    "  installer as ostack-agent (stable)",
]


def test_cli_online_install_downloads_to_file_then_runs_it_as_agent(tmp_path):
    result, calls, home = _run_cli(tmp_path, [])
    assert result.returncode == 0, result.stderr
    # Every call went through runuser ... env -i (checked by _run_cli).
    start = calls.index(PROBE_CALL)
    tmp = calls[start + 1 :][1][-3]
    assert re.fullmatch(INSTALL_TMP_RE, tmp), tmp
    assert calls[start:] == [
        PROBE_CALL,
        ["mktemp", "--", LOCAL_DIR + "/.claude-install.XXXXXX"],
        _curl_call(tmp, 60),
        ["stat", "-c", "%s", "--", tmp],
        ["head", "-c", "2", "--", tmp],
        _install_call(tmp),
        ["test", "-e", CLAUDE_BIN],
        VERSION_CALL,
        ["rm", "-f", "--", tmp],
    ]
    # ~/.local and ~/.local/bin are checked and created first, as for 20a.
    assert calls.index(["mkdir", "-m", "0700", "--", AGENT_BIN_DIR]) < start
    assert calls[0] == ["test", "-e", CLAUDE_BIN]
    # Download first (to the file), then that same file is run with bash as
    # an argument; the installer's stdin is /dev/null, never a pipe.
    mapped = tmp.replace("/home/ostack-agent", str(home))
    assert _curl_log(tmp_path) == [f"{INSTALLER_URL} /dev/null", f"{INSTALLER_URL} {mapped}"]
    assert _installer_log(tmp_path) == [f"path={mapped}", "args=stable", "stdin=/dev/null"]
    assert (home / ".local" / "bin" / "claude").is_symlink()
    assert not [p for p in _home_files(home) if ".claude-install." in p]
    assert result.stdout.splitlines() == [
        *ONLINE_START,
        f"provider CLI installed: {CLAUDE_BIN} (official installer)",
        "provider CLI: installed (version 2.1.5)",
    ]
    out = result.stdout + result.stderr
    assert "installer-noise" not in out and "SECRET" not in out
    assert result.stderr == ""


@pytest.mark.parametrize("version", ["stable", "latest", "2.0.14", "10.200.3000"])
def test_cli_online_install_passes_channel_or_version(tmp_path, version):
    result, calls, _ = _run_cli(tmp_path, ["--claude-version", version])
    assert result.returncode == 0, result.stderr
    installs = [c for c in calls if c[:1] == ["/usr/bin/setsid"] and "/usr/bin/bash" in c]
    assert len(installs) == 1
    assert installs[0][-1] == version
    assert _installer_log(tmp_path)[1] == f"args={version}"
    assert f"  installer as ostack-agent ({version})" in result.stdout.splitlines()


OFFLINE_MESSAGE = (
    "setup-runtime-user: cannot reach the official Claude CLI installer over HTTPS as"
    " ostack-agent; provider CLI not installed. Install it offline with --claude-binary"
    " /absolute/path/to/claude, or run the online install on a bastion or host with"
    " internet access. The earlier steps are done and kept; rerun with one of these to"
    " finish the setup\n"
)


def test_cli_online_no_connectivity_exit_1_without_temp_file(tmp_path):
    result, calls, home = _run_cli(tmp_path, [], curl="offline")
    assert result.returncode == 1
    assert result.stderr == OFFLINE_MESSAGE
    assert calls[-1] == PROBE_CALL
    assert [c for c in calls if c[0] == "mktemp"] == []
    assert _curl_log(tmp_path) == [f"{INSTALLER_URL} /dev/null"]
    assert _installer_log(tmp_path) == []
    assert _home_files(home) == [".local", ".local/bin"]
    assert result.stdout.splitlines() == ONLINE_START


@pytest.mark.parametrize(
    ("curl", "body"),
    [
        ("fetch-fail", None),
        ("ok", ""),
        ("too-big", None),
        ("ok", "<html>captive portal</html>\n"),
    ],
    ids=["fetch-fail", "empty", "too-big", "not-a-script"],
)
def test_cli_online_bad_download_removed_installer_not_run(tmp_path, curl, body):
    result, calls, home = _run_cli(tmp_path, [], curl=curl, body=body)
    assert result.returncode == 1
    assert [c for c in calls if "/usr/bin/bash" in c] == []
    assert _installer_log(tmp_path) == []
    assert calls[-1][:3] == ["rm", "-f", "--"]
    assert re.fullmatch(INSTALL_TMP_RE, calls[-1][3])
    assert _home_files(home) == [".local", ".local/bin"]
    assert result.stderr == (
        "setup-runtime-user: downloading the official Claude CLI installer failed (or it is"
        " empty, too large or not a script); temporary file removed; provider CLI not"
        " installed\n"
    )
    assert "provider CLI installed" not in result.stdout


@pytest.mark.parametrize(
    ("installer", "message"),
    [
        (
            "fail",
            "setup-runtime-user: the official Claude CLI installer failed or timed out;"
            " temporary file removed; provider CLI not installed (rerun to retry, or use"
            " --claude-binary)\n",
        ),
        (
            "noop",
            f"setup-runtime-user: the official Claude CLI installer finished but {CLAUDE_BIN}"
            " is missing; temporary file removed; provider CLI not installed\n",
        ),
    ],
)
def test_cli_online_installer_failure_exit_1_temp_removed(tmp_path, installer, message):
    result, calls, home = _run_cli(tmp_path, [], installer=installer)
    assert result.returncode == 1
    assert result.stderr == message
    assert calls[-1][:3] == ["rm", "-f", "--"]
    assert VERSION_CALL not in calls
    assert _home_files(home) == [".local", ".local/bin"]
    assert "installer-noise" not in result.stdout + result.stderr
    assert "provider CLI installed" not in result.stdout


def test_cli_existing_makes_no_network_access(tmp_path):
    home = tmp_path / "home"
    _fake_cli(home / ".local" / "bin" / "claude")
    for args in ([], ["--claude-version", "latest"]):
        result, calls, _ = _run_cli(tmp_path, args)
        assert result.returncode == 0, result.stderr
        assert calls == [["test", "-e", CLAUDE_BIN]]
        assert _curl_log(tmp_path) == []
        assert _installer_log(tmp_path) == []
        assert result.stdout.splitlines() == EXISTING_LINES


def test_cli_offline_binary_path_makes_no_network_access(tmp_path):
    src = _fake_cli(tmp_path / "media" / "claude")
    result, calls, _ = _run_cli(tmp_path, ["--claude-binary", str(src)])
    assert result.returncode == 0, result.stderr
    assert [c for c in calls if _is_curl(c)] == []
    assert _curl_log(tmp_path) == []
    assert _installer_log(tmp_path) == []


# --claude-version usage errors (whole script, before the root check and any
# change; the value is never echoed).


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--claude-version"], "--claude-version needs a value (see --help)"),
        (["--claude-version", ""], "--claude-version needs a value (see --help)"),
        (
            ["--claude-version", "stable", "--claude-version", "latest"],
            "--claude-version given more than once",
        ),
        (
            ["--claude-version", MARK],
            "--claude-version must be stable, latest or X.Y.Z (see --help)",
        ),
        (
            ["--claude-version", "stable", "--claude-binary", f"/{MARK}/claude"],
            "--claude-version cannot be used with --claude-binary (see --help)",
        ),
        (
            ["--claude-binary", f"/{MARK}/claude", "--claude-version", "1.2.3"],
            "--claude-version cannot be used with --claude-binary (see --help)",
        ),
    ],
)
def test_claude_version_usage_errors_exit_2_not_echoed(tmp_path, args, message):
    result = _run(args, tmp_path)
    assert result.returncode == 2
    assert result.stderr == f"setup-runtime-user: {message}\n"
    assert result.stdout == ""
    assert MARK not in result.stderr
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "value",
    [
        "STABLE",
        "Stable",
        "stable ",
        " stable",
        "beta",
        "v1.2.3",
        "1.2",
        "1.2.3.4",
        "1.2.3-beta",
        "1.2.3\n",
        "1.2.3;id",
        "1234567.1.1",
        "../1.2.3",
        "-1.2.3",
        "--help",
    ],
)
def test_claude_version_invalid_value_exit_2_not_echoed(tmp_path, value):
    result = _run(["--claude-version", value], tmp_path)
    assert result.returncode == 2
    assert result.stderr == (
        "setup-runtime-user: --claude-version must be stable, latest or X.Y.Z (see --help)\n"
    )
    assert result.stdout == ""
    assert list(tmp_path.iterdir()) == []


@NOT_ROOT
@pytest.mark.parametrize("value", ["stable", "latest", "0.0.1", "2.1.14"])
def test_claude_version_valid_then_root_check(tmp_path, value):
    result = _run(["--no-extras", "--claude-version", value], tmp_path)
    assert result.returncode == 2
    assert result.stderr == "setup-runtime-user: must be run as root; nothing was changed\n"
    assert list(tmp_path.iterdir()) == []


def test_claude_version_checked_after_parse_before_root_and_binary():
    check = CODE.index("check_claude_version")
    assert CODE.index('parse_args "$@"') + 2 == check
    assert CODE.index('parse_args "$@"') + 1 == CODE.index("check_upgrade")
    assert check < CODE.index("check_claude_binary") < _index('if [ "$(id -u)" -ne 0 ]; then')
    assert (
        "readonly CLAUDE_CHANNEL_RE='^(stable|latest|[0-9]{1,6}\\.[0-9]{1,6}\\.[0-9]{1,6})$'"
        in (CODE)
    )
    assert "CLAUDE_VERSION=stable" in CODE


def test_help_documents_claude_version(tmp_path):
    result = _run(["--help"], tmp_path)
    assert result.returncode == 0
    assert "  --claude-version stable|latest|X.Y.Z" in result.stdout
    assert "Claude CLI with the official installer (default stable;" in result.stdout
    header = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)
    text = " ".join(" ".join(header).replace("#", " ").split())
    for phrase in (
        "--claude-version <stable|latest|X.Y.Z>",
        "official installer",
        "never piped into a shell",
        "Root never runs or opens the download",
    ):
        assert phrase in text, phrase


# Static rules of the online path.


def _function_lines(name):
    start = CODE.index(f"{name}() {{")
    end = CODE.index("}", start)
    return CODE[start + 1 : end]


def test_curl_only_in_the_fetch_function_as_agent_with_fixed_url():
    body = _function_lines("agent_fetch_installer")
    curl_lines = _lines_with(r"\bcurl\b")
    assert curl_lines and all(line in body for line in curl_lines)
    assert len(curl_lines) == 1
    command = " ".join(body)
    assert command.startswith("as_agent /usr/bin/timeout -k 5 ")
    assert " /usr/bin/curl -q " in command
    for option in (
        "--fail",
        "--proto =https",
        "--proto-redir =https",
        "--max-redirs 3",
        "--connect-timeout 10",
        '--max-time "$2"',
        '--max-filesize "$CLAUDE_INSTALLER_MAX_BYTES"',
        '--url "$CLAUDE_INSTALLER_URL"',
        "</dev/null >/dev/null 2>&1",
    ):
        assert option in command, option
    assert "|" not in command
    # The URL constant is used only there and is a fixed HTTPS URL.
    assert "readonly CLAUDE_INSTALLER_URL=https://claude.ai/install.sh" in CODE
    uses = _lines_with(r"CLAUDE_INSTALLER_URL")
    assert uses == ["readonly CLAUDE_INSTALLER_URL=https://claude.ai/install.sh", body[-1]]
    assert not re.search(r"\$\{CLAUDE_INSTALLER_URL:?[-=+?]", TEXT)
    assert "export CLAUDE" not in TEXT
    assert len(_lines_with(r"\bagent_fetch_installer\b")) == 3


@pytest.mark.parametrize(
    "pattern",
    [
        r"\|\s*(/usr)?(/bin/)?(ba)?sh\b",
        r"\|\s*as_agent\b.*\b(ba)?sh\b",
        r"\bsource\b",
        r"(^|\s)\.\s+\"?\$",
        r"<\s*\"?\$tmp",
        r"<\(",
    ],
)
def test_installer_never_piped_sourced_or_read_by_root(pattern):
    assert _lines_with(pattern) == []


def test_installer_run_as_agent_in_new_session_with_limits():
    body = _function_lines("install_claude_online")
    runs = [line for line in body if "/usr/bin/bash" in line]
    assert runs == ['/usr/bin/bash -- "$tmp" "$CLAUDE_VERSION" </dev/null >/dev/null 2>&1; then']
    previous = body[body.index(runs[0]) - 1]
    assert previous == (
        'if ! as_agent /usr/bin/setsid -w /usr/bin/timeout -k 10 "$CLAUDE_INSTALL_SECONDS" \\'
    )
    # Every line that names the downloaded file is a command of the agent
    # (or the string check of its name, a message or the version report).
    for line in body:
        if "$tmp" in line and line not in runs:
            assert re.match(
                r'^(if ! \{ )?(as_agent |agent_fetch_installer |size=\$\(as_agent |\[ "\$\(as_agent'
                r'|tmp_name_ok "\$tmp" |tmp=\$\(as_agent )',
                line,
            ), line
    for name, value in (
        ("CLAUDE_INSTALLER_MAX_BYTES", "1048576"),
        ("CLAUDE_PROBE_SECONDS", "20"),
        ("CLAUDE_FETCH_SECONDS", "60"),
        ("CLAUDE_INSTALL_SECONDS", "900"),
    ):
        assert f"readonly {name}={value}" in CODE
        assert len(_lines_with(rf"\b{name}=")) == 1


# 10. ostack-agent doctor only at the end of --upgrade: the real final block
# of the script (from the /home/stack check to the end) runs with a fake
# runuser; a first run (UPGRADE=0) never calls ostack-agent.

FINAL_BLOCK_START = "# Final check: the user must not read the stack user's TripleO secrets."
FAKE_FINAL_RUNUSER = r"""
runuser() {
    printf '%s\037' "$@" >>"$FAKE_LOG"
    printf '\n' >>"$FAKE_LOG"
    shift 8
    case "$1" in
        test) return 1 ;;
        *) return 0 ;;
    esac
}
"""
DOCTOR_ARGV = [
    "/usr/bin/setsid",
    "-w",
    "/usr/bin/timeout",
    "-k",
    "5",
    "300",
    "/home/ostack-agent/venv/bin/ostack-agent",
    "doctor",
]


def _run_final_block(tmp_path, upgrade):
    raw = SCRIPT.read_text(encoding="utf-8")
    constants = re.findall(r"^readonly [A-Z_]+=[^(\n]*$", raw, flags=re.MULTILINE)
    functions = [_raw_function(name) for name in ("say", "fail", "as_agent", "run_upgrade_doctor")]
    probe = "\n".join(
        [
            "set -euo pipefail",
            *constants,
            "STACK_SECRETS=(/home/stack/overcloudrc)",
            f"UPGRADE={1 if upgrade else 0}",
            *functions,
            FAKE_FINAL_RUNUSER,
            raw[raw.index(FINAL_BLOCK_START) :],
        ]
    )
    log = tmp_path / "runuser.log"
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-c", probe, "probe"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PATH": "/usr/bin:/bin", "FAKE_LOG": str(log)},
        cwd=str(tmp_path),
    )
    calls = []
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            argv = line.split("\x1f")[:-1]
            assert argv[:8] == AGENT_ENV, argv
            calls.append(argv[8:])
    return result, calls


def test_first_run_never_runs_doctor(tmp_path):
    result, calls = _run_final_block(tmp_path, upgrade=False)
    assert result.returncode == 0, result.stderr
    assert calls == [["test", "-r", "/home/stack/overcloudrc"]]
    assert not any("ostack-agent" in arg for call in calls for arg in call)
    assert "doctor" not in result.stdout + result.stderr


def test_upgrade_final_block_runs_doctor_last(tmp_path):
    result, calls = _run_final_block(tmp_path, upgrade=True)
    assert result.returncode == 0, result.stderr
    assert calls == [["test", "-r", "/home/stack/overcloudrc"], DOCTOR_ARGV]
    assert result.stdout.endswith(
        "OK: ostack-agent cannot read the checked /home/stack secrets\n"
        "upgrade: running ostack-agent doctor as ostack-agent\n"
        "upgrade: ostack-agent doctor passed\n"
    )
