"""Tests for node-wrapper/ostack-node-wrapper.sh (SSH ForceCommand wrapper).

The script is run with bash through subprocess with argument lists (never a
shell string) on a temporary copy whose LOG_ROOT constant points at a
temporary directory filled with fixture copies.
"""

import os
import re
import shutil
import subprocess  # nosec B404 - test runs a local script with fixed argv
from pathlib import Path

import pytest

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
]

REQ_1 = "req-11111111-aaaa-4bbb-8ccc-000000000001"
REQ_3 = "req-33333333-cccc-4ddd-8eee-000000000003"
REQ_NONE = "req-99999999-ffff-4fff-8fff-000000000009"
KEYWORDS = {"tail", "check", "grep-req", "uptime", "version", "list-services"}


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
    assert result.stdout == "ostack-node-wrapper 1\n"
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
        r"\bsudo\b",
        r'exec\s+"\$',
        r"\bsource\b",
        r"^\s*\.\s",
    ],
)
def test_script_has_no_dangerous_constructs(pattern):
    code = "\n".join(_code_lines())
    assert not re.search(pattern, code, re.MULTILINE), pattern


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
        pytest.skip("shellcheck not installed")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [shellcheck, "-s", "bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
