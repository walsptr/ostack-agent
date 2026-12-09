"""Tests for runtime/install.sh (one-run install flow, steps 1, 4, 5, 6, 7).

The script is copied into a temporary ``runtime`` directory together with fake
child scripts (``setup-runtime-user.sh``, ``create-reader-credential.sh``,
``write-agent-config.sh``, ``write-agent-ssh-trust.sh``) that log their argv,
whether stdin is a terminal and whether ``OS_AUTH_URL`` is set, and exit with
a configured code. Fakes for ``sudo``, ``id`` and ``getent`` come first in
PATH. The fake ``sudo`` runs ``-n -- <script> ...`` (step 1) and only logs the
doctor ``runuser`` command (step 6), printing one fake doctor line. The real
child scripts are never run.
"""

import json
import os
import pty
import re
import shutil
import stat
import subprocess  # nosec B404 - test runs a local script with fixed argv
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "install.sh"
RAW = SCRIPT.read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
BASH = shutil.which("bash") or "/bin/bash"
SECRET = "FAKE-arg-0042"  # noqa: S105 - fake value, must never be echoed
CHILDREN = (
    "setup-runtime-user.sh",
    "create-reader-credential.sh",
    "write-agent-config.sh",
    "write-agent-ssh-trust.sh",
)
USAGE_LINE = "install: invalid arguments (see --help)\n"
DOCTOR_LINE = "doctor: 9 pass, 0 warn, 0 fail (fake)\n"
NEXT_STEPS = (
    "== step 7: next steps ==\n"
    "As ostack-agent (open a shell with: sudo runuser -l ostack-agent), log in to the\n"
    "provider and start the agent:\n"
    "    source ~/venv/bin/activate\n"
    "    ostack-agent login\n"
    "    ostack-agent\n"
)

pytestmark = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)

_FAKE_COMMON = """\
import json, os, sys
STATE = os.environ["FAKE_STATE"]
def log(entry):
    with open(os.path.join(STATE, "log"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\\n")
def flag(name):
    return os.path.exists(os.path.join(STATE, name))
def value(name, default):
    path = os.path.join(STATE, name)
    if not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()
"""

DOCTOR_PREFIX = ["-n", "/usr/sbin/runuser", "-u", "ostack-agent", "--", "/usr/bin/env", "-i"]

FAKE_BIN = {
    "sudo": f"""
args = sys.argv[1:]
log({{"cmd": "sudo", "argv": args}})
if flag("sudo_deny"):
    sys.stderr.write("sudo: a password is required\\n")
    sys.exit(1)
if args[:2] == ["-n", "--"]:
    os.execv(args[2], args[2:])
if args[:7] == {DOCTOR_PREFIX!r}:
    sys.stdout.write({DOCTOR_LINE!r})
    sys.exit(int(value("doctor_rc", "0")))
sys.exit(97)
""",
    "id": """
log({"cmd": "id", "argv": sys.argv[1:]})
if sys.argv[1:] == ["-u"]:
    print(value("uid", "1000"))
elif sys.argv[1:] == ["-un"]:
    print(value("uname", "stack"))
else:
    sys.exit(1)
""",
    "getent": """
log({"cmd": "getent", "argv": sys.argv[1:]})
if sys.argv[1:] == ["passwd", "ostack-agent"] and not flag("no_user"):
    print("ostack-agent:x:1500:1500:OStack Agent:" + value("home", "") + ":/bin/bash")
else:
    sys.exit(2)
""",
}

FAKE_CHILD = """
name = os.path.basename(sys.argv[0])
log({"cmd": name, "argv": sys.argv[1:], "stdin_tty": os.isatty(0),
     "os_auth_url": "OS_AUTH_URL" in os.environ, "cwd": os.getcwd()})
sys.exit(int(value(name + "_rc", "0")))
"""


def _write_exec(path, text, mode=0o755):
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


class Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.state = tmp_path / "fake"
        self.runtime = tmp_path / "runtime"
        self.cwd = tmp_path / "cwd"
        self.home = tmp_path / "agent-home"
        for path in (self.bin, self.state, self.runtime, self.cwd, self.home):
            path.mkdir()
        self.bin.chmod(0o755)
        self.runtime.chmod(0o755)
        self.script = self.runtime / "install.sh"
        _write_exec(self.script, RAW)
        for name, text in FAKE_BIN.items():
            _write_exec(self.bin / name, f"#!{sys.executable}\n{_FAKE_COMMON}{text}")
        for name in CHILDREN:
            _write_exec(self.runtime / name, f"#!{sys.executable}\n{_FAKE_COMMON}{FAKE_CHILD}")
        self.set("home", str(self.home))
        self.path = f"{self.bin}:/usr/bin:/bin"

    def set(self, name, value="1"):
        (self.state / name).write_text(value + "\n", encoding="utf-8")

    def _env(self, env, drop=()):
        full = {
            "PATH": self.path,
            "FAKE_STATE": str(self.state),
            "OS_AUTH_URL": "https://keystone.example.test:13000",
        }
        full.update(env or {})
        for key in drop:
            full.pop(key, None)
        return full

    def run(self, *args, env=None, drop=(), script=None):
        return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, str(script or self.script), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=self._env(env, drop),
            cwd=str(self.cwd),
        )

    def run_tty(self, *args):
        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
                [BASH, str(self.script), *args],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._env(None),
                cwd=str(self.cwd),
            )
        finally:
            os.close(slave)
        try:
            out, err = proc.communicate(timeout=60)
        finally:
            os.close(master)
        return subprocess.CompletedProcess(
            proc.args, proc.returncode, out.decode("utf-8"), err.decode("utf-8")
        )

    def log(self):
        path = self.state / "log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def calls(self, cmd):
        return [entry["argv"] for entry in self.log() if entry["cmd"] == cmd]

    def children(self):
        """Child scripts and the doctor, in the order they ran."""
        out = []
        for entry in self.log():
            if entry["cmd"] in CHILDREN:
                out.append(entry["cmd"])
            elif entry["cmd"] == "sudo" and entry["argv"][:7] == DOCTOR_PREFIX:
                out.append("doctor")
        return out

    def doctor_argv(self):
        return [argv for argv in self.calls("sudo") if argv[:7] == DOCTOR_PREFIX]


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def _doctor_call(env):
    return DOCTOR_PREFIX + [
        f"HOME={env.home}",
        "PATH=/usr/bin:/bin",
        "LANG=C.UTF-8",
        f"{env.home}/venv/bin/ostack-agent",
        "doctor",
    ]


ALL = [
    "setup-runtime-user.sh",
    "create-reader-credential.sh",
    "write-agent-config.sh",
    "write-agent-ssh-trust.sh",
    "doctor",
]


# --- success -----------------------------------------------------------------


def test_success_order_and_output(env):
    result = env.run()
    assert result.returncode == 0, result.stderr
    assert env.children() == ALL
    assert result.stdout == (
        "== step 1: runtime user ==\n"
        "== step 4: reader credential ==\n"
        "== step 5: agent config and ssh trust ==\n"
        "== step 6: doctor ==\n" + DOCTOR_LINE + NEXT_STEPS
    )
    assert result.stderr == ""


def test_exact_argv_without_options(env):
    result = env.run()
    assert result.returncode == 0, result.stderr
    sudo = env.calls("sudo")
    assert sudo == [["-n", "--", str(env.runtime / "setup-runtime-user.sh")], _doctor_call(env)]
    assert env.calls("setup-runtime-user.sh") == [[]]
    assert env.calls("create-reader-credential.sh") == [[]]
    assert env.calls("write-agent-config.sh") == [[]]
    assert env.calls("write-agent-ssh-trust.sh") == [[]]
    assert env.calls("getent") == [["passwd", "ostack-agent"]]


def test_options_are_passed_on(env):
    inv = "/home/stack/overcloud-deploy/overcloud/tripleo-ansible-inventory.yaml"
    result = env.run(
        "--dedicated-user",
        "reader-project",
        "--expires-in-days",
        "7",
        "--inventory",
        inv,
        "--force",
        "--claude-version",
        "1.2.3",
    )
    assert result.returncode == 0, result.stderr
    assert env.calls("sudo")[0] == [
        "-n",
        "--",
        str(env.runtime / "setup-runtime-user.sh"),
        "--claude-version",
        "1.2.3",
    ]
    assert env.calls("setup-runtime-user.sh") == [["--claude-version", "1.2.3"]]
    assert env.calls("create-reader-credential.sh") == [
        ["--dedicated-user", "reader-project", "--expires-in-days", "7"]
    ]
    assert env.calls("write-agent-config.sh") == [["--inventory", inv, "--force"]]
    assert env.calls("write-agent-ssh-trust.sh") == [["--inventory", inv]]
    for word in ("reader-project", inv, "1.2.3"):
        assert word not in result.stdout + result.stderr


def test_claude_binary_is_passed_on(env):
    result = env.run("--claude-binary", "/opt/claude/claude")
    assert result.returncode == 0, result.stderr
    assert env.calls("setup-runtime-user.sh") == [["--claude-binary", "/opt/claude/claude"]]
    assert "/opt/claude" not in result.stdout + result.stderr


def test_option_order_does_not_matter(env):
    result = env.run("--expires-in-days", "3", "--force", "--dedicated-user", "p1")
    assert result.returncode == 0, result.stderr
    assert env.calls("create-reader-credential.sh") == [
        ["--dedicated-user", "p1", "--expires-in-days", "3"]
    ]
    assert env.calls("write-agent-config.sh") == [["--force"]]


def test_stdin_only_passed_to_step_5(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    tty = {e["cmd"]: e["stdin_tty"] for e in env.log() if e["cmd"] in CHILDREN}
    assert tty == {
        "setup-runtime-user.sh": False,
        "create-reader-credential.sh": False,
        "write-agent-config.sh": True,
        "write-agent-ssh-trust.sh": True,
    }


def test_children_run_from_root_dir_with_operator_env(env):
    result = env.run()
    assert result.returncode == 0, result.stderr
    for entry in env.log():
        if entry["cmd"] in CHILDREN:
            assert entry["cwd"] == "/"
    (cred,) = [e for e in env.log() if e["cmd"] == "create-reader-credential.sh"]
    assert cred["os_auth_url"] is True


def test_doctor_runs_with_clean_env(env):
    result = env.run(
        env={
            "OSTACK_AGENT_SESSION": "1",
            "CLAUDECODE": "1",
            "OS_PASSWORD": SECRET,
            "OS_CLOUD": "overcloud",
        }
    )
    # The nesting guard variables reach install.sh itself; it never passes
    # them to the doctor.
    assert result.returncode == 0, result.stderr
    (argv,) = env.doctor_argv()
    assert argv == _doctor_call(env)
    text = json.dumps(argv)
    for word in ("OS_", "OSTACK_AGENT_SESSION", "CLAUDECODE", SECRET):
        assert word not in text


def test_symlinked_script_finds_children_next_to_target(env, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    link = other / "install.sh"
    link.symlink_to(env.script)
    result = env.run(script=link)
    assert result.returncode == 0, result.stderr
    assert env.children() == ALL


# --- skips -------------------------------------------------------------------


def test_skip_credential(env):
    result = env.run("--skip-credential", drop=("OS_AUTH_URL",))
    assert result.returncode == 0, result.stderr
    assert env.children() == [
        "setup-runtime-user.sh",
        "write-agent-config.sh",
        "write-agent-ssh-trust.sh",
        "doctor",
    ]
    assert "== step 4: reader credential (skipped) ==\n" in result.stdout
    assert "== step 4: reader credential ==\n" not in result.stdout


def test_skip_config(env):
    result = env.run("--skip-config")
    assert result.returncode == 0, result.stderr
    assert env.children() == ["setup-runtime-user.sh", "create-reader-credential.sh", "doctor"]
    assert "== step 5: agent config and ssh trust (skipped) ==\n" in result.stdout


def test_skip_both(env):
    result = env.run("--skip-config", "--skip-credential")
    assert result.returncode == 0, result.stderr
    assert env.children() == ["setup-runtime-user.sh", "doctor"]
    assert result.stdout == (
        "== step 1: runtime user ==\n"
        "== step 4: reader credential (skipped) ==\n"
        "== step 5: agent config and ssh trust (skipped) ==\n"
        "== step 6: doctor ==\n" + DOCTOR_LINE + NEXT_STEPS
    )


def test_skipped_children_are_not_required(env):
    (env.runtime / "create-reader-credential.sh").unlink()
    (env.runtime / "write-agent-config.sh").unlink()
    (env.runtime / "write-agent-ssh-trust.sh").unlink()
    result = env.run("--skip-config", "--skip-credential")
    assert result.returncode == 0, result.stderr


# --- failures ----------------------------------------------------------------

FAILS = [
    ("setup-runtime-user.sh", 1, "runtime user", []),
    ("create-reader-credential.sh", 4, "reader credential", ["setup-runtime-user.sh"]),
    (
        "write-agent-config.sh",
        5,
        "agent config and ssh trust",
        ["setup-runtime-user.sh", "create-reader-credential.sh"],
    ),
    (
        "write-agent-ssh-trust.sh",
        5,
        "agent config and ssh trust",
        ["setup-runtime-user.sh", "create-reader-credential.sh", "write-agent-config.sh"],
    ),
]


@pytest.mark.parametrize(("child", "step", "name", "before"), FAILS)
@pytest.mark.parametrize(("rc", "expected"), [(1, 1), (2, 2), (3, 1), (126, 1), (255, 1)])
def test_child_failure_stops(env, child, step, name, before, rc, expected):
    env.set(child + "_rc", str(rc))
    result = env.run()
    assert result.returncode == expected
    assert env.children() == [*before, child]
    assert result.stderr == f"install: step {step} ({name}) failed\n"
    assert "== step 7" not in result.stdout


def test_sudo_denied_fails_step_1(env):
    env.set("sudo_deny")
    result = env.run()
    assert result.returncode == 1
    assert env.children() == []
    assert result.stderr.endswith("install: step 1 (runtime user) failed\n")


@pytest.mark.parametrize("rc", ["1", "2", "3"])
def test_doctor_failure(env, rc):
    env.set("doctor_rc", rc)
    result = env.run()
    assert result.returncode == 1
    assert env.children() == ALL
    assert result.stderr == "install: doctor reported FAIL\n"
    assert "== step 7" not in result.stdout


def test_missing_agent_user_before_doctor(env):
    env.set("no_user")
    result = env.run()
    assert result.returncode == 1
    assert env.children() == ALL[:-1]
    assert result.stderr == "install: user ostack-agent does not exist\n"


@pytest.mark.parametrize("value", ["", None])
def test_os_auth_url_missing(env, value):
    if value is None:
        result = env.run(drop=("OS_AUTH_URL",))
    else:
        result = env.run(env={"OS_AUTH_URL": value})
    assert result.returncode == 1
    assert env.children() == ["setup-runtime-user.sh"]
    assert result.stderr == (
        "install: OS_AUTH_URL is not set; run 'source ~/overcloudrc' first "
        "(or use --skip-credential)\n"
    )
    assert result.stdout.endswith("== step 4: reader credential ==\n")


# --- users -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("uid", "uname", "message"),
    [
        ("0", "root", "must not be run as root; run it as the stack user"),
        ("1500", "ostack-agent", "must not be run as ostack-agent; run it as the stack user"),
        ("1001", "admin", "must be run as the stack user"),
        ("1002", "stackx", "must be run as the stack user"),
    ],
)
def test_wrong_user(env, uid, uname, message):
    env.set("uid", uid)
    env.set("uname", uname)
    result = env.run()
    assert result.returncode == 2
    assert result.stderr == f"install: {message}\n"
    assert result.stdout == ""
    assert env.children() == []
    assert env.calls("sudo") == []
    assert "admin" not in result.stderr
    assert "stackx" not in result.stderr


# --- usage errors --------------------------------------------------------------

USAGE_CASES = [
    [SECRET],
    ["--yes"],
    ["-y"],
    ["--skip-credential", "--skip-credential"],
    ["--skip-config", "--skip-config"],
    ["--force", "--force"],
    ["--dedicated-user", SECRET, "--dedicated-user", SECRET],
    ["--expires-in-days", "3", "--expires-in-days", SECRET],
    ["--inventory", "/" + SECRET, "--inventory", "/" + SECRET],
    ["--claude-binary", "/" + SECRET, "--claude-binary", "/" + SECRET],
    ["--claude-version", SECRET, "--claude-version", SECRET],
    ["--dedicated-user"],
    ["--expires-in-days"],
    ["--inventory"],
    ["--claude-binary"],
    ["--claude-version"],
    ["--skip-credential", "--dedicated-user", SECRET],
    ["--dedicated-user", SECRET, "--skip-credential"],
    ["--skip-credential", "--expires-in-days", SECRET],
    ["--skip-config", "--inventory", "/" + SECRET],
    ["--skip-config", "--force"],
    ["--claude-binary", "/" + SECRET, "--claude-version", SECRET],
    ["--" + SECRET],
]


@pytest.mark.parametrize("args", USAGE_CASES)
def test_usage_errors(env, args):
    result = env.run(*args)
    assert result.returncode == 2
    assert result.stderr == USAGE_LINE
    assert result.stdout == ""
    assert env.log() == []
    assert SECRET not in result.stdout + result.stderr


def test_relative_inventory(env):
    result = env.run("--inventory", SECRET)
    assert result.returncode == 2
    assert result.stderr == 'install: --inventory needs an absolute path, e.g. "$PWD/<file>"\n'
    assert env.log() == []


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help(env, flag):
    result = env.run(flag)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: install.sh ")
    assert "--skip-credential" in result.stdout
    assert "--skip-config" in result.stdout
    assert "--yes" not in result.stdout
    assert env.log() == []


# --- child script checks ---------------------------------------------------------


@pytest.mark.parametrize("child", CHILDREN)
@pytest.mark.parametrize(
    "kind", ["missing", "symlink-out", "symlink-in", "group-writable", "not-exec", "dir"]
)
def test_untrusted_child(env, tmp_path, child, kind):
    path = env.runtime / child
    if kind == "missing":
        path.unlink()
    elif kind == "symlink-out":
        outside = tmp_path / "outside.sh"
        _write_exec(outside, path.read_text(encoding="utf-8"))
        path.unlink()
        path.symlink_to(outside)
    elif kind == "symlink-in":
        inside = env.runtime / "real-child"
        path.rename(inside)
        path.symlink_to(inside)
    elif kind == "group-writable":
        path.chmod(0o775)
    elif kind == "not-exec":
        path.chmod(0o644)
    else:
        path.unlink()
        path.mkdir()
    result = env.run()
    assert result.returncode == 1
    assert result.stderr == (
        f"install: runtime/{child} is missing, not a regular executable file, "
        "a symlink or writable by group/other\n"
    )
    assert str(tmp_path) not in result.stderr
    assert result.stdout == ""
    assert env.children() == []
    assert env.calls("sudo") == []


@pytest.mark.parametrize("mode", [0o775, 0o757])
def test_writable_runtime_dir(env, mode):
    env.runtime.chmod(mode)
    try:
        result = env.run()
    finally:
        env.runtime.chmod(0o755)
    assert result.returncode == 1
    assert "is missing, not a regular executable file" in result.stderr
    assert env.children() == []
    assert env.calls("sudo") == []


def test_untrusted_sudo_in_path(env):
    (env.bin / "sudo").chmod(0o777)
    result = env.run()
    assert result.returncode == 1
    assert result.stderr == (
        "install: untrusted sudo command (directory or file writable by group/other); fix PATH\n"
    )
    assert env.log() == []


@pytest.mark.parametrize("path", ["", "relative/bin:/usr/bin", "/usr/bin::/bin"])
def test_bad_path(env, path):
    result = env.run(env={"PATH": path})
    assert result.returncode == 2
    assert env.log() == []


# --- static checks ------------------------------------------------------------------------------


def _code_lines():
    return [line for line in RAW.splitlines() if not line.lstrip().startswith("#")]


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


def test_executable_and_shebang():
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    assert RAW.splitlines()[0] == "#!/bin/bash"
    for line in ("set -euo pipefail", "umask 077", "export LC_ALL=C", "cd /"):
        assert line in RAW.splitlines()


def test_no_yes_eval_or_shell_c():
    code = "\n".join(_code_lines())
    for word in ("--yes", "eval", "bash -c", "sh -c", "curl", "wget", "<<"):
        assert word not in code, word
    for line in code.splitlines():
        # overcloudrc is sourced by the operator, never by the script
        assert not re.match(r"\s*(source|\.)\s", line), line
    targets = re.findall(r"(?:^|\s)\d*>>?\s*([^\s)]+)", code)
    assert set(targets) <= {"&2"}, targets


def test_sudo_only_two_fixed_commands():
    uses = [line.strip() for line in _code_lines() if '"$SUDO" ' in line]
    uses = [u for u in uses if not u.startswith("check_trusted")]
    assert uses == [
        '"$SUDO" -n -- "$SETUP_SCRIPT" "${setup_args[@]}" </dev/null || rc=$?',
        '"$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i HOME="$AGENT_HOME" \\',
    ]
    code = "\n".join(_code_lines())
    assert code.count("/usr/sbin/runuser") == 1


def test_children_only_from_script_dir():
    for name in CHILDREN:
        assert f'"$SCRIPT_DIR/{name}"' in RAW
    assert 'readonly SCRIPT_DIR="${SCRIPT_REAL%/*}"' in RAW


def test_helpers_match_write_agent_config():
    """The copied helpers stay identical to those of write-agent-config.sh."""
    other = (ROOT / "runtime" / "write-agent-config.sh").read_text(encoding="utf-8")

    def block(text, start):
        begin = text.index(start)
        return text[begin : text.index("\n}\n", begin)]

    for start in (
        "resolve() {",
        "not_group_other_writable() {",
        "check_trusted() {",
        "passwd_home() {",
    ):
        assert block(RAW, start) == block(other, start), start


# --- README --------------------------------------------------------------------


def _install_section():
    start = README.index("### 1. Install on the director or bastion")
    return " ".join(README[start : README.index("\n### ", start + 1)].split())


def test_readme_documents_install_sh():
    text = _install_section()
    assert "runtime/install.sh" in text
    assert "--skip-credential" in text
    assert "--skip-config" in text
    assert "node-wrapper/install.yml" in text
    assert "still run by hand" in text
    assert "--yes" not in text
