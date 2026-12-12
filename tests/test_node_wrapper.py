"""Tests for node-wrapper/ostack-node-wrapper.sh (SSH ForceCommand wrapper).

The script is run with bash through subprocess with argument lists (never a
shell string) on a temporary copy whose LOG_ROOT constant points at a
temporary directory filled with fixture copies.
"""

import datetime
import os
import re
import shutil
import subprocess  # nosec B404 - test runs a local script with fixed argv
import time
from pathlib import Path

import pytest

from ostack_agent.config import Config, Node
from ostack_agent.platform.rhosp import RhospAdapter, RunResult, tail_command

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "node-wrapper" / "ostack-node-wrapper.sh"
FIXTURE_LOG = ROOT / "tests" / "fixtures" / "rhosp" / "logs" / "nova-compute.log"
LOG_ROOT_LINE = "readonly LOG_ROOT=/var/log/containers"
BASH = shutil.which("bash") or "/bin/bash"

SERVICES = [
    "nova-api",
    "nova-compute",
    "nova-conductor",
    "nova-scheduler",
    "placement-api",
    "neutron-server",
    "keystone",
    "glance-api",
    "cinder-api",
    "cinder-scheduler",
    "cinder-volume",
    "libvirt",
    "ovn-controller",
    "ovn-metadata-agent",
]

REQ_1 = "req-11111111-aaaa-4bbb-8ccc-000000000001"
REQ_3 = "req-33333333-cccc-4ddd-8eee-000000000003"
REQ_NONE = "req-99999999-ffff-4fff-8fff-000000000009"
KEYWORDS = {
    "tail",
    "check",
    "grep-req",
    "uptime",
    "version",
    "list-services",
    "pacemaker",
    "containers",
}
CP_FIXTURES = ROOT / "tests" / "fixtures" / "rhosp" / "cp"
CRM_MON_FIXTURE = CP_FIXTURES / "crm_mon.txt"
PODMAN_FIXTURE = CP_FIXTURES / "podman_ps.txt"
CRM_MON_LINE = "readonly CRM_MON=/usr/sbin/crm_mon"
SUDO_LINE = "readonly SUDO=/usr/bin/sudo"
PODMAN_LINE = "readonly PODMAN=/usr/bin/podman"
TR_LINE = "readonly TR=/usr/bin/tr"
PODMAN_FORMAT = "{{.Names}}|{{.Status}}"


@pytest.fixture
def log_root(tmp_path):
    root = tmp_path / "logs"
    (root / "nova").mkdir(parents=True)
    shutil.copyfile(FIXTURE_LOG, root / "nova" / "nova-compute.log")
    return root


@pytest.fixture
def wrapper(tmp_path, log_root):
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count(LOG_ROOT_LINE) == 1
    copy = tmp_path / "ostack-node-wrapper.sh"
    copy.write_text(text.replace(LOG_ROOT_LINE, f"readonly LOG_ROOT='{log_root}'"), "utf-8")
    copy.chmod(0o755)
    return copy


def run(script, command=None, env_extra=None):
    env = {"HOME": "/nonexistent"}
    if command is not None:
        env["SSH_ORIGINAL_COMMAND"] = command
    if env_extra:
        env.update(env_extra)
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def assert_rejected(result, command):
    assert result.returncode != 0
    assert result.stdout == ""
    assert result.stderr.strip()
    assert "\n" not in result.stderr.strip()
    # The caller's input is never echoed back.
    for token in command.split():
        if len(token) > 3 and token not in KEYWORDS:
            assert token not in result.stderr


# 1. Missing / empty command


def test_unset_command_rejected(wrapper):
    result = run(wrapper)
    assert result.returncode != 0
    assert result.stdout == ""
    assert "rejected" in result.stderr


def test_empty_command_rejected(wrapper):
    result = run(wrapper, "")
    assert result.returncode != 0
    assert result.stdout == ""
    assert "rejected" in result.stderr


# 2. Input validation

BAD_CHARS = [
    "version;id",
    "version|id",
    "version&id",
    "version && id",
    "tail $(id)",
    "tail nova-compute $(id)",
    "tail `id`",
    "version>out",
    "version<in",
    "tail nova-*",
    "tail nova-comput?",
    "tail /etc/passwd",
    "tail nova/../../etc/passwd",
    "tail ..",
    "tail ..nova-compute",
    "version\nid",
    "tail\tnova-compute",
    "version\x01",
    "tail nova-compute\x7f",
    "tail nova-computé",
    "tail nova‐compute",
    "version\r",
    "tail ${HOME}",
    "tail $HOME",
    "tail ~",
    "tail 'nova-compute'",
    'tail "nova-compute"',
    "tail nova-compute\\",
    "tail nova-compute,1",
    "tail nova-compute=1",
]


@pytest.mark.parametrize("command", BAD_CHARS)
def test_bad_characters_rejected(wrapper, command):
    assert_rejected(run(wrapper, command), command)


def test_too_long_rejected(wrapper):
    command = "tail nova-compute " + "1" * 300
    result = run(wrapper, command)
    assert_rejected(result, command)
    assert "too long" in result.stderr


def test_exactly_max_length_is_parsed(wrapper):
    # 256 characters of valid syntax reach the dispatcher (unknown command).
    command = "x" * 256
    result = run(wrapper, command)
    assert result.returncode == 2
    assert "unknown command" in result.stderr


@pytest.mark.parametrize(
    "command",
    [" version", "version ", "tail  nova-compute", "tail nova-compute  10", " ", "  "],
)
def test_bad_spacing_rejected(wrapper, command):
    assert_rejected(run(wrapper, command), command)


@pytest.mark.parametrize(
    "command",
    [
        "sh",
        "bash",
        "cat",
        "exec",
        "rm",
        "pcs",
        "podman",
        "sudo",
        "eval",
        "ls",
        "VERSION",
        "Version",
        "tail-nova-compute",
        "grep",
        "head nova-compute",
        "cat nova-compute",
        "sh version",
    ],
)
def test_unknown_command_rejected(wrapper, command):
    result = run(wrapper, command)
    assert_rejected(result, command)
    assert "unknown command" in result.stderr


@pytest.mark.parametrize(
    "service",
    ["nova", "../nova", "nova-compute.log", "Nova-compute", "nova_compute", "neutron", "pcs"],
)
def test_unknown_service_rejected(wrapper, service):
    command = f"tail {service}"
    assert_rejected(run(wrapper, command), command)
    command = f"grep-req {service} {REQ_1}"
    assert_rejected(run(wrapper, command), command)


@pytest.mark.parametrize(
    "command",
    [
        "-version",
        "tail -n 5 nova-compute",
        "tail nova-compute -5",
        "tail -nova-compute",
        "tail --help",
        "check --version",
        f"grep-req nova-compute -{REQ_1}",
        "-",
        "--",
    ],
)
def test_dash_tokens_rejected(wrapper, command):
    assert_rejected(run(wrapper, command), command)


@pytest.mark.parametrize(
    "command",
    [
        "version now",
        "list-services all",
        "tail",
        "tail nova-compute 10 20",
        "grep-req",
        "grep-req nova-compute",
        f"grep-req nova-compute {REQ_1} {REQ_3}",
        "check",
        "check uptime df",
    ],
)
def test_wrong_argument_count_rejected(wrapper, command):
    assert_rejected(run(wrapper, command), command)


def test_shell_metacharacters_never_execute(wrapper, tmp_path):
    marker = tmp_path / "pwned"
    for command in (
        f"version;touch {marker}",
        f"version $(touch {marker})",
        f"version `touch {marker}`",
        f"version\ntouch {marker}",
    ):
        run(wrapper, command)
    assert not marker.exists()


def test_environment_does_not_override_log_root(wrapper, tmp_path):
    other = tmp_path / "other" / "nova"
    other.mkdir(parents=True)
    (other / "nova-compute.log").write_text("other-root-line\n", "utf-8")
    result = run(wrapper, "tail nova-compute", {"LOG_ROOT": str(tmp_path / "other")})
    assert result.returncode == 0
    assert "other-root-line" not in result.stdout
    assert REQ_1 in result.stdout


def test_direct_exec_ignores_hostile_environment(wrapper, tmp_path):
    # Executed through its own "#!/bin/bash -p" shebang, as sshd does.
    if not Path("/bin/bash").exists():
        pytest.skip("/bin/bash not available")
    marker = tmp_path / "bash-env-ran"
    bash_env = tmp_path / "bash_env.sh"
    bash_env.write_text(f"echo HIJACK; : > '{marker}'\n", "utf-8")
    env = {
        "HOME": "/nonexistent",
        "SSH_ORIGINAL_COMMAND": "tail nova-compute 2",
        "BASH_ENV": str(bash_env),
        "ENV": str(bash_env),
        "BASH_FUNC_tail%%": "() { echo HIJACK; }",
        "BASH_FUNC_grep%%": "() { echo HIJACK; }",
        "SHELLOPTS": "xtrace",
        "PS4": "+ ",
        "PATH": str(tmp_path),
        "LC_ALL": "en_US.UTF-8",
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(wrapper)], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    expected = FIXTURE_LOG.read_text(encoding="utf-8").splitlines(keepends=True)[-2:]
    assert result.returncode == 0, result.stderr
    assert result.stdout == "".join(expected)
    assert "HIJACK" not in result.stdout + result.stderr
    assert not marker.exists()
    assert "+ " not in result.stderr
    assert result.stderr == ""


# 3. tail


@pytest.mark.parametrize("count", ["abc", "0", "00", "05", "007", "5001", "9999", "10000", "1e3"])
def test_tail_bad_count_rejected(wrapper, count):
    command = f"tail nova-compute {count}"
    result = run(wrapper, command)
    assert_rejected(result, command)


@pytest.mark.parametrize("count", ["+5", "-5", "5.0", "0x10"])
def test_tail_signed_or_odd_count_rejected(wrapper, count):
    command = f"tail nova-compute {count}"
    assert_rejected(run(wrapper, command), command)


def test_tail_default_returns_whole_small_file(wrapper):
    result = run(wrapper, "tail nova-compute")
    assert result.returncode == 0, result.stderr
    assert result.stdout == FIXTURE_LOG.read_text(encoding="utf-8")


@pytest.fixture
def big_log(log_root):
    path = log_root / "nova" / "nova-api.log"
    lines = [f"2026-01-15 10:00:00.000 1 INFO nova.api line-{i}" for i in range(6000)]
    path.write_text("\n".join(lines) + "\n", "utf-8")
    return lines


@pytest.mark.parametrize("count", [1, 3, 500, 4999, 5000])
def test_tail_limits_line_count(wrapper, big_log, count):
    result = run(wrapper, f"tail nova-api {count}")
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    assert out == big_log[-count:]


def test_tail_default_is_500_lines(wrapper, big_log):
    result = run(wrapper, "tail nova-api")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == big_log[-500:]


# 4. grep-req


def test_grep_req_returns_only_matching_lines(wrapper):
    result = run(wrapper, f"grep-req nova-compute {REQ_3}")
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    expected = [
        line
        for line in FIXTURE_LOG.read_text(encoding="utf-8").splitlines()
        if REQ_3 in line.lower()
    ]
    assert out == expected
    assert len(out) == 3


def test_grep_req_is_case_insensitive(wrapper):
    upper = "req-11111111-AAAA-4bbb-8ccc-000000000001"
    lower = run(wrapper, f"grep-req nova-compute {REQ_1}")
    mixed = run(wrapper, f"grep-req nova-compute {upper}")
    assert lower.returncode == 0 and mixed.returncode == 0
    assert lower.stdout == mixed.stdout
    out = lower.stdout.splitlines()
    assert len(out) == 2
    assert all(REQ_1 in line.lower() for line in out)


def test_grep_req_no_match_is_empty_success(wrapper):
    result = run(wrapper, f"grep-req nova-compute {REQ_NONE}")
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize(
    "req_id",
    [
        "req-1111111-aaaa-4bbb-8ccc-000000000001",
        "req-11111111-aaaa-4bbb-8ccc-0000000000011",
        "req-11111111-aaaa-4bbb-8ccc",
        "REQ-11111111-aaaa-4bbb-8ccc-000000000001",
        "11111111-aaaa-4bbb-8ccc-000000000001",
        "req-gggggggg-aaaa-4bbb-8ccc-000000000001",
        "req-11111111aaaa4bbb8ccc000000000001",
        "req",
        "req-",
        "nova",
        "a",
        "req-11111111-aaaa-4bbb-8ccc-000000000001.",
        "xreq-11111111-aaaa-4bbb-8ccc-000000000001",
    ],
)
def test_grep_req_bad_req_id_rejected(wrapper, req_id):
    command = f"grep-req nova-compute {req_id}"
    result = run(wrapper, command)
    assert_rejected(result, command)


def test_grep_req_output_capped_at_2000_lines(wrapper, log_root):
    path = log_root / "nova" / "nova-conductor.log"
    lines = [f"2026-01-15 10:00:00.000 1 INFO nova.conductor [{REQ_1}] n={i}" for i in range(2500)]
    path.write_text("\n".join(lines) + "\n", "utf-8")
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == lines[:2000]


# 4a. grep-req also searches the plain rotated file <file>.1


def _req_lines(tag, count, req=REQ_1):
    return [
        f"2026-01-15 10:00:00.000 1 INFO nova.conductor [{req}] {tag}={i}" for i in range(count)
    ]


def _write_lines(path, lines):
    path.write_text("".join(line + "\n" for line in lines), "utf-8")


@pytest.fixture
def conductor(log_root):
    return log_root / "nova" / "nova-conductor.log"


def test_grep_req_reads_rotated_then_current(wrapper, conductor):
    old = _req_lines("old", 2)
    new = _req_lines("new", 3)
    other = _req_lines("other", 4, req=REQ_3)
    _write_lines(Path(f"{conductor}.1"), [other[0], old[0], other[1], old[1]])
    _write_lines(conductor, [new[0], other[2], new[1], new[2], other[3]])
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    # Chronological: rotated lines first, no file name prefix, unchanged lines.
    assert result.stdout == "".join(line + "\n" for line in old + new)


def test_grep_req_rotated_only_match(wrapper, conductor):
    old = _req_lines("old", 2)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, _req_lines("other", 3, req=REQ_3))
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == old


def test_grep_req_rotated_is_case_insensitive(wrapper, conductor):
    upper = "req-11111111-AAAA-4BBB-8CCC-000000000001"
    old = _req_lines("old", 1, req=upper)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, [])
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == old


@pytest.mark.parametrize("suffix", [".1.gz", ".2", ".gz", ".0", ".1.1", "-1", ".10", ".old"])
def test_grep_req_other_rotations_never_read(wrapper, conductor, suffix):
    _write_lines(Path(f"{conductor}{suffix}"), _req_lines("rot", 3))
    _write_lines(conductor, _req_lines("other", 2, req=REQ_3))
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


def test_grep_req_no_match_in_either_file_is_empty_success(wrapper, conductor):
    _write_lines(Path(f"{conductor}.1"), _req_lines("rot", 3, req=REQ_3))
    _write_lines(conductor, _req_lines("cur", 3, req=REQ_3))
    result = run(wrapper, f"grep-req nova-conductor {REQ_NONE}")
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_grep_req_symlinked_rotated_file_ignored(wrapper, conductor, tmp_path):
    secret = tmp_path / "secret.txt"
    _write_lines(secret, _req_lines("secret", 2))
    Path(f"{conductor}.1").symlink_to(secret)
    new = _req_lines("new", 1)
    _write_lines(conductor, new)
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new
    assert result.stderr == ""


def test_grep_req_symlinked_rotated_file_ignored_without_current_match(
    wrapper, conductor, tmp_path
):
    secret = tmp_path / "secret.txt"
    _write_lines(secret, _req_lines("secret", 2))
    Path(f"{conductor}.1").symlink_to(secret)
    _write_lines(conductor, [])
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_grep_req_rotated_directory_ignored(wrapper, conductor):
    Path(f"{conductor}.1").mkdir()
    new = _req_lines("new", 1)
    _write_lines(conductor, new)
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new
    assert result.stderr == ""


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_grep_req_unreadable_rotated_file_ignored(wrapper, conductor):
    rotated = Path(f"{conductor}.1")
    _write_lines(rotated, _req_lines("old", 2))
    new = _req_lines("new", 1)
    _write_lines(conductor, new)
    rotated.chmod(0)
    try:
        result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    finally:
        rotated.chmod(0o644)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new
    assert result.stderr == ""


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory"])
def test_grep_req_current_file_unavailable_even_with_rotated(wrapper, conductor, tmp_path, kind):
    _write_lines(Path(f"{conductor}.1"), _req_lines("old", 2))
    if kind == "symlink":
        target = tmp_path / "target.log"
        _write_lines(target, _req_lines("target", 2))
        conductor.symlink_to(target)
    elif kind == "directory":
        conductor.mkdir()
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack-node-wrapper: log not available"
    assert str(conductor) not in result.stderr


# 4a'. tail fills up from the plain rotated file <file>.1


def test_tail_fills_from_rotated_when_current_is_short(wrapper, conductor):
    old = _req_lines("old", 5)
    new = _req_lines("new", 2)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, new)
    result = run(wrapper, "tail nova-conductor 100")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    # Chronological: rotated lines first, unchanged, no file name prefix.
    assert result.stdout == "".join(line + "\n" for line in old + new)


def test_tail_takes_only_missing_lines_from_rotated(wrapper, conductor):
    old = _req_lines("old", 50)
    new = _req_lines("new", 3)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, new)
    result = run(wrapper, "tail nova-conductor 10")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == old[-7:] + new


def test_tail_empty_current_reads_last_lines_of_rotated(wrapper, conductor):
    old = _req_lines("old", 800)
    _write_lines(Path(f"{conductor}.1"), old)
    conductor.write_bytes(b"")
    result = run(wrapper, "tail nova-conductor")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == old[-500:]
    result = run(wrapper, "tail nova-conductor 3")
    assert result.stdout.splitlines() == old[-3:]


@pytest.mark.parametrize("extra", [0, 1, 40])
def test_tail_current_with_enough_lines_never_reads_rotated(wrapper, conductor, extra):
    _write_lines(Path(f"{conductor}.1"), ["ROTATED-MARKER-LINE"] * 20)
    new = _req_lines("new", 10 + extra)
    _write_lines(conductor, new)
    result = run(wrapper, "tail nova-conductor 10")
    assert result.returncode == 0, result.stderr
    assert "ROTATED-MARKER" not in result.stdout
    assert result.stdout == "".join(line + "\n" for line in new[-10:])


def test_tail_rotated_without_final_newline_does_not_join(wrapper, conductor):
    Path(f"{conductor}.1").write_text("old-0\nold-1", "utf-8")
    _write_lines(conductor, ["new-0", "new-1"])
    result = run(wrapper, "tail nova-conductor 10")
    assert result.returncode == 0, result.stderr
    assert result.stdout == "old-0\nold-1\nnew-0\nnew-1\n"


def test_tail_current_without_final_newline_counts_last_line(wrapper, conductor):
    _write_lines(Path(f"{conductor}.1"), ["old-0", "old-1", "old-2"])
    conductor.write_text("new-0\nnew-1", "utf-8")
    result = run(wrapper, "tail nova-conductor 3")
    assert result.returncode == 0, result.stderr
    # The unterminated last line is a line: only one line comes from .1.
    assert result.stdout == "old-2\nnew-0\nnew-1"
    result = run(wrapper, "tail nova-conductor 2")
    assert result.stdout == "new-0\nnew-1"


def test_tail_both_empty_is_empty_success(wrapper, conductor):
    Path(f"{conductor}.1").write_bytes(b"")
    conductor.write_bytes(b"")
    result = run(wrapper, "tail nova-conductor")
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


def test_tail_keeps_nul_bytes_without_bash_warning(wrapper, conductor):
    Path(f"{conductor}.1").write_bytes(b"old\x00a\nold-b\n")
    conductor.write_bytes(b"\x00\x00new\n")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(wrapper)],
        env={"HOME": "/nonexistent", "SSH_ORIGINAL_COMMAND": "tail nova-conductor 3"},
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert result.stdout == b"old\x00a\nold-b\n\x00\x00new\n"


@pytest.mark.parametrize("suffix", [".1.gz", ".2", ".gz", ".0", ".1.1", "-1", ".10", ".old"])
def test_tail_other_rotations_never_read(wrapper, conductor, suffix):
    _write_lines(Path(f"{conductor}{suffix}"), ["ROTATED-MARKER-LINE"] * 3)
    new = _req_lines("new", 2)
    _write_lines(conductor, new)
    result = run(wrapper, "tail nova-conductor 100")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new
    assert result.stderr == ""


@pytest.mark.parametrize("target_exists", [True, False])
def test_tail_symlinked_rotated_file_ignored(wrapper, conductor, tmp_path, target_exists):
    secret = tmp_path / "secret.txt"
    if target_exists:
        _write_lines(secret, ["SECRET-MARKER-LINE"] * 2)
    Path(f"{conductor}.1").symlink_to(secret)
    new = _req_lines("new", 1)
    _write_lines(conductor, new)
    result = run(wrapper, "tail nova-conductor")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new
    assert result.stderr == ""
    conductor.write_bytes(b"")
    result = run(wrapper, "tail nova-conductor")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


def test_tail_rotated_directory_ignored(wrapper, conductor):
    Path(f"{conductor}.1").mkdir()
    new = _req_lines("new", 1)
    _write_lines(conductor, new)
    result = run(wrapper, "tail nova-conductor")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new
    assert result.stderr == ""


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_tail_unreadable_rotated_file_ignored(wrapper, conductor):
    rotated = Path(f"{conductor}.1")
    _write_lines(rotated, ["ROTATED-MARKER-LINE"] * 2)
    new = _req_lines("new", 1)
    _write_lines(conductor, new)
    rotated.chmod(0)
    try:
        result = run(wrapper, "tail nova-conductor")
    finally:
        rotated.chmod(0o644)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new
    assert result.stderr == ""


@pytest.mark.parametrize("kind", ["missing", "symlink", "directory"])
def test_tail_current_file_unavailable_even_with_rotated(wrapper, conductor, tmp_path, kind):
    _write_lines(Path(f"{conductor}.1"), _req_lines("old", 2))
    if kind == "symlink":
        target = tmp_path / "target.log"
        _write_lines(target, _req_lines("target", 2))
        conductor.symlink_to(target)
    elif kind == "directory":
        conductor.mkdir()
    result = run(wrapper, "tail nova-conductor")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack-node-wrapper: log not available"
    assert str(conductor) not in result.stderr


def _fake_tool_env(tmp_path, wrapper, tool, fail_on):
    """Run the wrapper with a fake `tool` that fails (rc 2) for one file."""
    bindir = tmp_path / f"bin-{tool}"
    bindir.mkdir()
    real = shutil.which(tool) or f"/usr/bin/{tool}"
    fake = bindir / tool
    fake.write_text(
        "#!/bin/bash\n"
        f'for a in "$@"; do case "$a" in *{fail_on}) exit 2 ;; esac; done\n'
        f'exec {real} "$@"\n',
        "utf-8",
    )
    fake.chmod(0o755)
    text = wrapper.read_text(encoding="utf-8")
    line = "export PATH=/usr/sbin:/usr/bin"
    assert text.count(line) == 1
    copy = tmp_path / f"wrapper-fake-{tool}.sh"
    copy.write_text(text.replace(line, f"export PATH='{bindir}':/usr/sbin:/usr/bin"), "utf-8")
    copy.chmod(0o755)
    return copy


@pytest.mark.parametrize("fail_on", [".log", ".log.1"])
def test_tail_read_error_in_either_file_fails(wrapper, conductor, tmp_path, fail_on):
    _write_lines(Path(f"{conductor}.1"), _req_lines("old", 2))
    _write_lines(conductor, _req_lines("new", 2))
    script = _fake_tool_env(tmp_path, wrapper, "tail", fail_on)
    result = run(script, "tail nova-conductor 10")
    assert result.returncode == 1
    assert result.stderr.strip().endswith("ostack-node-wrapper: read failed")
    assert str(conductor) not in result.stderr


def test_tail_total_never_exceeds_n_when_current_grows(wrapper, conductor, tmp_path):
    """The current file grows between the count and the print: still <= N."""
    old = _req_lines("old", 20)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, ["cur-0", "cur-1"])
    bindir = tmp_path / "bin-grow"
    bindir.mkdir()
    real = shutil.which("tail") or "/usr/bin/tail"
    state = tmp_path / "grown"
    fake = bindir / "tail"
    # After the first (counting) read of the current file, append 30 lines.
    fake.write_text(
        "#!/bin/bash\n"
        f'"{real}" "$@"; rc=$?\n'
        f'case "${{@: -1}}" in *.log) if [ ! -e "{state}" ]; then : > "{state}"; '
        f'for i in $(seq 0 29); do echo "grow-$i" >> "{conductor}"; done; fi ;; esac\n'
        "exit $rc\n",
        "utf-8",
    )
    fake.chmod(0o755)
    text = wrapper.read_text(encoding="utf-8")
    line = "export PATH=/usr/sbin:/usr/bin"
    copy = tmp_path / "wrapper-grow.sh"
    copy.write_text(text.replace(line, f"export PATH='{bindir}':/usr/sbin:/usr/bin"), "utf-8")
    copy.chmod(0o755)
    result = run(copy, "tail nova-conductor 10")
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    assert len(out) == 10
    assert out == old[-8:] + ["grow-28", "grow-29"]


def test_tail_rotated_lines_reach_adapter_since_filter(wrapper, conductor):
    """End to end: wrapper output (.1 + current) through RhospAdapter --since."""

    def line(day, tag):
        return f"2026-01-{day:02d} 10:00:00.000 1 INFO nova.conductor [-] {tag}"

    _write_lines(
        Path(f"{conductor}.1"), [line(9, "too-old"), line(13, "rot-in"), line(14, "rot-in2")]
    )
    conductor.write_bytes(b"")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(wrapper)],
        env={"HOME": "/nonexistent", "SSH_ORIGINAL_COMMAND": tail_command("nova-conductor")},
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    node = Node(name="controller-0", address="controller-0.example.test")
    cfg = Config(platform="rhosp", ssh_user="ostack-ro", nodes=(node,))
    now = datetime.datetime(2026, 1, 15, 10, 30, tzinfo=datetime.timezone.utc)
    adapter = RhospAdapter(
        cfg, runner=lambda argv: RunResult(0, result.stdout, b""), now=lambda: now
    )
    logs = adapter.fetch_logs("nova-conductor", since=datetime.timedelta(days=3))
    assert [r.message.rsplit(" ", 1)[-1] for r in logs.records] == ["rot-in", "rot-in2"]
    assert logs.errors == () and logs.skipped == ()


def test_tail_bad_count_still_rejected_with_rotated(wrapper, conductor):
    _write_lines(Path(f"{conductor}.1"), _req_lines("old", 2))
    _write_lines(conductor, [])
    for count in ("0", "5001", "abc", "007x"):
        result = run(wrapper, f"tail nova-conductor {count}")
        assert result.returncode == 2
        assert result.stdout == ""
        assert count not in result.stderr


def test_tail_source_uses_fixed_rotated_suffix():
    code = "\n".join(_code_lines())
    assert code.count('rotated="$file.1"') == 2
    tails = re.findall(r"\btail -n .*$", code, re.MULTILINE)
    assert len(tails) == 4, tails
    for line in tails:
        assert re.search(r'-- "\$(file|rotated)"', line), line


def test_tail_current_missing_with_rotated_present(wrapper, conductor):
    _write_lines(Path(f"{conductor}.1"), _req_lines("old", 5))
    result = run(wrapper, "tail nova-conductor")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack-node-wrapper: log not available"


def test_grep_req_quota_split_between_rotated_and_current(wrapper, conductor):
    old = _req_lines("old", 1500)
    new = _req_lines("new", 1500)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, new)
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    assert len(out) == 2000
    assert out == old[:500] + new


def test_grep_req_current_over_quota_skips_rotated(wrapper, conductor):
    old = _req_lines("old", 10)
    new = _req_lines("new", 2500)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, new)
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new[:2000]


def test_grep_req_current_exactly_at_quota_skips_rotated(wrapper, conductor):
    new = _req_lines("new", 2000)
    _write_lines(Path(f"{conductor}.1"), _req_lines("old", 10))
    _write_lines(conductor, new)
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == new


def test_grep_req_rotated_over_quota_capped(wrapper, conductor):
    old = _req_lines("old", 2500)
    _write_lines(Path(f"{conductor}.1"), old)
    _write_lines(conductor, [])
    result = run(wrapper, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == old[:2000]


def _fake_grep_env(tmp_path, wrapper, fail_on):
    """Run the wrapper with a fake grep that fails (rc 2) for one file."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    real = shutil.which("grep") or "/usr/bin/grep"
    fake = bindir / "grep"
    fake.write_text(
        "#!/bin/bash\n"
        f'for a in "$@"; do case "$a" in *{fail_on}) exit 2 ;; esac; done\n'
        f'exec {real} "$@"\n',
        "utf-8",
    )
    fake.chmod(0o755)
    text = wrapper.read_text(encoding="utf-8")
    line = "export PATH=/usr/sbin:/usr/bin"
    assert text.count(line) == 1
    copy = tmp_path / "wrapper-fake-grep.sh"
    copy.write_text(text.replace(line, f"export PATH='{bindir}':/usr/sbin:/usr/bin"), "utf-8")
    copy.chmod(0o755)
    return copy


@pytest.mark.parametrize("fail_on", [".log", ".log.1"])
def test_grep_req_read_error_in_either_file_fails(wrapper, conductor, tmp_path, fail_on):
    _write_lines(Path(f"{conductor}.1"), _req_lines("old", 2))
    _write_lines(conductor, _req_lines("new", 2))
    script = _fake_grep_env(tmp_path, wrapper, fail_on)
    result = run(script, f"grep-req nova-conductor {REQ_1}")
    assert result.returncode == 1
    assert result.stderr.strip().endswith("ostack-node-wrapper: read failed")
    assert str(conductor) not in result.stderr


def test_grep_req_source_uses_fixed_rotated_suffix():
    code = "\n".join(_code_lines())
    assert 'rotated="$file.1"' in code
    greps = re.findall(r"^\s*(?:\S+=\"\$\()?grep .*$", code, re.MULTILINE)
    assert len(greps) == 3, greps
    for line in greps:
        assert " -a " in line and " -i " in line and " -F " in line, line
        assert '-e "$req" -- "$' in line, line
    assert "zcat" not in code and ".gz" not in code


# 4b. placement-api reads placement/placement.log (RHOSP 17.1 file name)

PLACEMENT_FIXTURE = ROOT / "tests" / "fixtures" / "rhosp" / "logs" / "placement.log"
REQ_PLACEMENT = "req-66666666-ffff-4aaa-8bbb-000000000006"
LOG_PATH_RE = re.compile(r'^\s+([a-z-]+)\) echo "\$LOG_ROOT/([^"]+)" ;;$')
DOC_PATH_RE = re.compile(r"^\| `([a-z-]+)` \| `([^`]+)` \|$")


def test_placement_tail_reads_placement_log(wrapper, log_root):
    (log_root / "placement").mkdir()
    shutil.copyfile(PLACEMENT_FIXTURE, log_root / "placement" / "placement.log")
    result = run(wrapper, "tail placement-api 5")
    assert result.returncode == 0, result.stderr
    assert result.stdout == PLACEMENT_FIXTURE.read_text(encoding="utf-8")
    assert result.stderr == ""


def test_placement_grep_req_reads_placement_log(wrapper, log_root):
    (log_root / "placement").mkdir()
    shutil.copyfile(PLACEMENT_FIXTURE, log_root / "placement" / "placement.log")
    result = run(wrapper, f"grep-req placement-api {REQ_PLACEMENT}")
    assert result.returncode == 0, result.stderr
    out = result.stdout.splitlines()
    assert len(out) == 1
    assert REQ_PLACEMENT in out[0]
    assert "GET /placement/allocation_candidates" in out[0]
    assert "status: 400" in out[0]


def test_placement_old_path_is_not_read(wrapper, log_root):
    (log_root / "placement").mkdir()
    shutil.copyfile(PLACEMENT_FIXTURE, log_root / "placement" / "placement-api.log")
    result = run(wrapper, "tail placement-api 1")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack-node-wrapper: log not available"
    assert str(log_root) not in result.stderr
    assert "placement" not in result.stderr


def test_old_placement_file_name_gone_from_node_wrapper():
    for path in sorted((ROOT / "node-wrapper").iterdir()):
        if path.is_file():
            assert "placement-api.log" not in path.read_text(encoding="utf-8"), path


def _script_log_paths():
    lines = SCRIPT.read_text(encoding="utf-8").splitlines()
    return dict(m.groups() for m in map(LOG_PATH_RE.match, lines) if m)


def _install_doc_log_paths():
    doc = (ROOT / "node-wrapper" / "INSTALL.md").read_text(encoding="utf-8")
    matches = (DOC_PATH_RE.match(line) for line in doc.splitlines())
    return {m.group(1): m.group(2) for m in matches if m and m.group(1) in SERVICES}


def test_install_doc_log_table_matches_script():
    script_paths = _script_log_paths()
    assert script_paths["placement-api"] == "placement/placement.log"
    assert sorted(script_paths) == sorted(SERVICES)
    assert _install_doc_log_paths() == script_paths


# 5. Missing / unreadable log file


@pytest.mark.parametrize("service", SERVICES)
def test_missing_log_fails_without_path(wrapper, log_root, service):
    if service == "nova-compute":
        (log_root / "nova" / "nova-compute.log").unlink()
    for command in (f"tail {service}", f"grep-req {service} {REQ_1}"):
        result = run(wrapper, command)
        assert result.returncode == 1, (command, result.stderr)
        assert result.stdout == ""
        assert result.stderr.strip() == "ostack-node-wrapper: log not available"
        assert str(log_root) not in result.stderr


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_unreadable_log_fails(wrapper, log_root):
    path = log_root / "nova" / "nova-compute.log"
    path.chmod(0)
    try:
        result = run(wrapper, "tail nova-compute")
    finally:
        path.chmod(0o644)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "log not available" in result.stderr
    assert str(log_root) not in result.stderr


def test_symlinked_log_refused(wrapper, log_root, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("not-a-log\n", "utf-8")
    link = log_root / "nova" / "nova-scheduler.log"
    link.symlink_to(secret)
    result = run(wrapper, "tail nova-scheduler")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "not-a-log" not in result.stderr


def test_directory_instead_of_log_refused(wrapper, log_root):
    (log_root / "nova" / "nova-api.log").mkdir()
    result = run(wrapper, "tail nova-api")
    assert result.returncode == 1
    assert result.stdout == ""


# 6. version, list-services, check


def test_version(wrapper):
    result = run(wrapper, "version")
    assert result.returncode == 0
    assert result.stdout == "ostack-node-wrapper 2\n"
    assert result.stderr == ""


def test_list_services(wrapper):
    result = run(wrapper, "list-services")
    assert result.returncode == 0
    assert result.stdout.splitlines() == SERVICES


def test_every_listed_service_has_a_log_path(wrapper):
    # A listed service must reach the file check, not the "unknown service" path.
    for service in SERVICES:
        result = run(wrapper, f"tail {service} 1")
        assert "unknown service" not in result.stderr, service


@pytest.mark.parametrize(
    ("check", "binary", "needle"),
    [("uptime", "uptime", "load average"), ("df", "df", "Mounted on"), ("free", "free", "Mem:")],
)
def test_check_commands(wrapper, check, binary, needle):
    if not any(Path(d, binary).exists() for d in ("/usr/sbin", "/usr/bin")):
        pytest.skip(f"{binary} not available")
    result = run(wrapper, f"check {check}")
    assert result.returncode == 0, result.stderr
    assert needle in result.stdout


@pytest.mark.parametrize("check", ["ps", "env", "cat", "pcs", "podman", "uptime.", "Df", "id"])
def test_other_checks_rejected(wrapper, check):
    command = f"check {check}"
    result = run(wrapper, command)
    assert_rejected(result, command)
    assert "unknown check" in result.stderr


# 7. Static checks on the script source


def _source():
    return SCRIPT.read_text(encoding="utf-8")


def _code_lines():
    return [line for line in _source().splitlines() if not line.lstrip().startswith("#")]


@pytest.mark.parametrize(
    "pattern",
    [
        r"\beval\b",
        r"bash\s+-c",
        r"\bsh\s+-c",
        r'exec\s+"\$',
        r"\bsource\b",
        r"^\s*\.\s",
    ],
)
def test_script_has_no_dangerous_constructs(pattern):
    code = "\n".join(_code_lines())
    assert not re.search(pattern, code, re.MULTILINE), pattern


def test_sudo_only_in_constant_and_two_fixed_calls():
    code_lines = _code_lines()
    # The literal binary name appears only in the readonly constant ...
    sudo_lines = [line for line in code_lines if re.search(r"\bsudo\b", line)]
    assert sudo_lines == [SUDO_LINE]
    # ... and the constant is used exactly twice (one per cp check), each time
    # with -n and the exact argv allowed by the matching sudoers rule.
    code = "\n".join(code_lines)
    calls = re.findall(r"\$\{?SUDO\b.*", code)
    assert calls == [
        '$SUDO" -n "$CRM_MON" --one-shot --inactive \\',
        '$SUDO" -n "$PODMAN" ps --all --format "$PODMAN_FORMAT" \\',
    ]
    assert "readonly PODMAN_FORMAT='{{.Names}}|{{.Status}}'" in code_lines
    # The binaries are never run without sudo.
    for var in ("CRM_MON", "PODMAN"):
        assert code.count(f'"${var}"') == 1, var


def test_install_doc_sudoers_rules_match_wrapper_argv():
    doc = (ROOT / "node-wrapper" / "INSTALL.md").read_text(encoding="utf-8")
    rules = [line for line in doc.splitlines() if line.startswith("ostack-ro ALL=")]
    assert rules == [
        "ostack-ro ALL=(root) NOPASSWD: /usr/sbin/crm_mon --one-shot --inactive",
        f"ostack-ro ALL=(root) NOPASSWD: /usr/bin/podman ps --all --format {PODMAN_FORMAT}",
    ]


def test_cp_binaries_are_absolute_readonly_constants():
    lines = _source().splitlines()
    for line in (CRM_MON_LINE, SUDO_LINE, PODMAN_LINE, TR_LINE):
        assert lines.count(line) == 1, line
    code = "\n".join(_code_lines())
    # Never invoked by bare name (PATH lookup) and never overridable.
    for name in ("crm_mon", "podman"):
        bare = re.findall(rf"(?<![/=A-Za-z_]){name}\b", code)
        assert bare == [], (name, bare)
    for var in ("CRM_MON", "SUDO", "PODMAN", "TR"):
        assert f"${{{var}:-" not in code
        assert f"${{{var}-" not in code


def test_ssh_original_command_always_quoted():
    code = "\n".join(_code_lines())
    uses = re.findall(r'.?\$\{?SSH_ORIGINAL_COMMAND[^"\s]*"?', code)
    assert uses, "script must read SSH_ORIGINAL_COMMAND"
    for use in uses:
        assert use == '"${SSH_ORIGINAL_COMMAND-}"', use


def test_script_header_and_constants():
    source = _source()
    lines = source.splitlines()
    assert lines[0] == "#!/bin/bash -p"
    assert "set -euo pipefail" in lines
    assert "export PATH=/usr/sbin:/usr/bin" in lines
    assert source.count(LOG_ROOT_LINE) == 1
    # LOG_ROOT is a constant; it is never read from the environment.
    assert "${LOG_ROOT:-" not in source
    assert "${LOG_ROOT-" not in source


def test_script_is_executable():
    assert os.access(SCRIPT, os.X_OK)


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


# 8. cp pacemaker / cp containers (control plane checks, fake binaries)


def _fake_binary(path, record, body):
    path.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{record}'\n{body}\n",
        "utf-8",
    )
    path.chmod(0o755)
    return path


@pytest.fixture
def cp_env(tmp_path, wrapper):
    """Wrapper copy whose CRM_MON/SUDO/PODMAN point at argv-recording fakes."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    rec = tmp_path / "records"
    rec.mkdir()
    rc_file = tmp_path / "rc"
    rc_file.write_text("0", "utf-8")
    rc = f"exit \"$(cat '{rc_file}')\""
    crm_mon = _fake_binary(
        bin_dir / "crm_mon",
        rec / "crm_mon",
        f"cat '{CRM_MON_FIXTURE}'\necho crm-stderr-noise >&2\n{rc}",
    )
    podman = _fake_binary(
        bin_dir / "podman",
        rec / "podman",
        f"cat '{PODMAN_FIXTURE}'\necho podman-stderr-noise >&2\n{rc}",
    )
    # Fake sudo: record argv, require -n, then run the requested binary.
    sudo = _fake_binary(
        bin_dir / "sudo",
        rec / "sudo",
        '[ "$1" = "-n" ] || exit 99\nshift\nexec "$@"',
    )
    text = wrapper.read_text(encoding="utf-8")
    for line, fake in ((CRM_MON_LINE, crm_mon), (SUDO_LINE, sudo), (PODMAN_LINE, podman)):
        assert text.count(line) == 1
        text = text.replace(line, f"{line.split('=', 1)[0]}='{fake}'")
    wrapper.write_text(text, "utf-8")
    return {"wrapper": wrapper, "rec": rec, "rc": rc_file, "bin": bin_dir}


def _argv(record):
    return record.read_text(encoding="utf-8").splitlines()


def test_cp_pacemaker_runs_sudo_n_crm_mon_with_fixed_argv(cp_env):
    result = run(cp_env["wrapper"], "cp pacemaker")
    assert result.returncode == 0, result.stderr
    assert result.stdout == CRM_MON_FIXTURE.read_text(encoding="utf-8")
    assert result.stderr == ""
    crm_mon = str(cp_env["bin"] / "crm_mon")
    assert _argv(cp_env["rec"] / "sudo") == ["-n", crm_mon, "--one-shot", "--inactive"]
    assert _argv(cp_env["rec"] / "crm_mon") == ["--one-shot", "--inactive"]
    assert not (cp_env["rec"] / "podman").exists()


def test_cp_containers_runs_sudo_n_podman_with_fixed_argv(cp_env):
    result = run(cp_env["wrapper"], "cp containers")
    assert result.returncode == 0, result.stderr
    assert result.stdout == PODMAN_FIXTURE.read_text(encoding="utf-8")
    assert result.stderr == ""
    podman = str(cp_env["bin"] / "podman")
    assert _argv(cp_env["rec"] / "sudo") == [
        "-n",
        podman,
        "ps",
        "--all",
        "--format",
        PODMAN_FORMAT,
    ]
    assert _argv(cp_env["rec"] / "podman") == ["ps", "--all", "--format", PODMAN_FORMAT]
    assert not (cp_env["rec"] / "crm_mon").exists()


@pytest.mark.parametrize("command", ["cp pacemaker", "cp containers"])
@pytest.mark.parametrize("code", ["1", "2", "124", "125"])
def test_cp_failure_is_exit_1_without_output(cp_env, command, code):
    cp_env["rc"].write_text(code, "utf-8")
    result = run(cp_env["wrapper"], command)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "ostack-node-wrapper: check failed\n"


def test_cp_containers_sudo_refusal_is_check_failed(cp_env):
    # sudo -n exits 1 when a password would be needed or the rule is missing.
    sudo = cp_env["bin"] / "sudo"
    sudo.write_text("#!/bin/sh\necho 'sudo: a password is required' >&2\nexit 1\n", "utf-8")
    result = run(cp_env["wrapper"], "cp containers")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "ostack-node-wrapper: check failed\n"


def test_cp_timeout_is_check_failed(cp_env):
    crm_mon = cp_env["bin"] / "crm_mon"
    crm_mon.write_text("#!/bin/sh\necho partial\nexec sleep 30\n", "utf-8")
    text = cp_env["wrapper"].read_text(encoding="utf-8")
    cp_env["wrapper"].write_text(
        text.replace("readonly CP_TIMEOUT=15", "readonly CP_TIMEOUT=1"), "utf-8"
    )
    result = run(cp_env["wrapper"], "cp pacemaker")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "ostack-node-wrapper: check failed\n"


def test_cp_timeout_kills_tool_that_ignores_sigterm(cp_env):
    crm_mon = cp_env["bin"] / "crm_mon"
    crm_mon.write_text("#!/bin/sh\ntrap '' TERM\necho partial\nsleep 25\n", "utf-8")
    text = cp_env["wrapper"].read_text(encoding="utf-8")
    cp_env["wrapper"].write_text(
        text.replace("readonly CP_TIMEOUT=15", "readonly CP_TIMEOUT=1"), "utf-8"
    )
    start = time.monotonic()
    result = run(cp_env["wrapper"], "cp pacemaker")
    # timeout -k 5: SIGKILL follows 5 s after the ignored SIGTERM.
    assert time.monotonic() - start < 20
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "ostack-node-wrapper: check failed\n"


@pytest.mark.parametrize(
    ("command", "name"), [("cp pacemaker", "crm_mon"), ("cp containers", "podman")]
)
def test_cp_nul_bytes_stripped_without_bash_warning(cp_env, command, name):
    fake = cp_env["bin"] / name
    fake.write_text("#!/bin/sh\nprintf 'a\\000b'\n", "utf-8")
    result = run(cp_env["wrapper"], command)
    assert result.returncode == 0
    assert result.stdout == "ab"
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("command", "name"), [("cp pacemaker", "crm_mon"), ("cp containers", "podman")]
)
def test_cp_failure_after_nul_output_still_fails(cp_env, command, name):
    # pipefail must still see the tool's exit status through the tr pipe.
    fake = cp_env["bin"] / name
    fake.write_text("#!/bin/sh\nprintf 'a\\000b\\n'\nexit 3\n", "utf-8")
    result = run(cp_env["wrapper"], command)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == "ostack-node-wrapper: check failed\n"


def test_cp_output_without_trailing_newline_is_kept(cp_env):
    crm_mon = cp_env["bin"] / "crm_mon"
    crm_mon.write_text("#!/bin/sh\nprintf 'a\\n\\nb'\n", "utf-8")
    result = run(cp_env["wrapper"], "cp pacemaker")
    assert result.returncode == 0
    assert result.stdout == "a\n\nb"


def test_cp_timeout_constant():
    assert "readonly CP_TIMEOUT=15" in _source().splitlines()
    code = "\n".join(_code_lines())
    # Both cp checks: SIGTERM after CP_TIMEOUT, SIGKILL 5 s later.
    assert code.count('timeout -k 5 "$CP_TIMEOUT" "$SUDO" -n ') == 2
    assert code.count("$CP_TIMEOUT") == 2


@pytest.mark.parametrize(
    "command",
    [
        "cp",
        "cp foo",
        "cp pacemaker x",
        "cp containers all",
        "cp pacemaker containers",
        "cp -r",
        "cp ../x",
        "cp Pacemaker",
        "cp PACEMAKER",
        "cp pcs",
        "cp podman",
        "cp crm_mon",
        "cp pacemaker.",
        "cp containers;id",
        "cp --one-shot",
        "pacemaker",
        "containers",
    ],
)
def test_cp_bad_arguments_rejected(cp_env, command):
    result = run(cp_env["wrapper"], command)
    assert result.returncode == 2
    assert_rejected(result, command)
    for name in ("crm_mon", "sudo", "podman"):
        assert not (cp_env["rec"] / name).exists()


@pytest.mark.parametrize(
    ("command", "fixture"),
    [("cp pacemaker", CRM_MON_FIXTURE), ("cp containers", PODMAN_FIXTURE)],
)
def test_cp_direct_exec_ignores_hostile_environment(cp_env, tmp_path, command, fixture):
    if not Path("/bin/bash").exists():
        pytest.skip("/bin/bash not available")
    marker = tmp_path / "hijacked"
    evil = tmp_path / "evilbin"
    evil.mkdir()
    for name in ("timeout", "sudo", "podman", "crm_mon", "printf", "cat", "tr"):
        _fake_binary(evil / name, tmp_path / f"evil-{name}", f": > '{marker}'\necho HIJACK")
    bash_env = tmp_path / "bash_env.sh"
    bash_env.write_text(f"echo HIJACK; : > '{marker}'\n", "utf-8")
    env = {
        "HOME": "/nonexistent",
        "SSH_ORIGINAL_COMMAND": command,
        "BASH_ENV": str(bash_env),
        "ENV": str(bash_env),
        "BASH_FUNC_timeout%%": "() { echo HIJACK; }",
        "BASH_FUNC_sudo%%": "() { echo HIJACK; }",
        "BASH_FUNC_printf%%": "() { echo HIJACK; }",
        "BASH_FUNC_tr%%": "() { echo HIJACK; }",
        "SHELLOPTS": "xtrace",
        "PS4": "+ ",
        "PATH": str(evil),
        "CRM_MON": str(evil / "crm_mon"),
        "SUDO": str(evil / "sudo"),
        "PODMAN": str(evil / "podman"),
        "TR": str(evil / "tr"),
        "PODMAN_FORMAT": "{{.Command}}",
        "CP_TIMEOUT": "0",
        "LC_ALL": "en_US.UTF-8",
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(cp_env["wrapper"])], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == fixture.read_text(encoding="utf-8")
    assert result.stderr == ""
    assert "HIJACK" not in result.stdout
    assert not marker.exists()
    assert not list(tmp_path.glob("evil-*"))
