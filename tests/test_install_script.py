"""Tests for runtime/install.sh (one-run install flow, steps 1 to 7).

The script is copied into a temporary ``runtime`` directory together with fake
child scripts (``setup-runtime-user.sh``, ``create-reader-credential.sh``,
``write-agent-config.sh``, ``write-agent-ssh-trust.sh``) that log their argv,
whether stdin is a terminal and whether ``OS_AUTH_URL`` is set, and exit with
a configured code, and a copy of ``node-wrapper/install.yml`` next to it.
Fakes for ``sudo``, ``id``, ``getent``, ``locale``, ``ansible-inventory`` and
``ansible-playbook`` come first in PATH. The fake ``locale`` logs its argv,
``LC_ALL`` and whether stdin is ``/dev/null``, writes a noisy line to stderr
and prints the configured charmap (``UTF-8`` by default). The fake ``sudo`` runs ``-n --
<script> ...`` (step 1) and only logs the doctor ``runuser`` command (step 6),
printing one fake doctor line. The fake ``ansible-inventory`` prints the
``--graph`` fixture (fictional hosts only); the fake ``ansible-playbook``
prints a short play with a ``PLAY RECAP``. The real child scripts, Ansible
and the playbook are never run.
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
FIXTURES = ROOT / "tests" / "fixtures" / "rhosp" / "inventory"
GRAPH = (FIXTURES / "graph.txt").read_text(encoding="utf-8")
SECRET = "FAKE-arg-0042"  # noqa: S105 - fake value, must never be echoed
CHILDREN = (
    "setup-runtime-user.sh",
    "create-reader-credential.sh",
    "write-agent-config.sh",
    "write-agent-ssh-trust.sh",
)
USAGE_LINE = "install: invalid arguments (see --help)\n"
SKIP = "--skip-nodes"
ADDR = "192.0.2.10"
NODES = ("--agent-addr", ADDR)
YES = "y\ny\n"
SKIP_VERIFY = '{"ostack_skip_ssh_verify": true}'
TARGET_GROUPS = ["Controller", "Compute", "ComputeInstanceHA"]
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
elif sys.argv[1:] == ["passwd", value("uid", "1000")]:
    print("stack:x:" + value("uid", "1000") + ":1000::" + value("op_home", "") + ":/bin/bash")
else:
    sys.exit(2)
""",
    "ansible-inventory": """
log({"cmd": "ansible-inventory", "argv": sys.argv[1:], "lc_all": os.environ.get("LC_ALL")})
if flag("inv_fail"):
    sys.stderr.write("ERROR: Ansible requires the locale encoding to be UTF-8; Detected None.\\n")
    sys.exit(1)
with open(os.path.join(STATE, "graph"), encoding="utf-8") as fh:
    sys.stdout.write(fh.read())
""",
    "locale": """
import stat
st = os.fstat(0)
null = os.stat("/dev/null")
log({"cmd": "locale", "argv": sys.argv[1:], "lc_all": os.environ.get("LC_ALL"),
     "stdin_null": stat.S_ISCHR(st.st_mode) and st.st_rdev == null.st_rdev})
sys.stderr.write("locale: Cannot set LC_ALL to default locale: " + value("locale_err", "") + "\\n")
sys.stdout.write(value("charmap", "UTF-8") + "\\n")
sys.exit(int(value("locale_rc", "0")))
""",
    "ansible-playbook": """
import stat
args = sys.argv[1:]
group = [a.split("=", 1)[1] for a in args if a.startswith("ostack_target_group=")][0]
check = "--check" in args
runs = int(value("runs_" + group, "0"))
if check:
    phase = "check"
else:
    phase = "apply" if runs == 0 else "rerun"
    with open(os.path.join(STATE, "runs_" + group), "w", encoding="utf-8") as fh:
        fh.write(str(runs + 1))
st = os.fstat(0)
null = os.stat("/dev/null")
log({"cmd": "ansible-playbook", "argv": args, "phase": phase,
     "stdin_null": stat.S_ISCHR(st.st_mode) and st.st_rdev == null.st_rdev,
     "lc_all": os.environ.get("LC_ALL")})
print("PLAY [Install ostack-node-wrapper] ***")
print(phase + "-" + group + "-output")
if flag("pb_" + phase + "_big"):
    sys.stdout.write("x" * (8 * 1024 * 1024 + 1))
if not flag("pb_" + phase + "_norecap") and not flag("pb_" + phase + "_norecap_" + group):
    changed = value("pb_" + phase + "_changed", "0" if phase == "rerun" else "2")
    changed = value("pb_" + phase + "_changed_" + group, changed)
    esc = "\x1b[0;33m" if flag("pb_color") else ""
    end = "\x1b[0m" if flag("pb_color") else ""
    print("")
    print("PLAY RECAP *********************************************************")
    print("localhost                  : ok=2    changed=0    unreachable=0    "
          "failed=0    skipped=0    rescued=0    ignored=0")
    print(esc + group.lower() + "-node-0" + end + "        : ok=9    " + esc
          + "changed=" + changed + end + "    unreachable=0    failed=0    "
          "skipped=1    rescued=0    ignored=0")
    if flag("pb_" + phase + "_extra_" + group):
        print(value("pb_" + phase + "_extra_" + group, ""))
sys.exit(int(value("pb_" + phase + "_rc", "0")))
""",
}

FAKE_CHILD = """
name = os.path.basename(sys.argv[0])
log({"cmd": name, "argv": sys.argv[1:], "stdin_tty": os.isatty(0),
     "os_auth_url": "OS_AUTH_URL" in os.environ, "cwd": os.getcwd()})
if flag(name + "_stdout"):
    with open(os.path.join(STATE, name + "_stdout"), encoding="utf-8") as fh:
        sys.stdout.write(fh.read())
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
        self.op_home = tmp_path / "stack-home"
        self.wrapper = tmp_path / "node-wrapper"
        dirs = (self.bin, self.state, self.runtime, self.cwd, self.home, self.op_home, self.wrapper)
        for path in dirs:
            path.mkdir()
        self.bin.chmod(0o755)
        self.runtime.chmod(0o755)
        self.wrapper.chmod(0o755)
        self.playbook = self.wrapper / "install.yml"
        self.playbook.write_text("---\n# fake playbook, never run\n", encoding="utf-8")
        self.playbook.chmod(0o644)
        deploy = self.op_home / "overcloud-deploy" / "overcloud"
        deploy.mkdir(parents=True)
        self.inventory = deploy / "tripleo-ansible-inventory.yaml"
        self.inventory.write_text("Controller: {}\n", encoding="utf-8")
        self.inventory.chmod(0o600)
        (self.state / "graph").write_text(GRAPH, encoding="utf-8")
        self.script = self.runtime / "install.sh"
        _write_exec(self.script, RAW)
        for name, text in FAKE_BIN.items():
            _write_exec(self.bin / name, f"#!{sys.executable}\n{_FAKE_COMMON}{text}")
        for name in CHILDREN:
            _write_exec(self.runtime / name, f"#!{sys.executable}\n{_FAKE_COMMON}{FAKE_CHILD}")
        self.set("home", str(self.home))
        self.set("op_home", str(self.op_home))
        self.set("uid", str(os.getuid()))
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

    def run(self, *args, env=None, drop=(), script=None, input=None):
        extra = {"stdin": subprocess.DEVNULL} if input is None else {"input": input}
        return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, str(script or self.script), *args],
            **extra,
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

    def steps(self):
        """Child scripts, Ansible runs and the doctor, in the order they ran."""
        out = []
        for entry in self.log():
            if entry["cmd"] in CHILDREN:
                out.append(entry["cmd"])
            elif entry["cmd"] == "ansible-inventory":
                out.append("inventory")
            elif entry["cmd"] == "ansible-playbook":
                group = [a for a in entry["argv"] if a.startswith("ostack_target_group=")]
                out.append(entry["phase"] + ":" + group[0].split("=", 1)[1])
            elif entry["cmd"] == "sudo" and entry["argv"][:7] == DOCTOR_PREFIX:
                out.append("doctor")
        return out

    def ansible(self):
        return [e for e in self.log() if e["cmd"].startswith("ansible")]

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


NODE_STEPS = [
    "inventory",
    "check:Controller",
    "check:Compute",
    "check:ComputeInstanceHA",
    "apply:Controller",
    "apply:Compute",
    "apply:ComputeInstanceHA",
    "rerun:Controller",
    "rerun:Compute",
    "rerun:ComputeInstanceHA",
]


def _recap(group, changed):
    return (
        f"{group.lower()}-node-0        : ok=9    changed={changed}    unreachable=0    "
        "failed=0    skipped=1    rescued=0    ignored=0"
    )


RECAP_HEADER = "PLAY RECAP *********************************************************\n"
LOCAL_RECAP = (
    "localhost                  : ok=2    changed=0    unreachable=0    "
    "failed=0    skipped=0    rescued=0    ignored=0"
)


def _check_output(group):
    return (
        f"-- check: {group} --\n"
        "PLAY [Install ostack-node-wrapper] ***\n"
        f"check-{group}-output\n\n" + RECAP_HEADER + f"{LOCAL_RECAP}\n{_recap(group, 2)}\n"
    )


def _node_output(env):
    out = "== step 2: node inventory ==\n"
    out += f"inventory: {env.inventory}\n"
    out += (
        "Controller: overcloud-controller-0 overcloud-controller-1 overcloud-controller-2\n"
        "Compute: overcloud-novacompute-0 overcloud-novacompute-1\n"
        "ComputeInstanceHA: overcloud-computeiha-0\n"
        "Install the node wrapper on these nodes (a --check run comes first)? [y/N] "
        "== step 3: node wrapper ==\n"
    )
    out += "".join(_check_output(g) for g in TARGET_GROUPS)
    out += "check summary (PLAY RECAP):\n"
    for group in TARGET_GROUPS:
        out += f"  {group}: {LOCAL_RECAP}\n  {group}: {_recap(group, 2)}\n"
    out += "Apply node-wrapper/install.yml to these nodes? [y/N] "
    for group in TARGET_GROUPS:
        out += f"-- apply: {group} --\nPLAY [Install ostack-node-wrapper] ***\n"
        out += f"apply-{group}-output\n\n" + RECAP_HEADER
        out += f"{LOCAL_RECAP}\n{_recap(group, 2)}\n"
    for group in TARGET_GROUPS:
        out += f"-- second run: {group} --\n  {LOCAL_RECAP}\n  {_recap(group, 0)}\n"
    return out


def test_success_order_and_output(env):
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    assert env.children() == ALL
    assert env.steps() == [
        "setup-runtime-user.sh",
        *NODE_STEPS,
        "create-reader-credential.sh",
        "write-agent-config.sh",
        "write-agent-ssh-trust.sh",
        "doctor",
    ]
    assert result.stdout == (
        "== step 1: runtime user ==\n" + _node_output(env) + "== step 4: reader credential ==\n"
        "== step 5: agent config and ssh trust ==\n"
        "== step 6: doctor ==\n" + DOCTOR_LINE + NEXT_STEPS
    )
    assert result.stderr == ""


def test_exact_argv_without_options(env):
    result = env.run(SKIP)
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
        SKIP,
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
    result = env.run(SKIP, "--claude-binary", "/opt/claude/claude")
    assert result.returncode == 0, result.stderr
    assert env.calls("setup-runtime-user.sh") == [["--claude-binary", "/opt/claude/claude"]]
    assert "/opt/claude" not in result.stdout + result.stderr


WHEELHOUSE = "/home/stack/ostack-agent-wheelhouse"


def test_wheelhouse_is_passed_on(env):
    result = env.run(SKIP, "--skip-credential", "--skip-config", "--wheelhouse", WHEELHOUSE)
    assert result.returncode == 0, result.stderr
    assert env.calls("sudo")[0] == [
        "-n",
        "--",
        str(env.runtime / "setup-runtime-user.sh"),
        "--wheelhouse",
        WHEELHOUSE,
    ]
    assert env.calls("setup-runtime-user.sh") == [["--wheelhouse", WHEELHOUSE]]
    assert env.children() == ["setup-runtime-user.sh", "doctor"]
    assert WHEELHOUSE not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "claude", [["--claude-version", "1.2.3"], ["--claude-binary", "/opt/claude/claude"]]
)
@pytest.mark.parametrize("wheelhouse_first", [False, True])
def test_wheelhouse_after_claude_option(env, claude, wheelhouse_first):
    wheel = ["--wheelhouse", WHEELHOUSE]
    args = [*wheel, *claude] if wheelhouse_first else [*claude, *wheel]
    result = env.run(SKIP, *args)
    assert result.returncode == 0, result.stderr
    assert env.calls("setup-runtime-user.sh") == [[*claude, *wheel]]


@pytest.mark.parametrize(
    "skips",
    [
        [SKIP],
        [SKIP, "--skip-credential"],
        [SKIP, "--skip-config"],
        [SKIP, "--skip-credential", "--skip-config"],
    ],
)
def test_wheelhouse_with_every_skip(env, skips):
    result = env.run(*skips, "--wheelhouse", WHEELHOUSE)
    assert result.returncode == 0, result.stderr
    assert env.calls("setup-runtime-user.sh") == [["--wheelhouse", WHEELHOUSE]]


def test_wheelhouse_with_node_steps(env):
    result = env.run(*NODES, "--wheelhouse", WHEELHOUSE, input=YES)
    assert result.returncode == 0, result.stderr
    assert env.calls("setup-runtime-user.sh") == [["--wheelhouse", WHEELHOUSE]]


@pytest.mark.parametrize(("rc", "expected"), [(1, 1), (2, 2), (3, 1)])
def test_wheelhouse_setup_failure_stops(env, rc, expected):
    env.set("setup-runtime-user.sh_rc", str(rc))
    result = env.run(SKIP, "--wheelhouse", WHEELHOUSE)
    assert result.returncode == expected
    assert env.children() == ["setup-runtime-user.sh"]
    assert result.stderr == "install: step 1 (runtime user) failed\n"
    assert "== step 2: node inventory (skipped)" not in result.stdout
    assert "== step 7" not in result.stdout


def test_option_order_does_not_matter(env):
    result = env.run(SKIP, "--expires-in-days", "3", "--force", "--dedicated-user", "p1")
    assert result.returncode == 0, result.stderr
    assert env.calls("create-reader-credential.sh") == [
        ["--dedicated-user", "p1", "--expires-in-days", "3"]
    ]
    assert env.calls("write-agent-config.sh") == [["--force"]]


def test_stdin_only_passed_to_step_5(env):
    result = env.run_tty(SKIP)
    assert result.returncode == 0, result.stderr
    tty = {e["cmd"]: e["stdin_tty"] for e in env.log() if e["cmd"] in CHILDREN}
    assert tty == {
        "setup-runtime-user.sh": False,
        "create-reader-credential.sh": False,
        "write-agent-config.sh": True,
        "write-agent-ssh-trust.sh": True,
    }


def test_children_run_from_root_dir_with_operator_env(env):
    result = env.run(SKIP)
    assert result.returncode == 0, result.stderr
    for entry in env.log():
        if entry["cmd"] in CHILDREN:
            assert entry["cwd"] == "/"
    (cred,) = [e for e in env.log() if e["cmd"] == "create-reader-credential.sh"]
    assert cred["os_auth_url"] is True


def test_doctor_runs_with_clean_env(env):
    result = env.run(
        SKIP,
        env={
            "OSTACK_AGENT_SESSION": "1",
            "CLAUDECODE": "1",
            "OS_PASSWORD": SECRET,
            "OS_CLOUD": "overcloud",
        },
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
    result = env.run(SKIP, script=link)
    assert result.returncode == 0, result.stderr
    assert env.children() == ALL


# --- skips -------------------------------------------------------------------


def test_skip_credential(env):
    result = env.run(SKIP, "--skip-credential", drop=("OS_AUTH_URL",))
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
    result = env.run(SKIP, "--skip-config")
    assert result.returncode == 0, result.stderr
    assert env.children() == ["setup-runtime-user.sh", "create-reader-credential.sh", "doctor"]
    assert "== step 5: agent config and ssh trust (skipped) ==\n" in result.stdout


def test_skip_both(env):
    result = env.run(SKIP, "--skip-config", "--skip-credential")
    assert result.returncode == 0, result.stderr
    assert env.children() == ["setup-runtime-user.sh", "doctor"]
    assert result.stdout == (
        "== step 1: runtime user ==\n"
        "== step 2: node inventory (skipped) ==\n"
        "== step 3: node wrapper (skipped) ==\n"
        "== step 4: reader credential (skipped) ==\n"
        "== step 5: agent config and ssh trust (skipped) ==\n"
        "== step 6: doctor ==\n" + DOCTOR_LINE + NEXT_STEPS
    )


def test_skipped_children_are_not_required(env):
    (env.runtime / "create-reader-credential.sh").unlink()
    (env.runtime / "write-agent-config.sh").unlink()
    (env.runtime / "write-agent-ssh-trust.sh").unlink()
    result = env.run(SKIP, "--skip-config", "--skip-credential")
    assert result.returncode == 0, result.stderr


# --- node steps (2-3) ---------------------------------------------------------------

CANCELLED = "install: cancelled; nothing changed on the nodes\n"
ADDR_MISSING = "install: --agent-addr IPV4 is required for the node steps (or use --skip-nodes)\n"
ADDR_INVALID = "install: --agent-addr must be one IPv4 address (dotted quad, no leading zeros)\n"


def _playbook_argv(env, group, *extra):
    return [
        "-i",
        str(env.inventory),
        os.path.realpath(env.playbook),
        "-e",
        f"ostack_target_group={group}",
        "-e",
        f"ostack_agent_addr={ADDR}",
        "-e",
        SKIP_VERIFY,
        *extra,
    ]


def test_node_argv_exact(env):
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible-inventory") == [["-i", str(env.inventory), "--graph"]]
    runs = env.calls("ansible-playbook")
    expected = [_playbook_argv(env, g, "--check", "--diff") for g in TARGET_GROUPS]
    expected += [_playbook_argv(env, g) for g in TARGET_GROUPS] * 2
    assert runs == expected
    assert all(e["stdin_null"] for e in env.log() if e["cmd"] == "ansible-playbook")
    # never through sudo: sudo only runs step 1 and the doctor
    sudo = env.calls("sudo")
    assert sudo == [["-n", "--", str(env.runtime / "setup-runtime-user.sh")], _doctor_call(env)]
    assert env.calls("getent") == [["passwd", str(os.getuid())], ["passwd", "ostack-agent"]]


def test_inventory_only_with_graph(env):
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    for argv in env.calls("ansible-inventory"):
        assert "--graph" in argv
        for word in ("--list", "--vars", "--host", "--yaml", "--toml", "--output"):
            assert word not in argv
    code = "\n".join(_code_lines())
    assert "--list" not in code
    assert "--vars" not in code


def test_given_inventory_is_used_for_nodes_and_step_5(env):
    result = env.run(*NODES, "--inventory", str(env.inventory), input=YES)
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible-inventory") == [["-i", str(env.inventory), "--graph"]]
    assert env.calls("write-agent-config.sh") == [["--inventory", str(env.inventory)]]
    assert env.calls("write-agent-ssh-trust.sh") == [["--inventory", str(env.inventory)]]
    assert "inventory:" not in result.stdout
    assert str(env.inventory) not in result.stdout + result.stderr
    assert ["passwd", str(os.getuid())] not in env.calls("getent")


def test_inventory_with_skip_config_runs_nodes(env):
    result = env.run(*NODES, "--skip-config", "--inventory", str(env.inventory), input=YES)
    assert result.returncode == 0, result.stderr
    assert env.steps()[-1] == "doctor"
    assert "rerun:ComputeInstanceHA" in env.steps()


def test_answers_yes_words(env):
    result = env.run(*NODES, input="yes\nYES\n")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("answer", ["n\n", "\n", "", "yess\n", " y\n", "no\ny\n"])
def test_cancel_at_step_2(env, answer):
    result = env.run(*NODES, input=answer)
    assert result.returncode == 1
    assert result.stderr == CANCELLED
    assert env.steps() == ["setup-runtime-user.sh", "inventory"]
    assert env.calls("ansible-playbook") == []
    assert "== step 3" not in result.stdout
    assert "== step 4" not in result.stdout


@pytest.mark.parametrize("answer", ["y\nn\n", "y\n", "y\n\n", "y\nnope\n"])
def test_cancel_at_step_3_no_apply(env, answer):
    result = env.run(*NODES, input=answer)
    assert result.returncode == 1
    assert result.stderr == CANCELLED
    assert env.steps() == ["setup-runtime-user.sh", "inventory", *NODE_STEPS[1:4]]
    assert all(e["phase"] == "check" for e in env.log() if e["cmd"] == "ansible-playbook")
    assert "check summary (PLAY RECAP):" in result.stdout
    assert "== step 4" not in result.stdout


@pytest.mark.parametrize("changed", ["1", "12", "18446744073709551616"])
def test_rerun_with_changes_fails(env, changed):
    env.set("pb_rerun_changed", changed)
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr == (
        "install: step 3 (node wrapper) not idempotent: the second run of Controller "
        "reported changes\n"
    )
    assert env.steps()[-1] == "rerun:Controller"
    assert f"changed={changed}" in result.stdout
    assert "== step 4" not in result.stdout


def test_rerun_without_recap_fails(env):
    env.set("pb_rerun_norecap")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr == (
        "install: step 3 (node wrapper) not idempotent: no PLAY RECAP in the second run "
        "of Controller\n"
    )
    assert env.steps()[-1] == "rerun:Controller"


def test_check_without_recap_is_reported(env):
    env.set("pb_check_norecap")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    assert "  Controller: no PLAY RECAP line\n" in result.stdout


def test_colored_recap(env):
    env.set("pb_color")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    env.set("pb_rerun_changed", "1")
    for name in TARGET_GROUPS:
        (env.state / ("runs_" + name)).unlink()
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert "not idempotent" in result.stderr


# --- rerun: --check reports changed=0 everywhere (R4-5b) -------------------------

NOTHING_TO_APPLY = "node wrapper: --check reported changed=0 on every host; nothing to apply\n"
APPLY_PROMPT = "Apply node-wrapper/install.yml to these nodes?"
CHECKS_ONLY = ["inventory", "check:Controller", "check:Compute", "check:ComputeInstanceHA"]


def _unchanged_output(env, changed="0"):
    out = _node_output(env)
    out = out[: out.index("check summary (PLAY RECAP):\n")]
    out = out.replace("changed=2", f"changed={changed}")
    out += "check summary (PLAY RECAP):\n"
    for group in TARGET_GROUPS:
        out += f"  {group}: {LOCAL_RECAP}\n  {group}: {_recap(group, changed)}\n"
    return out + NOTHING_TO_APPLY


@pytest.mark.parametrize("changed", ["0", "00"])
def test_check_unchanged_everywhere_skips_apply(env, changed):
    env.set("pb_check_changed", changed)
    # one answer only: the step 2 prompt; stdin is not read again in step 3
    result = env.run(*NODES, input="y\n")
    assert result.returncode == 0, result.stderr
    assert env.steps() == [
        "setup-runtime-user.sh",
        *CHECKS_ONLY,
        "create-reader-credential.sh",
        "write-agent-config.sh",
        "write-agent-ssh-trust.sh",
        "doctor",
    ]
    assert env.calls("ansible-playbook") == [
        _playbook_argv(env, g, "--check", "--diff") for g in TARGET_GROUPS
    ]
    assert result.stdout == (
        "== step 1: runtime user ==\n"
        + _unchanged_output(env, changed)
        + "== step 4: reader credential ==\n"
        "== step 5: agent config and ssh trust ==\n"
        "== step 6: doctor ==\n" + DOCTOR_LINE + NEXT_STEPS
    )
    assert APPLY_PROMPT not in result.stdout
    assert "Install the node wrapper on these nodes" in result.stdout
    assert result.stderr == ""


def test_check_unchanged_colored_recap_skips_apply(env):
    env.set("pb_check_changed", "0")
    env.set("pb_color")
    result = env.run(*NODES, input="y\n")
    assert result.returncode == 0, result.stderr
    assert NOTHING_TO_APPLY in result.stdout
    assert all(e["phase"] == "check" for e in env.log() if e["cmd"] == "ansible-playbook")


def _assert_old_flow(env, result):
    assert result.returncode == 0, result.stderr
    assert env.steps() == ["setup-runtime-user.sh", *NODE_STEPS, *ALL[1:]]
    assert APPLY_PROMPT in result.stdout
    assert NOTHING_TO_APPLY not in result.stdout


@pytest.mark.parametrize("changed", ["1", "10", "01", "18446744073709551616"])
@pytest.mark.parametrize("group", TARGET_GROUPS)
def test_check_with_one_change_keeps_apply_flow(env, group, changed):
    env.set("pb_check_changed", "0")
    env.set("pb_check_changed_" + group, changed)
    _assert_old_flow(env, env.run(*NODES, input=YES))


@pytest.mark.parametrize("group", TARGET_GROUPS)
def test_check_without_recap_in_one_group_keeps_apply_flow(env, group):
    env.set("pb_check_changed", "0")
    env.set("pb_check_norecap_" + group)
    result = env.run(*NODES, input=YES)
    _assert_old_flow(env, result)
    assert f"  {group}: no PLAY RECAP line\n" in result.stdout


@pytest.mark.parametrize(
    "extra",
    [
        "compute-node-1             : ok=9    changed=?    unreachable=0",
        "compute-node-1             : ok=9",
        "Playbook run took 0 days, 0 hours, 0 minutes, 3 seconds",
    ],
)
def test_check_unknown_recap_line_keeps_apply_flow(env, extra):
    env.set("pb_check_changed", "0")
    (env.state / "pb_check_extra_Compute").write_text(extra, encoding="utf-8")
    _assert_old_flow(env, env.run(*NODES, input=YES))


def test_check_unchanged_answer_no_at_step_3_is_not_needed(env):
    env.set("pb_check_changed", "0")
    # a second "n" is never read: the run goes on and succeeds
    result = env.run(*NODES, input="y\nn\n")
    assert result.returncode == 0, result.stderr
    assert env.steps()[-1] == "doctor"


def test_readme_and_help_document_nothing_to_apply(env):
    readme = " ".join(README.split())
    assert " ".join(NOTHING_TO_APPLY.split()) in readme
    result = env.run("--help")
    assert "no second y/N" in result.stdout


@pytest.mark.parametrize(("rc", "expected"), [(1, 1), (2, 2), (4, 1)])
def test_check_unchanged_but_failed_stops(env, rc, expected):
    env.set("pb_check_changed", "0")
    env.set("pb_check_rc", str(rc))
    result = env.run(*NODES, input="y\n")
    assert result.returncode == expected
    assert result.stderr == "install: step 3 (node wrapper) failed\n"
    assert env.steps() == ["setup-runtime-user.sh", "inventory", "check:Controller"]
    assert NOTHING_TO_APPLY not in result.stdout
    assert "== step 4" not in result.stdout


@pytest.mark.parametrize(("phase", "before"), [("check", 1), ("apply", 4), ("rerun", 7)])
@pytest.mark.parametrize(("rc", "expected"), [(1, 1), (2, 2), (4, 1), (99, 1)])
def test_playbook_failure_stops(env, phase, before, rc, expected):
    env.set(f"pb_{phase}_rc", str(rc))
    result = env.run(*NODES, input=YES)
    assert result.returncode == expected
    assert result.stderr == "install: step 3 (node wrapper) failed\n"
    assert env.steps() == ["setup-runtime-user.sh", *NODE_STEPS[: before + 1]]
    assert f"{phase}-Controller-output" in result.stdout
    if phase == "check":
        assert "apply:" not in " ".join(env.steps())
    assert "== step 4" not in result.stdout


@pytest.mark.parametrize("phase", ["check", "rerun"])
def test_playbook_output_too_large(env, phase):
    env.set(f"pb_{phase}_big")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    # the fake may report its broken pipe on stderr first
    assert result.stderr.endswith(
        "install: step 3 (node wrapper): the ansible-playbook output is larger than 8 MiB\n"
    )
    assert env.steps()[-1] == f"{phase}:Controller"
    assert "== step 4" not in result.stdout


def test_inventory_failure(env):
    env.set("inv_fail")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr == (
        "ERROR: Ansible requires the locale encoding to be UTF-8; Detected None.\n"
        "install: ansible-inventory --graph failed (see the Ansible error above)\n"
    )
    assert "check the inventory file" not in result.stderr
    assert env.calls("ansible-playbook") == []


def test_every_ansible_call_runs_with_utf8_locale(env):
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    calls = env.ansible()
    phases = [e.get("phase") for e in calls if e["cmd"] == "ansible-playbook"]
    assert [e["cmd"] for e in calls][0] == "ansible-inventory"
    assert set(phases) == {"check", "apply", "rerun"}
    assert [e["lc_all"] for e in calls] == ["C.UTF-8"] * len(calls)


def test_ansible_locale_only_on_ansible_calls():
    code = "\n".join(_code_lines())
    assert "readonly ANSIBLE_LOCALE=C.UTF-8" in code
    assert code.count('LC_ALL="$ANSIBLE_LOCALE"') == 3
    assert 'LC_ALL="$ANSIBLE_LOCALE" "$LOCALE_CMD" charmap </dev/null 2>/dev/null |' in code
    assert 'LC_ALL="$ANSIBLE_LOCALE" "$ANSIBLE_INVENTORY" -i "$NODE_INVENTORY" --graph' in code
    assert 'LC_ALL="$ANSIBLE_LOCALE" "$ANSIBLE_PLAYBOOK" -i "$NODE_INVENTORY"' in code


# --- C.UTF-8 locale pre-check ----------------------------------------------------------

NO_LOCALE = (
    "install: the C.UTF-8 locale is not available (Ansible needs a UTF-8 locale); "
    "install glibc-minimal-langpack or glibc-langpack-en and run again\n"
)
LOCALE_RUNS = [[*NODES], [SKIP], [*NODES, "--skip-config"], [SKIP, "--skip-credential"]]


@pytest.mark.parametrize("args", LOCALE_RUNS)
def test_locale_check_passes_and_runs_before_step_1(env, args):
    result = env.run(*args, input=YES)
    assert result.returncode == 0, result.stderr
    entries = [e for e in env.log() if e["cmd"] == "locale"]
    assert entries == [
        {"cmd": "locale", "argv": ["charmap"], "lc_all": "C.UTF-8", "stdin_null": True}
    ]
    cmds = [e["cmd"] for e in env.log()]
    first_sudo = cmds.index("sudo")
    assert cmds.index("locale") < first_sudo
    assert cmds.index("id") < cmds.index("locale")
    assert "locale" not in cmds[first_sudo:]
    # stderr of locale is never shown
    assert result.stderr == ""
    assert result.stdout.startswith("== step 1: runtime user ==\n")


@pytest.mark.parametrize("args", LOCALE_RUNS)
@pytest.mark.parametrize(
    ("charmap", "rc"),
    [
        ("ANSI_X3.4-1968", "0"),
        ("UTF-8", "1"),
        ("UTF-8", "3"),
        ("", "0"),
        ("utf-8", "0"),
        ("UTF-8x", "0"),
        ("UTF-8\nUTF-8", "0"),
    ],
)
def test_locale_not_available_stops_before_sudo(env, args, charmap, rc):
    env.set("charmap", charmap)
    env.set("locale_rc", rc)
    result = env.run(*args, input=YES)
    assert result.returncode == 1
    assert result.stderr == NO_LOCALE
    assert result.stdout == ""
    assert env.calls("locale") == [["charmap"]]
    assert env.calls("sudo") == []
    assert env.steps() == []


def test_locale_output_too_large(env):
    env.set("charmap", "UTF-8" + "x" * 4096)
    result = env.run(SKIP)
    assert result.returncode == 1
    assert result.stderr == NO_LOCALE
    assert env.calls("sudo") == []


def test_locale_output_never_echoed(env):
    env.set("charmap", SECRET)
    env.set("locale_err", SECRET)
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr == NO_LOCALE
    assert SECRET not in result.stdout + result.stderr
    assert "Cannot set LC_ALL" not in result.stdout + result.stderr


def test_locale_missing_from_path(env):
    (env.bin / "locale").unlink()
    result = env.run(SKIP, env={"PATH": str(env.bin)})
    assert result.returncode == 1
    assert result.stderr == "install: command not found in PATH: locale\n"
    assert env.calls("sudo") == []
    assert env.children() == []


def test_untrusted_locale_in_path(env):
    (env.bin / "locale").chmod(0o777)
    result = env.run(SKIP)
    assert result.returncode == 1
    assert result.stderr == (
        "install: untrusted locale command (directory or file writable by group/other); fix PATH\n"
    )
    assert env.calls("locale") == []
    assert env.calls("sudo") == []


def test_locale_not_checked_when_ansible_steps_skipped(env):
    (env.bin / "locale").unlink()
    result = env.run(SKIP, "--skip-config", env={"PATH": str(env.bin)})
    assert result.returncode == 0, result.stderr
    assert env.calls("locale") == []
    assert env.children() == [
        "setup-runtime-user.sh",
        "create-reader-credential.sh",
        "doctor",
    ]


def test_locale_not_checked_when_both_skipped_even_if_missing_charmap(env):
    env.set("charmap", "ANSI_X3.4-1968")
    result = env.run(SKIP, "--skip-config", "--skip-credential")
    assert result.returncode == 0, result.stderr
    assert env.calls("locale") == []


def test_locale_checked_after_user_and_child_checks(env):
    env.set("uname", "someone")
    result = env.run(SKIP)
    assert result.returncode == 2
    assert env.calls("locale") == []
    env.set("uname", "stack")
    (env.runtime / "write-agent-config.sh").unlink()
    result = env.run(SKIP)
    assert result.returncode == 1
    assert "is missing, not a regular executable file" in result.stderr
    assert env.calls("locale") == []


def test_header_and_readme_document_locale_check():
    header = " ".join(line.lstrip("#").strip() for line in RAW.splitlines()[:90])
    assert '"LC_ALL=C.UTF-8 locale charmap"' in header
    assert "glibc-minimal-langpack or glibc-langpack-en" in header
    assert "the C.UTF-8 locale not available" in header
    readme = " ".join(README.split())
    assert NO_LOCALE.strip() in readme


def test_inventory_output_too_large(env):
    (env.state / "graph").write_text("@all:\n" + "x" * (1024 * 1024 + 1), encoding="utf-8")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr == "install: the ansible-inventory --graph output is larger than 1 MiB\n"
    assert env.calls("ansible-playbook") == []


GRAPH_ERRORS = [
    ("@all:\n  |--@Controller:\n  |  |--bad;host\n", "a host name of group Controller"),
    ("@all:\n  |--@Compute:\n  |  |--bad host\n", "a host name of group Compute"),
    ("@all:\n  |--@CephStorage:\n  |  |--ceph-0\n  |--@ComputeEmpty:\n", "no host in the"),
    ("@all:\n  |--@ungrouped:\n", "no host in the"),
    ("not a graph\n", "unexpected ansible-inventory --graph output"),
    ("@all:\n  |  |  |--@Controller:\n", "unexpected ansible-inventory --graph output"),
    ("@all:\n  |--@Controller:\nstray\n", "unexpected ansible-inventory --graph output"),
    ("  |--@Controller:\n  |  |--node-0\n", "unexpected ansible-inventory --graph output"),
]


@pytest.mark.parametrize(("graph", "message"), GRAPH_ERRORS)
def test_bad_graph(env, graph, message):
    (env.state / "graph").write_text(graph, encoding="utf-8")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr.startswith("install: " + message)
    assert "bad;host" not in result.stderr
    assert env.calls("ansible-playbook") == []


def test_other_groups_bad_names_ignored(env):
    graph = (
        "@all:\n  |--@Undercloud:\n  |  |--under cloud\n"
        "  |--@overcloud:\n  |  |--@Controller:\n  |  |  |--ctl-0\n  |  |  |--ctl-0\n"
    )
    (env.state / "graph").write_text(graph, encoding="utf-8")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    assert "Controller: ctl-0\n" in result.stdout
    assert [e for e in env.steps() if ":" in e] == [
        "check:Controller",
        "apply:Controller",
        "rerun:Controller",
    ]


def test_hosts_of_child_groups_belong_to_target(env):
    graph = "@all:\n  |--@Compute:\n  |  |--@ComputeLeaf:\n  |  |  |--cmp-0\n  |  |--cmp-1\n"
    (env.state / "graph").write_text(graph, encoding="utf-8")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 0, result.stderr
    assert "Compute: cmp-0 cmp-1\nComputeLeaf: cmp-0\n" in result.stdout


@pytest.mark.parametrize("count", [0, 2])
def test_inventory_glob_not_single(env, count):
    deploy = env.op_home / "overcloud-deploy"
    if count == 0:
        env.inventory.unlink()
    else:
        other = deploy / "second"
        other.mkdir()
        (other / "tripleo-ansible-inventory.yaml").write_text("x: {}\n", encoding="utf-8")
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr == (
        "install: no single ~/overcloud-deploy/*/tripleo-ansible-inventory.yaml found; "
        "use --inventory PATH\n"
    )
    assert env.ansible() == []
    assert env.steps() == ["setup-runtime-user.sh"]


def test_given_inventory_owned_by_other_user(env):
    env.set("uid", str(os.getuid() + 1))
    result = env.run(*NODES, "--inventory", str(env.inventory), input=YES)
    assert result.returncode == 2
    assert result.stderr == "install: --inventory file is not owned by the current user\n"
    assert env.ansible() == []
    assert env.steps() == []
    assert str(env.inventory) not in result.stderr


def test_given_inventory_missing(env, tmp_path):
    result = env.run(*NODES, "--inventory", str(tmp_path / SECRET), input=YES)
    assert result.returncode == 2
    assert result.stderr == (
        "install: --inventory file is missing, not a regular file or not readable\n"
    )
    assert env.steps() == []
    assert SECRET not in result.stderr


@pytest.mark.parametrize(
    "kind", ["missing", "symlink", "group-writable", "other-writable", "dir-writable", "dir"]
)
def test_untrusted_playbook(env, tmp_path, kind):
    if kind == "missing":
        env.playbook.unlink()
    elif kind == "symlink":
        real = env.wrapper / "real.yml"
        env.playbook.rename(real)
        env.playbook.symlink_to(real)
    elif kind == "group-writable":
        env.playbook.chmod(0o664)
    elif kind == "other-writable":
        env.playbook.chmod(0o646)
    elif kind == "dir-writable":
        env.wrapper.chmod(0o775)
    else:
        env.playbook.unlink()
        env.playbook.mkdir()
    try:
        result = env.run(*NODES, input=YES)
    finally:
        env.wrapper.chmod(0o755)
    assert result.returncode == 1
    assert result.stderr == (
        "install: node-wrapper/install.yml is missing, not a regular file, a symlink "
        "or writable by group/other\n"
    )
    assert str(tmp_path) not in result.stderr
    assert result.stdout == ""
    assert env.steps() == []
    assert env.calls("sudo") == []


@pytest.mark.parametrize("name", ["ansible-inventory", "ansible-playbook"])
def test_untrusted_ansible_in_path(env, name):
    (env.bin / name).chmod(0o777)
    result = env.run(*NODES, input=YES)
    assert result.returncode == 1
    assert result.stderr == (
        f"install: untrusted {name} command (directory or file writable by group/other); fix PATH\n"
    )
    assert env.steps() == []


@pytest.mark.parametrize("name", ["ansible-inventory", "ansible-playbook"])
def test_untrusted_ansible_dir_in_path(env, tmp_path, name):
    wide = tmp_path / "wide"
    wide.mkdir()
    (env.bin / name).rename(wide / name)
    wide.chmod(0o777)
    try:
        result = env.run(*NODES, input=YES, env={"PATH": f"{wide}:{env.path}"})
    finally:
        wide.chmod(0o755)
    assert result.returncode == 1
    assert f"untrusted {name} command" in result.stderr
    assert env.steps() == []


def test_skip_nodes_needs_no_ansible_nor_playbook(env):
    (env.bin / "ansible-inventory").unlink()
    (env.bin / "ansible-playbook").unlink()
    env.playbook.unlink()
    result = env.run(SKIP)
    assert result.returncode == 0, result.stderr
    assert env.ansible() == []
    assert "== step 2: node inventory (skipped) ==\n== step 3: node wrapper (skipped) ==\n" in (
        result.stdout
    )


def test_missing_agent_addr(env):
    result = env.run(input=YES)
    assert result.returncode == 2
    assert result.stderr == ADDR_MISSING
    assert result.stdout == ""
    assert env.log() == []


@pytest.mark.parametrize(
    "addr",
    [
        "256.1.1.1",
        "1.2.3",
        "::1",
        "192.0.2.1 ",
        " 192.0.2.1",
        "192.0.2 .1",
        "192.0.2.1\n",
        "192.0.2.010",
        "192.0.2.1/32",
        "192.0.2.1.5",
        "",
        "host.example.test",
        SECRET,
    ],
)
def test_invalid_agent_addr(env, addr):
    result = env.run("--agent-addr", addr, input=YES)
    assert result.returncode == 2
    assert result.stderr == ADDR_INVALID
    assert result.stdout == ""
    assert env.log() == []
    assert SECRET not in result.stderr


@pytest.mark.parametrize("addr", ["1.0.0.0", "10.0.0.1", "255.255.255.255", "192.0.2.199"])
def test_valid_agent_addr(env, addr):
    result = env.run("--agent-addr", addr, input=YES)
    assert result.returncode == 0, result.stderr
    assert all(f"ostack_agent_addr={addr}" in argv for argv in env.calls("ansible-playbook"))
    assert addr not in result.stdout + result.stderr


def test_rerun_with_unchanged_config_goes_on_to_ssh_trust_and_doctor(env):
    """R4-5a: write-agent-config.sh reports an identical config.yaml (exit 0,
    no prompt) and step 5 goes on to the ssh trust, then step 6 the doctor."""
    unchanged = "~ostack-agent/.config/ostack-agent/config.yaml unchanged; nothing to write\n"
    (env.state / "write-agent-config.sh_stdout").write_text(unchanged, encoding="utf-8")
    result = env.run(SKIP, "--skip-credential")
    assert result.returncode == 0, result.stderr
    assert env.children() == [
        "setup-runtime-user.sh",
        "write-agent-config.sh",
        "write-agent-ssh-trust.sh",
        "doctor",
    ]
    assert unchanged in result.stdout
    assert result.stdout.index(unchanged) < result.stdout.index("== step 6: doctor ==")


def test_rerun_with_unchanged_config_and_ssh_trust_reaches_doctor(env):
    """R4-5c: both step 5 writers report "already up to date" (exit 0, no
    preview, no prompt); with stdin not a terminal and empty, install goes on
    to step 6 (doctor) and step 7."""
    config_line = "~ostack-agent/.config/ostack-agent/config.yaml unchanged; nothing to write\n"
    ssh_line = (
        "ssh trust: ~ostack-agent/.ssh/known_hosts and ~ostack-agent/.ssh/config "
        "already up to date; nothing written\n"
    )
    (env.state / "write-agent-config.sh_stdout").write_text(config_line, encoding="utf-8")
    (env.state / "write-agent-ssh-trust.sh_stdout").write_text(ssh_line, encoding="utf-8")
    result = env.run(SKIP, "--skip-credential", input="")
    assert result.returncode == 0, result.stderr
    assert env.children() == [
        "setup-runtime-user.sh",
        "write-agent-config.sh",
        "write-agent-ssh-trust.sh",
        "doctor",
    ]
    assert result.stdout.endswith(
        "== step 5: agent config and ssh trust ==\n"
        + config_line
        + ssh_line
        + "== step 6: doctor ==\n"
        + DOCTOR_LINE
        + NEXT_STEPS
    )
    assert "[y/N]" not in result.stdout + result.stderr
    tty = {e["cmd"]: e["stdin_tty"] for e in env.log() if e["cmd"] in CHILDREN}
    assert tty["write-agent-ssh-trust.sh"] is False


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
    result = env.run(SKIP)
    assert result.returncode == expected
    assert env.children() == [*before, child]
    assert result.stderr == f"install: step {step} ({name}) failed\n"
    assert "== step 7" not in result.stdout


def test_sudo_denied_fails_step_1(env):
    env.set("sudo_deny")
    result = env.run(SKIP)
    assert result.returncode == 1
    assert env.children() == []
    assert result.stderr.endswith("install: step 1 (runtime user) failed\n")


@pytest.mark.parametrize("rc", ["1", "2", "3"])
def test_doctor_failure(env, rc):
    env.set("doctor_rc", rc)
    result = env.run(SKIP)
    assert result.returncode == 1
    assert env.children() == ALL
    assert result.stderr == "install: doctor reported FAIL\n"
    assert "== step 7" not in result.stdout


def test_missing_agent_user_before_doctor(env):
    env.set("no_user")
    result = env.run(SKIP)
    assert result.returncode == 1
    assert env.children() == ALL[:-1]
    assert result.stderr == "install: user ostack-agent does not exist\n"


@pytest.mark.parametrize("value", ["", None])
def test_os_auth_url_missing(env, value):
    if value is None:
        result = env.run(SKIP, drop=("OS_AUTH_URL",))
    else:
        result = env.run(SKIP, env={"OS_AUTH_URL": value})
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
    result = env.run(SKIP)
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
    ["--wheelhouse", "/" + SECRET, "--wheelhouse", "/" + SECRET],
    ["--wheelhouse", "/" + SECRET, "--wheelhouse", "/other"],
    ["--wheelhouse", ""],
    ["--skip-nodes", "--wheelhouse", ""],
    ["--dedicated-user"],
    ["--expires-in-days"],
    ["--inventory"],
    ["--claude-binary"],
    ["--claude-version"],
    ["--wheelhouse"],
    ["--skip-nodes", "--wheelhouse"],
    ["--skip-credential", "--dedicated-user", SECRET],
    ["--dedicated-user", SECRET, "--skip-credential"],
    ["--skip-credential", "--expires-in-days", SECRET],
    ["--skip-nodes", "--skip-config", "--inventory", "/" + SECRET],
    ["--skip-config", "--skip-nodes", "--inventory", "/" + SECRET],
    ["--skip-nodes", "--skip-nodes"],
    ["--agent-addr", "192.0.2.1", "--agent-addr", "192.0.2.1"],
    ["--agent-addr", SECRET, "--agent-addr", SECRET],
    ["--agent-addr"],
    ["--skip-nodes", "--agent-addr", "192.0.2.1"],
    ["--agent-addr", SECRET, "--skip-nodes"],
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
    result = env.run(SKIP, "--inventory", SECRET)
    assert result.returncode == 2
    assert result.stderr == 'install: --inventory needs an absolute path, e.g. "$PWD/<file>"\n'
    assert env.log() == []


@pytest.mark.parametrize("value", [SECRET, "./" + SECRET, "~/" + SECRET])
def test_relative_wheelhouse(env, value):
    result = env.run(SKIP, "--wheelhouse", value)
    assert result.returncode == 2
    assert result.stderr == 'install: --wheelhouse needs an absolute path, e.g. "$PWD/<dir>"\n'
    assert result.stdout == ""
    assert env.log() == []


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help(env, flag):
    result = env.run(flag)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: install.sh ")
    assert "--skip-credential" in result.stdout
    assert "--skip-config" in result.stdout
    assert "--skip-nodes" in result.stdout
    assert "--agent-addr IPV4" in result.stdout
    assert "--wheelhouse DIR: passed to setup-runtime-user.sh" in result.stdout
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
    result = env.run(SKIP)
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
        result = env.run(SKIP)
    finally:
        env.runtime.chmod(0o755)
    assert result.returncode == 1
    assert "is missing, not a regular executable file" in result.stderr
    assert env.children() == []
    assert env.calls("sudo") == []


def test_untrusted_sudo_in_path(env):
    (env.bin / "sudo").chmod(0o777)
    result = env.run(SKIP)
    assert result.returncode == 1
    assert result.stderr == (
        "install: untrusted sudo command (directory or file writable by group/other); fix PATH\n"
    )
    assert env.log() == []


@pytest.mark.parametrize("path", ["", "relative/bin:/usr/bin", "/usr/bin::/bin"])
def test_bad_path(env, path):
    result = env.run(SKIP, env={"PATH": path})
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
    # only the stderr of "locale charmap" is dropped; nothing is written
    assert set(targets) <= {"&2", "/dev/null"}, targets
    assert targets.count("/dev/null") == 1
    assert code.count("2>/dev/null") == 1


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
    assert "--agent-addr" in text
    assert "--skip-nodes" in text
    assert "ansible-inventory -i <inventory> --graph" in text
    assert "--check --diff" in text
    assert "changed=0" in text
    assert "ostack_skip_ssh_verify" in text
    assert "still run by hand" not in text
    assert "not automated yet" not in text
    assert "--yes" not in text


def test_header_documents_wheelhouse():
    assert "--wheelhouse DIR: passed to setup-runtime-user.sh" in " ".join(
        line.lstrip("#").strip() for line in RAW.splitlines()[:40]
    )


def test_readme_documents_wheelhouse_for_install_sh():
    start = README.index("#### One command: `runtime/install.sh`")
    text = " ".join(README[start : README.index("\n#### ", start + 1)].split())
    assert "runtime/install.sh --skip-nodes --wheelhouse" in text
    assert "`--wheelhouse` passed on" in text


def test_readme_install_table_lists_node_steps():
    text = _install_section()
    assert "| 2 node inventory |" in text
    assert "| 3 node wrapper |" in text
    assert "2-3 node wrapper" not in text


def test_install_md_points_to_install_sh():
    text = " ".join((ROOT / "node-wrapper" / "INSTALL.md").read_text(encoding="utf-8").split())
    assert "runtime/install.sh" in text
