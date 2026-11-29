"""Tests for runtime/setup-runtime-user.sh (dedicated runtime OS user).

The script needs root and changes the host, so most tests inspect its text
(comments stripped). Execution tests only cover the paths that stop before
any change: unknown argument and non-root.
"""

import os
import re
import shutil
import stat
import subprocess  # nosec B404 - test runs a local script with fixed argv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "setup-runtime-user.sh"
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


def _run(args, tmp_path):
    env = {
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "PATH": "/usr/sbin:/usr/bin:/bin",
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
        r"\bcurl\b",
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


def test_wheel_only_in_read_only_membership_check():
    lines = _lines_with(r"\bwheel\b")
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
    assert _lines_with(r"\bhead\b") == ['pub=$(as_agent head -c 1024 -- "$SSH_KEY.pub")']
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


FAKE_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAIExampleOnlyKeyMaterial0123456789abcd"


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        (f"ssh-ed25519 {FAKE_KEY} ostack-agent-ro", True),
        (f"ssh-ed25519 {FAKE_KEY}", True),
        ("ssh-ed25519 AAAA x\x1b[2J", False),
        ("ssh-ed25519 AAAA ok\nextra line", False),
        ("ssh-rsa AAAAB3NzaC1yc2E ostack-agent-ro", False),
        ("-----BEGIN OPENSSH PRIVATE KEY-----", False),
    ],
)
def test_pubkey_pattern(value, ok):
    assert _pubkey_matches(value) is ok


# 5. idempotency guards and deploy list


def _index(fragment):
    for i, line in enumerate(CODE):
        if fragment in line:
            return i
    raise AssertionError(fragment)


def test_user_existence_checked_before_useradd():
    assert _index('if id -u -- "$AGENT_USER"') < _index("useradd ")


def test_existence_checked_before_deploy_venv_and_key():
    assert _index('if agent_exists "$DEPLOY_DIR"; then') < _index("tar -C")
    assert _index('if agent_exists "$VENV_DIR"; then') < _index('-m venv "$VENV_DIR"')
    assert _index('if agent_exists "$SSH_KEY"; then') < _index("ssh-keygen")
    assert 'as_agent test -e "$1" || as_agent test -L "$1"' in CODE


def test_failed_venv_setup_removed_and_fails():
    venv = _index('if ! as_agent "$PYTHON" -m venv "$VENV_DIR" ||')
    assert CODE[venv + 1].startswith('! as_agent "$VENV_DIR/bin/pip" install ')
    assert CODE[venv + 2] == 'as_agent rm -rf -- "$VENV_DIR"'
    assert CODE[venv + 3].startswith("fail 1 ")
    assert _lines_with(r"\brm\b") == ['as_agent rm -rf -- "$VENV_DIR"']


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
    r"\$\{?(AGENT_HOME|DEPLOY_DIR|VENV_DIR|SSH_DIR|OS_CONFIG_DIR|CLOUDS_FILE|SSH_KEY|d)\b"
)
# Root lines allowed to name the home: the home dir itself (in root-owned /home).
_ROOT_HOME_ALLOWED = {
    'HOME="$AGENT_HOME" PATH=/usr/bin LC_ALL=C "$@"',
    '[ "$home" = "$AGENT_HOME" ] || fail 1 "$AGENT_USER home is not $AGENT_HOME"',
    'useradd --create-home --home-dir "$AGENT_HOME" --user-group \\',
    'if [ -L "$AGENT_HOME" ] || [ ! -d "$AGENT_HOME" ]; then',
    'chown "$AGENT_USER": "$AGENT_HOME"',
    'chmod 0700 "$AGENT_HOME"',
}
_AGENT_PREFIX = re.compile(
    r"^(as_agent |agent_exists |say |fail |readonly |for d in |pub=\$\(as_agent )"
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
