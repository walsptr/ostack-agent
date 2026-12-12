"""Tests for runtime/write-agent-ssh-trust.sh (node host keys for ostack-agent).

Fakes for ``ansible-inventory``, ``ansible``, ``sudo``, ``getent``, ``id``,
``python3`` and a key scanner are put first in the PATH given to the script.
The fake ``python3`` logs its argv and runs the real interpreter, so the real
inventory and host key filters run; it can fail one filter step on request.
The fake ``ansible`` prints the scrubbed ``--one-line`` slurp fixture
``tests/fixtures/rhosp/node_host_keys/ok.txt`` (or the canned output of the
test) and logs its argv, its ``ANSIBLE_*`` environment and the command line
of its parent (``timeout``). The fakes read their configuration from the
directory named by ``FAKE_STATE`` (the fake agent python has that path built
in, because ``env -i`` clears the environment). The fake ``sudo`` runs the
rest of its argv (``/usr/bin/env -i ...``) as the test user. The fake agent
python records its argv and stdin and runs the real ``ssh_writer`` with the
temporary agent home, so ``write`` only ever touches ``tmp_path``. The
confirmation is answered through a pseudo terminal.
"""

import base64
import importlib.util
import io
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

from ostack_agent import ssh_writer

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "write-agent-ssh-trust.sh"
RAW = SCRIPT.read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
BASH = shutil.which("bash") or "/bin/bash"
INVENTORIES = ROOT / "tests" / "fixtures" / "rhosp" / "inventory"
OUTPUTS = ROOT / "tests" / "fixtures" / "rhosp" / "node_host_keys"
LEAK = (INVENTORIES / "leak.json").read_bytes()
SLURP_OK = (OUTPUTS / "ok.txt").read_bytes()
FILTER = ROOT / "runtime" / "minimize-inventory.py"
KEYS_FILTER = ROOT / "runtime" / "node-host-keys.py"
TARGETS = (
    "overcloud-computeinstanceha-0=2001:db8::30,overcloud-controller-0=192.0.2.10,"
    "overcloud-controller-1=192.0.2.11,overcloud-controller-2=192.0.2.12,"
    "overcloud-novacompute-0=192.0.2.20,overcloud-novacompute-1=192.0.2.21"
)
NODES = ",".join(item.split("=")[0] for item in TARGETS.split(","))
SLURP_ARGV = [
    "--one-line",
    "-m",
    "ansible.builtin.slurp",
    "-a",
    "src=/etc/ssh/ssh_host_ed25519_key.pub",
]
KEYSCAN = "ssh-" + "keyscan"
SUDO_PREFIX = ["-n", "/usr/sbin/runuser", "-u", "ostack-agent", "--", "/usr/bin/env", "-i"]
WRITER = ["-I", "-m", "ostack_agent.ssh_writer"]
USAGE_LINE = "write-agent-ssh-trust: invalid arguments (see --help)\n"
PROMPT = "Write this to ~ostack-agent/.ssh/known_hosts and ~ostack-agent/.ssh/config? [y/N] "
KEYS_LINE = (
    "host keys: 6 nodes (ed25519, read from /etc/ssh/ssh_host_ed25519_key.pub with Ansible slurp)\n"
)
KEYS_HINT = "cannot read the host keys of the nodes; nothing sent to ostack-agent"
SECRET_ARG = "FAKE-arg-0042"  # noqa: S105 - fake value
WRITE_OK = (
    "ssh writer: updated ~/.ssh/known_hosts (6 key(s) added)\n"
    "ssh writer: updated ~/.ssh/config (managed block new)\n"
)


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nk = _load(KEYS_FILTER, "node_host_keys_for_script")


def _keys_bytes():
    out = io.BytesIO()
    assert nk.main(["keys", TARGETS], stdin=io.BytesIO(SLURP_OK), stdout=out) == 0
    return out.getvalue()


KEYS = _keys_bytes()

pytestmark = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)

# --- fakes -------------------------------------------------------------------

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

FAKES = {
    "ansible-inventory": """
log({"cmd": "ansible-inventory", "argv": sys.argv[1:], "stdin_tty": os.isatty(0),
     "cwd": os.getcwd(), "lc_all": os.environ.get("LC_ALL")})
if flag("inv_stderr"):
    with open(os.path.join(STATE, "inv_stderr"), "rb") as fh:
        sys.stderr.buffer.write(fh.read())
    sys.stderr.flush()
else:
    sys.stderr.write("[WARNING]: ansible-stderr-marker\\n")
with open(os.path.join(STATE, "inventory_output"), "rb") as fh:
    sys.stdout.buffer.write(fh.read())
sys.exit(int(value("inv_rc", "0")))
""",
    "ansible": """
with open("/proc/%d/cmdline" % os.getppid(), "rb") as fh:
    parent = [a.decode() for a in fh.read().split(b"\\0") if a]
log({"cmd": "ansible", "argv": sys.argv[1:], "stdin_tty": os.isatty(0), "cwd": os.getcwd(),
     "lc_all": os.environ.get("LC_ALL"),
     "stdin": sys.stdin.read(), "parent": parent,
     "env": {k: v for k, v in os.environ.items() if k.startswith("ANSIBLE_")}})
sys.stderr.write("[WARNING]: ansible-stderr-marker 192.0.2.99\\n")
out = sys.stdout.buffer
if flag("ansible_big"):
    try:
        out.write(b"x" * int(value("ansible_big", "0")))
        out.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        sys.exit(141)
    sys.exit(0)
name = "ansible_output" if flag("ansible_output") else "slurp_ok"
with open(os.path.join(STATE, name), "rb") as fh:
    out.write(fh.read())
sys.exit(int(value("ansible_rc", "0")))
""",
    "sudo": f"""
log({{"cmd": "sudo", "argv": sys.argv[1:], "env": dict(os.environ)}})
if sys.argv[1:8] != {SUDO_PREFIX!r} or flag("sudo_deny"):
    sys.stderr.write("sudo: a password is required\\n")
    sys.exit(1)
os.execv("/usr/bin/env", sys.argv[6:])
""",
    "getent": """
log({"cmd": "getent", "argv": sys.argv[1:]})
args = sys.argv[1:]
if args == ["passwd", "ostack-agent"] and not flag("no_user"):
    print("ostack-agent:x:1500:1500:OStack Agent:" + value("home", "") + ":/bin/bash")
elif args == ["passwd", value("uid", "")] and not flag("no_operator"):
    print("stack:x:" + args[1] + ":1000:Stack:" + value("op_home", "") + ":/bin/bash")
else:
    sys.exit(2)
""",
    "python3": f"""
args = sys.argv[1:]
step = "minimize" if args[2:3] and args[2].endswith("minimize-inventory.py") else (
    args[3] if len(args) > 3 else "")
log({{"cmd": "python3", "argv": args, "step": step, "stdin_tty": os.isatty(0)}})
if flag(step + "_rc"):
    sys.stdin.buffer.read()
    sys.exit(int(value(step + "_rc", "1")))
if flag(step + "_output"):
    sys.stdin.buffer.read()
    with open(os.path.join(STATE, step + "_output"), "rb") as fh:
        sys.stdout.buffer.write(fh.read())
    sys.exit(0)
os.execv({sys.executable!r}, [{sys.executable!r}, *args])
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
    KEYSCAN: """
log({"cmd": "keyscan", "argv": sys.argv[1:]})
sys.exit(1)
""",
}

# The agent python: env -i clears FAKE_STATE, so the state path is built in.
_FAKE_PYTHON = """\
import io, json, os, sys
STATE = {state!r}
HOME = {home!r}
sys.path.insert(0, {src!r})
args = sys.argv[1:]
data = sys.stdin.buffer.read()
with open(os.path.join(STATE, "log"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cmd": "python", "argv": args, "env": dict(os.environ)}}) + "\\n")
count = len([n for n in os.listdir(STATE) if n.startswith("stdin.")])
with open(os.path.join(STATE, "stdin." + str(count)), "wb") as fh:
    fh.write(data)
mode = args[3] if len(args) > 3 else ""
canned = os.path.join(STATE, mode + "_output")
if os.path.exists(canned):
    with open(canned, "rb") as fh:
        sys.stdout.buffer.write(fh.read())
    sys.exit(0)
override = os.path.join(STATE, mode + "_rc")
if os.path.exists(override):
    with open(override, encoding="utf-8") as fh:
        sys.exit(int(fh.read().strip()))
if args[:3] == ["-I", "-m", "ostack_agent.ssh_writer"]:
    from ostack_agent import ssh_writer
    sys.exit(ssh_writer.main(args[3:], stdin=io.BytesIO(data), home=HOME))
sys.exit(3)
"""


def _write_exec(path, text, mode=0o755):
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


class Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.state = tmp_path / "fake"
        self.home = tmp_path / "agent-home"
        self.op_home = tmp_path / "stack-home"
        self.tmpdir = tmp_path / "tmpdir"
        self.cwd = tmp_path / "cwd"
        for path in (self.bin, self.state, self.tmpdir, self.cwd):
            path.mkdir()
        self.bin.chmod(0o755)
        self.python = self.home / "venv" / "bin" / "python"
        self.python.parent.mkdir(parents=True)
        self.home.chmod(0o755)
        body = _FAKE_PYTHON.format(
            state=str(self.state), home=str(self.home), src=str(ROOT / "src")
        )
        _write_exec(self.python, f"#!{sys.executable}\n{body}")
        for name, text in FAKES.items():
            _write_exec(self.bin / name, f"#!{sys.executable}\n{_FAKE_COMMON}{text}")
        self.inventory = self.op_home / "overcloud-deploy" / "overcloud"
        self.inventory.mkdir(parents=True)
        self.inventory = self.inventory / "tripleo-ansible-inventory.yaml"
        self.inventory.write_text("# fake inventory\n", encoding="utf-8")
        self.set("home", str(self.home))
        self.set("op_home", str(self.op_home))
        self.set("uid", str(os.getuid()))
        (self.state / "inventory_output").write_bytes(LEAK)
        (self.state / "slurp_ok").write_bytes(SLURP_OK)
        self.path = f"{self.bin}:/usr/bin:/bin"

    def set(self, name, value="1"):
        (self.state / name).write_text(value + "\n", encoding="utf-8")

    def set_bytes(self, name, data):
        (self.state / name).write_bytes(data)

    def _env(self, env, drop=()):
        full = {
            "PATH": self.path,
            "FAKE_STATE": str(self.state),
            "HOME": str(self.op_home),
            "TMPDIR": str(self.tmpdir),
        }
        full.update(env or {})
        for key in drop:
            full.pop(key, None)
        return full

    def run(self, *args, env=None):
        """Run with stdin from /dev/null (not a terminal)."""
        return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, str(SCRIPT), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=self._env(env),
            cwd=str(self.cwd),
        )

    def run_tty(self, *args, answer=b"y\n", bash_args=(), env=None, script=SCRIPT, cwd=None):
        """Run with stdin on a pseudo terminal; ``answer`` is typed ahead."""
        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
                [BASH, *bash_args, str(script), *args],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._env(env),
                cwd=str(cwd or self.cwd),
            )
        finally:
            os.close(slave)
        try:
            os.write(master, answer)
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

    def steps(self):
        """Commands and filter steps in log order (python3 shows its step)."""
        out = []
        for entry in self.log():
            if entry["cmd"] == "python3":
                out.append(entry["step"])
            elif entry["cmd"] == "python":
                out.append(entry["argv"][3] if entry["argv"][:3] == WRITER else "agent")
            elif entry["cmd"] in ("ansible-inventory", "ansible", "keyscan"):
                out.append(entry["cmd"])
        return out

    def writer_calls(self):
        return [a[3:] for a in self.calls("python") if a[:3] == WRITER]

    def stdins(self):
        names = sorted(
            (n for n in os.listdir(self.state) if n.startswith("stdin.")),
            key=lambda n: int(n.split(".")[1]),
        )
        return [(self.state / n).read_bytes() for n in names]

    def files(self):
        """All paths under tmp_path except the fake state directory."""
        out = set()
        for dirpath, dirnames, filenames in os.walk(self.tmp):
            if Path(dirpath) == self.state:
                dirnames[:] = []
                continue
            for name in dirnames + filenames:
                out.add(os.path.join(dirpath, name))
        return out


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def _assert_no_leak(env, result):
    for text in (result.stdout, result.stderr):
        assert "FAKE-" not in text
        assert "rabbit://" not in text
        assert '"_meta"' not in text
        assert "ansible-stderr-marker" not in text
    for entry in env.log():
        assert "FAKE-" not in json.dumps(entry), entry["cmd"]
    for data in env.stdins():
        assert b"FAKE-" not in data
    for dirpath, _dirs, filenames in os.walk(env.tmp):
        if Path(dirpath) == env.state:
            continue
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            with open(path, "rb") as fh:
                assert b"FAKE-" not in fh.read(), path


def _assert_no_node_values(text):
    for word in ("overcloud-", "192.0.2", "2001:db8", "AAAA", "root@"):
        assert word not in text, word


def _preview_text(home):
    out = io.BytesIO()
    err = io.StringIO()
    rc = ssh_writer.main(["preview"], stdin=io.BytesIO(KEYS), stdout=out, stderr=err, home=home)
    assert rc == 0, err.getvalue()
    return out.getvalue().decode("utf-8")


def _assert_not_written(env):
    assert env.writer_calls() in ([], [["check"]], [["check"], ["preview"]])
    assert not (env.home / ".ssh").exists()


# --- success -----------------------------------------------------------------


def test_success_preview_confirm_write(env):
    preview = _preview_text(str(env.home))
    before = env.files()
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"inventory: {env.inventory}\n" + KEYS_LINE + preview + WRITE_OK
    assert result.stderr == PROMPT
    assert env.calls("ansible-inventory") == [["-i", str(env.inventory), "--list"]]
    assert env.calls("ansible") == [["-i", str(env.inventory), *SLURP_ARGV, NODES]]
    assert env.writer_calls() == [["check"], ["preview"], ["write"]]
    assert env.stdins() == [KEYS, KEYS, KEYS]
    ssh = env.home / ".ssh"
    assert stat.S_IMODE(ssh.stat().st_mode) == 0o700
    for name in ("known_hosts", "config"):
        assert stat.S_IMODE((ssh / name).stat().st_mode) == 0o600
    assert (ssh / "known_hosts").read_text(encoding="ascii").count("ssh-ed25519") == 6
    assert env.files() - before == {str(ssh), str(ssh / "known_hosts"), str(ssh / "config")}
    assert os.listdir(env.tmpdir) == []
    _assert_no_leak(env, result)


def test_step_order(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    steps = env.steps()
    assert steps[0] == "ansible-inventory"
    # minimize and targets run in one pipe: both start, in either order.
    assert sorted(steps[1:3]) == ["minimize", "targets"]
    assert steps[3:] == ["ansible", "keys", "check", "preview", "write"]
    assert "keyscan" not in steps


def test_full_order_including_prerequisite(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    cmds = [e["cmd"] for e in env.log() if e["cmd"] in ("sudo", "ansible-inventory", "ansible")]
    assert cmds == ["sudo", "ansible-inventory", "ansible", "sudo", "sudo", "sudo"]


def test_filters_run_as_operator_with_fixed_argv(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    calls = sorted(env.calls("python3"), key=len)
    assert calls == [
        ["-I", "-S", str(FILTER)],
        ["-I", "-S", str(KEYS_FILTER), "targets"],
        ["-I", "-S", str(KEYS_FILTER), "keys", TARGETS],
    ]
    for entry in env.log():
        if entry["cmd"] == "python3":
            assert entry["stdin_tty"] is False


def test_ansible_slurp_env_timeout_and_stdin(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    (entry,) = [e for e in env.log() if e["cmd"] == "ansible"]
    assert entry["env"]["ANSIBLE_NOCOLOR"] == "1"
    assert entry["env"]["ANSIBLE_FORCE_COLOR"] == "0"
    assert entry["env"]["ANSIBLE_LOAD_CALLBACK_PLUGINS"] == "0"
    assert entry["stdin_tty"] is False
    assert entry["stdin"] == ""
    assert entry["cwd"] == "/"
    assert entry["parent"][:4] == ["/usr/bin/timeout", "-k", "10", "300"]
    argv = entry["argv"]
    for word in ("-b", "--become", "-e", "--extra-vars", "command", "shell", "raw", "-K"):
        assert word not in argv
    assert argv.count("-m") == 1
    assert argv.count("-a") == 1


def test_ansible_inventory_runs_with_no_stdin_and_from_root_dir(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    (entry,) = [e for e in env.log() if e["cmd"] == "ansible-inventory"]
    assert entry["stdin_tty"] is False
    assert entry["cwd"] == "/"


def test_every_sudo_call_uses_runuser_and_clean_env(env):
    result = env.run_tty(env={"OS_PASSWORD": "operator-password"})
    assert result.returncode == 0, result.stderr
    fixed = SUDO_PREFIX + [f"HOME={env.home}", "PATH=/usr/bin:/bin"]
    calls = env.calls("sudo")
    assert len(calls) == 4
    for argv in calls:
        assert argv[: len(fixed)] == fixed
        assert "operator-password" not in json.dumps(argv)
    assert calls[0][len(fixed) :] == ["/usr/bin/test", "-x", str(env.python)]
    assert calls[1][len(fixed) :] == [str(env.python), *WRITER, "check"]
    assert calls[2][len(fixed) :] == [str(env.python), *WRITER, "preview"]
    assert calls[3][len(fixed) :] == [str(env.python), *WRITER, "write"]
    for entry in env.log():
        if entry["cmd"] == "python":
            assert set(entry["env"]) <= {"HOME", "PATH", "PWD", "SHLVL", "_", "LC_CTYPE"}
            assert entry["env"]["HOME"] == str(env.home)


@pytest.mark.parametrize("answer", [b"y\n", b"Y\n", b"yes\n", b"YES\n", b"Yes\n"])
def test_yes_answers_write(env, answer):
    result = env.run_tty(answer=answer)
    assert result.returncode == 0, result.stderr
    assert env.writer_calls() == [["check"], ["preview"], ["write"]]


@pytest.mark.parametrize("answer", [b"n\n", b"\n", b"no\n", b"yy\n", b" y\n", b"\x04"])
def test_other_answers_not_written(env, answer):
    result = env.run_tty(answer=answer)
    assert result.returncode == 1
    assert result.stderr.endswith("write-agent-ssh-trust: not written\n")
    _assert_not_written(env)


UP_TO_DATE = (
    "ssh trust: ~ostack-agent/.ssh/known_hosts and ~ostack-agent/.ssh/config "
    "already up to date; nothing written\n"
)


def _snapshot(path):
    out = []
    for item in sorted(Path(path).rglob("*")) + [Path(path)]:
        st = os.lstat(item)
        data = item.read_bytes() if item.is_file() and not item.is_symlink() else None
        out.append((str(item), st.st_ino, st.st_mode, st.st_mtime_ns, data))
    return out


def test_second_run_is_unchanged_without_preview_or_prompt(env):
    assert env.run_tty().returncode == 0
    (env.state / "log").unlink()
    before = _snapshot(env.home / ".ssh")
    result = env.run_tty(answer=b"n\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"inventory: {env.inventory}\n" + KEYS_LINE + UP_TO_DATE
    assert result.stderr == ""
    assert PROMPT not in result.stderr
    assert env.writer_calls() == [["check"]]
    assert _snapshot(env.home / ".ssh") == before
    assert sorted(os.listdir(env.home / ".ssh")) == ["config", "known_hosts"]


def test_second_run_unchanged_without_a_terminal(env):
    assert env.run_tty().returncode == 0
    result = env.run()
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith(UP_TO_DATE)
    assert result.stderr == ""


def test_second_run_unchanged_with_stdin_closed(env):
    assert env.run_tty().returncode == 0
    (env.state / "log").unlink()
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, "-c", 'exec 0<&-; exec "$0" "$1"', BASH, str(SCRIPT)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env._env(None),
        cwd=str(env.cwd),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith(UP_TO_DATE)
    assert env.writer_calls() == [["check"]]


def test_one_file_changed_goes_through_preview_and_prompt(env):
    assert env.run_tty().returncode == 0
    config = env.home / ".ssh" / "config"
    config.write_bytes(b"Host bastion\n    User operator\n")  # managed block removed
    (env.state / "log").unlink()
    result = env.run_tty(answer=b"n\n")
    assert result.returncode == 1
    assert "ssh writer: preview, nothing written" in result.stdout
    assert PROMPT in result.stderr
    assert env.writer_calls() == [["check"], ["preview"]]


@pytest.mark.parametrize("code,expected", [("1", 1), ("2", 2), ("3", 1), ("120", 1)])
def test_check_failure_exit_code_without_preview(env, code, expected):
    env.set("check_rc", code)
    result = env.run_tty()
    assert result.returncode == expected
    assert result.stderr.endswith("nothing written\n")
    assert PROMPT not in result.stderr
    assert result.stdout == f"inventory: {env.inventory}\n" + KEYS_LINE
    assert env.writer_calls() == [["check"]]
    assert not (env.home / ".ssh").exists()


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"unchanged",
        b"differs",
        b"absent\n",
        b"Unchanged\n",
        b"unchanged\n\n",
        b"unchanged\ndiffers\n",
        b" unchanged\n",
        b"unchanged\n" + b"x" * 100,
        b"LEAKMARK-" + SECRET_ARG.encode() + b"\n",
        b"unchanged\nLEAKMARK\n",
    ],
)
def test_unexpected_check_answer_fails_closed(env, data):
    env.set_bytes("check_output", data)
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr == (
        "write-agent-ssh-trust: unexpected answer from the ssh writer check; nothing written\n"
    )
    assert "LEAKMARK" not in result.stdout + result.stderr
    assert SECRET_ARG not in result.stdout + result.stderr
    assert env.writer_calls() == [["check"]]
    assert not (env.home / ".ssh").exists()


def test_check_large_output_is_cut_and_fails_closed(env):
    env.set_bytes("check_output", b"unchanged\n" * 100_000)
    result = env.run_tty()
    assert result.returncode == 1
    assert env.writer_calls() == [["check"]]
    assert PROMPT not in result.stderr


def test_secrets_never_reach_the_agent_user(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    for data in env.stdins():
        assert data == KEYS
        assert b"password" not in data
    _assert_no_leak(env, result)


@pytest.mark.parametrize(
    "mode",
    [{"bash_args": ("-x",)}, {"env": {"SHELLOPTS": "xtrace"}}],
    ids=["bash-x", "shellopts"],
)
def test_xtrace_forced_off(env, mode):
    result = env.run_tty(**mode)
    assert result.returncode == 0, result.stderr
    assert "ssh_writer" not in result.stderr
    _assert_no_leak(env, result)


# --- no key scanning ------------------------------------------------------------------


def test_no_keyscan_in_the_script():
    assert KEYSCAN not in RAW
    assert "keyscan" not in RAW


def test_keyscan_never_called(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert env.calls("keyscan") == []


# --- ansible and filter failures ----------------------------------------------------------


@pytest.mark.parametrize("code", ["1", "2", "4", "124", "137"])
def test_ansible_failure_or_timeout_exit_1(env, code):
    env.set("ansible_rc", code)
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr == (
        "write-agent-ssh-trust: ansible could not read the host key of every node"
        f" (unreachable, failed or timed out); {KEYS_HINT}\n"
    )
    assert result.stdout == f"inventory: {env.inventory}\n"
    assert env.writer_calls() == []
    assert "keys" not in env.steps()
    _assert_no_node_values(result.stderr)


def test_ansible_output_over_4_mib_exit_1(env):
    env.set("ansible_big", str(4 * 1024 * 1024 + 1))
    result = env.run_tty()
    assert result.returncode == 1
    assert "larger than 4 MiB" in result.stderr
    assert env.writer_calls() == []
    assert len(result.stdout + result.stderr) < 1000


def test_ansible_output_of_4_mib_goes_to_the_filter(env):
    env.set("ansible_big", str(4 * 1024 * 1024))
    result = env.run_tty()
    assert result.returncode == 1
    assert "keys" in env.steps()
    assert result.stderr.endswith(f"write-agent-ssh-trust: {KEYS_HINT}\n")
    assert env.writer_calls() == []


@pytest.mark.parametrize("name", ["failed", "unreachable", "missing_host", "rsa_key"])
def test_bad_slurp_fixtures_fail_closed(env, name):
    env.set_bytes("ansible_output", (OUTPUTS / f"{name}.txt").read_bytes())
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr.startswith("node host keys: ")
    assert result.stderr.endswith(f"write-agent-ssh-trust: {KEYS_HINT}\n")
    assert result.stderr.count("\n") == 2
    _assert_no_node_values(result.stderr)
    assert env.writer_calls() == []


@pytest.mark.parametrize("step", ["minimize", "targets", "keys"])
def test_filter_step_failure_exit_1(env, step):
    env.set(step + "_rc", "1")
    result = env.run_tty()
    assert result.returncode == 1
    assert env.writer_calls() == []
    _assert_no_node_values(result.stderr)
    if step != "keys":
        assert env.calls("ansible") == []
        assert "cannot list the Controller and Compute nodes" in result.stderr
    else:
        assert result.stderr.endswith(f"write-agent-ssh-trust: {KEYS_HINT}\n")


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        b"host=192.0.2.10;id\n",
        b"-x=192.0.2.10\n",
        b"a=192.0.2.10,\n",
        b"a=192.0.2.10\nb=192.0.2.11\n",
        b"a=192.0.2.10 b\n",
        b"a\n",
    ],
)
def test_bad_targets_line_stops_before_ansible(env, data):
    env.set_bytes("targets_output", data)
    result = env.run_tty()
    assert result.returncode == 1
    assert "cannot list the Controller and Compute nodes" in result.stderr
    assert env.calls("ansible") == []
    assert env.writer_calls() == []


def _key_line(seed=1):
    blob = (11).to_bytes(4, "big") + b"ssh-ed25519" + (32).to_bytes(4, "big") + bytes([seed]) * 32
    return f"192.0.2.10 ssh-ed25519 {base64.b64encode(blob).decode()}\n".encode()


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        _key_line()[:-1],
        _key_line() + b"extra\n",
        _key_line().replace(b"ssh-ed25519", b"ssh-rsa"),
        _key_line().replace(b" ", b"  ", 1),
        b"192.0.2.10 ssh-ed25519 AAAA\n",
    ],
)
def test_bad_keys_output_never_reaches_the_agent(env, data):
    env.set_bytes("keys_output", data)
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr.endswith(f"write-agent-ssh-trust: {KEYS_HINT}\n")
    assert env.writer_calls() == []


def test_keys_output_over_1_mib(env):
    env.set_bytes("keys_output", _key_line() * (1024 * 1024 // len(_key_line()) + 1))
    result = env.run_tty()
    assert result.returncode == 1
    assert env.writer_calls() == []


def test_ansible_inventory_failure_exit_1(env):
    env.set("inv_rc", "1")
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr.endswith(
        "write-agent-ssh-trust: ansible-inventory --list failed (no Ansible ERROR line)\n"
    )
    assert "ansible-stderr-marker" not in result.stderr
    assert env.calls("python3") == []
    assert env.calls("ansible") == []


LOCALE_ERROR = "ERROR: Ansible requires the locale encoding to be UTF-8; Detected None."


def test_every_ansible_call_runs_with_utf8_locale(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    calls = [e for e in env.log() if e["cmd"] in ("ansible-inventory", "ansible")]
    assert [e["cmd"] for e in calls] == ["ansible-inventory", "ansible"]
    assert [e["argv"][2] for e in calls] == ["--list", "--one-line"]
    assert [e["lc_all"] for e in calls] == ["C.UTF-8", "C.UTF-8"]


def test_ansible_locale_only_on_ansible_calls():
    code = "\n".join(_code_lines())
    assert "export LC_ALL=C" in RAW.splitlines()
    assert "readonly ANSIBLE_LOCALE=C.UTF-8" in code
    assert code.count('LC_ALL="$ANSIBLE_LOCALE"') == 2
    assert 'LC_ALL="$ANSIBLE_LOCALE" "$ANSIBLE_INVENTORY" -i "$INVENTORY" --list' in code
    assert 'LC_ALL="$ANSIBLE_LOCALE" ANSIBLE_NOCOLOR=1' in code


def _inventory_fails_with(env, stderr):
    env.set("inv_rc", "1")
    (env.state / "inv_stderr").write_bytes(stderr)
    return env.run_tty()


def test_inventory_error_line_shown_and_nothing_else(env):
    stderr = (
        b"[WARNING]: LEAKMARK-warning 192.0.2.99\n"
        + LOCALE_ERROR.encode()
        + b"\nLEAKMARK-after password=FAKE-secret\nERROR: LEAKMARK-second error\n"
    )
    result = _inventory_fails_with(env, stderr)
    assert result.returncode == 1
    assert (
        result.stderr == f"write-agent-ssh-trust: ansible-inventory --list failed: {LOCALE_ERROR}\n"
    )
    assert "LEAKMARK" not in result.stdout + result.stderr
    assert "FAKE-" not in result.stdout + result.stderr
    assert "check the inventory file" not in result.stderr
    assert env.calls("python3") == []
    assert env.calls("ansible") == []


def test_inventory_error_line_first_line_without_newline(env):
    result = _inventory_fails_with(env, LOCALE_ERROR.encode())
    assert result.returncode == 1
    assert (
        result.stderr == f"write-agent-ssh-trust: ansible-inventory --list failed: {LOCALE_ERROR}\n"
    )


def test_inventory_failure_without_error_line_has_no_echo(env):
    result = _inventory_fails_with(
        env, b"[WARNING]: LEAKMARK-1\nERROR! LEAKMARK-2\n x ERROR: LEAKMARK-3\n"
    )
    assert result.returncode == 1
    assert (
        result.stderr
        == "write-agent-ssh-trust: ansible-inventory --list failed (no Ansible ERROR line)\n"
    )
    assert "LEAKMARK" not in result.stdout + result.stderr


def test_inventory_error_line_cleaned_and_cut(env):
    line = b"ERROR: a\x1b[31mb\x07c\td\xc3\xa9\r" + b"y" * 400 + b"LEAKMARK"
    result = _inventory_fails_with(env, b"noise\n" + line + b"\n")
    assert result.returncode == 1
    prefix = "write-agent-ssh-trust: ansible-inventory --list failed: "
    assert result.stderr.startswith(prefix)
    shown = result.stderr[len(prefix) : -1]
    assert shown.startswith("ERROR: a[31mbcd??y")
    assert len(shown) == 300
    assert shown.isascii() and shown.isprintable()
    assert "LEAKMARK" not in result.stderr
    assert result.stderr.count("\n") == 1


@pytest.mark.parametrize(
    ("word", "kept"),
    [
        ("password", "pass"),
        ("Passwd", "Pass"),
        ("SECRET", "SECRET"),
        ("token", "token"),
        ("transport_url", "transport_url"),
        ("private_key", "private_key"),
        ("ansible_ssh_pass", "ansible_ssh_pass"),
        ("ansible_become_pass", "ansible_become_pass"),
        ("api_key", "api_key"),
        ("credential", "credential"),
        ("Application_Credential_Secret", "Application_Credential"),
    ],
)
def test_inventory_error_line_redacted_after_secret_word(env, word, kept):
    stderr = f"ERROR: bad value for {word}=FAKE-value rabbit://u:FAKE-p@h in line 3\n"
    result = _inventory_fails_with(env, stderr.encode())
    assert result.returncode == 1
    assert result.stderr == (
        f"write-agent-ssh-trust: ansible-inventory --list failed: "
        f"ERROR: bad value for {kept} [REDACTED]\n"
    )
    assert "FAKE-" not in result.stderr


def test_inventory_error_line_only_from_first_64_kib(env):
    stderr = b"w" * 70000 + b"\n" + LOCALE_ERROR.encode() + b"\n"
    result = _inventory_fails_with(env, stderr)
    assert result.returncode == 1
    assert (
        result.stderr
        == "write-agent-ssh-trust: ansible-inventory --list failed (no Ansible ERROR line)\n"
    )


def test_large_inventory_stderr_does_not_break_success(env):
    (env.state / "inv_stderr").write_bytes(b"[WARNING]: LEAKMARK\n" * 100000)
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert "LEAKMARK" not in result.stdout + result.stderr


def test_inventory_without_controller_stops_before_ansible(env):
    (env.state / "inventory_output").write_bytes(
        json.dumps({"_meta": {"hostvars": {}}, "all": {"children": ["Compute"]}}).encode()
    )
    result = env.run_tty()
    assert result.returncode == 1
    assert "node host keys: no host in group Controller" in result.stderr
    assert env.calls("ansible") == []
    assert env.writer_calls() == []


# --- preview, confirmation and write ---------------------------------------------------------


def test_conflict_stops_without_prompt_and_write(env):
    ssh = env.home / ".ssh"
    ssh.mkdir(mode=0o700)
    ssh.chmod(0o700)
    known = ssh / "known_hosts"
    known.write_bytes(_key_line(seed=9))
    known.chmod(0o600)
    before = known.read_bytes()
    result = env.run_tty()
    assert result.returncode == 1
    assert "conflict:" in result.stderr
    assert result.stderr.endswith(
        ssh_writer.ERR_CONFLICT
        + "\nwrite-agent-ssh-trust: check failed or found a conflict; nothing written\n"
    )
    assert "preview" not in result.stdout
    assert PROMPT not in result.stderr
    assert env.writer_calls() == [["check"]]
    assert known.read_bytes() == before
    assert sorted(os.listdir(ssh)) == ["known_hosts"]


@pytest.mark.parametrize("code", ["1", "2", "3"])
def test_preview_failure_exit_1_without_prompt(env, code):
    env.set("preview_rc", code)
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr.endswith("nothing written\n")
    assert PROMPT not in result.stderr
    assert env.writer_calls() == [["check"], ["preview"]]


def test_no_tty_shows_preview_and_never_writes(env):
    result = env.run()
    assert result.returncode == 1
    assert "managed block new" in result.stdout
    assert result.stderr.endswith(
        "write-agent-ssh-trust: stdin is not a terminal; the confirmation needs one; not written\n"
    )
    _assert_not_written(env)


@pytest.mark.parametrize("code,expected", [("1", 1), ("2", 2), ("3", 1), ("120", 1)])
def test_write_failure_code_passed_on(env, code, expected):
    env.set("write_rc", code)
    result = env.run_tty()
    assert result.returncode == expected
    assert result.stderr.endswith("write-agent-ssh-trust: write failed\n")
    assert env.writer_calls() == [["check"], ["preview"], ["write"]]


def test_no_yes_option(env):
    for option in ("--yes", "-y", "--force"):
        result = env.run_tty(option)
        assert result.returncode == 2
    assert "--yes" not in RAW
    assert "--force" not in RAW


# --- usage, users and prerequisites ------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [SECRET_ARG],
        ["--" + SECRET_ARG],
        ["--inventory=" + SECRET_ARG],
        ["--inventory"],
        ["--inventory", "/a", "--inventory", "/" + SECRET_ARG],
        ["--inventory", "/a", SECRET_ARG],
        ["--cloud", SECRET_ARG],
        ["--log-timezone", "UTC"],
    ],
)
def test_usage_errors_exit_2_without_echo(env, args):
    before = env.files()
    result = env.run_tty(*args)
    assert result.returncode == 2
    assert result.stderr == USAGE_LINE
    assert result.stdout == ""
    assert env.log() == []
    assert env.files() == before


def test_help(env):
    result = env.run("--help")
    assert result.returncode == 0
    for word in ("--inventory", "slurp", "confirmation", "conflict", "no become"):
        assert word in result.stdout
    assert env.log() == []
    assert env.run("-h").stdout == result.stdout


def test_inventory_relative_path_exit_2(env):
    result = env.run_tty("--inventory", "rel/" + SECRET_ARG)
    assert result.returncode == 2
    assert SECRET_ARG not in result.stderr
    assert env.log() == []


def test_inventory_option_used(env):
    other = env.tmp / "inv" / SECRET_ARG
    other.parent.mkdir()
    other.write_text("# other\n", encoding="utf-8")
    result = env.run_tty("--inventory", str(other))
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible-inventory") == [["-i", str(other), "--list"]]
    assert env.calls("ansible") == [["-i", str(other), *SLURP_ARGV, NODES]]
    assert SECRET_ARG not in result.stdout + result.stderr


@pytest.mark.parametrize("kind", ["missing", "dir", "unreadable", "dangling"])
def test_inventory_option_unusable_exit_2(env, kind):
    target = env.tmp / SECRET_ARG
    if kind == "dir":
        target.mkdir()
    elif kind == "unreadable":
        target.write_text("x", encoding="utf-8")
        target.chmod(0)
    elif kind == "dangling":
        target.symlink_to(env.tmp / "nowhere")
    result = env.run_tty("--inventory", str(target))
    if kind == "unreadable" and os.access(target, os.R_OK):
        pytest.skip("file readable despite mode 0")
    assert result.returncode == 2
    assert SECRET_ARG not in result.stderr
    assert env.calls("ansible-inventory") == []


def test_two_inventories_exit_1(env):
    second = env.op_home / "overcloud-deploy" / "other"
    second.mkdir()
    (second / "tripleo-ansible-inventory.yaml").write_text("# b\n", encoding="utf-8")
    result = env.run_tty()
    assert result.returncode == 1
    assert "use --inventory PATH" in result.stderr
    assert env.calls("ansible-inventory") == []


@pytest.mark.parametrize("name,value", [("uid", "0"), ("uname", "ostack-agent")])
def test_wrong_user_exit_2(env, name, value):
    env.set(name, value)
    result = env.run_tty()
    assert result.returncode == 2
    assert result.stderr.startswith("write-agent-ssh-trust: must not be run as")
    assert {e["cmd"] for e in env.log()} <= {"id"}


def test_missing_agent_user_exit_1(env):
    env.set("no_user")
    result = env.run_tty()
    assert result.returncode == 1
    assert "setup-runtime-user.sh" in result.stderr
    assert env.calls("sudo") == []


def test_agent_python_not_executable_exit_1(env):
    env.python.chmod(0o644)
    result = env.run_tty()
    assert result.returncode == 1
    assert "setup-runtime-user.sh" in result.stderr
    assert len(env.calls("sudo")) == 1
    assert env.calls("ansible-inventory") == []


def test_sudo_denied_exit_1(env):
    env.set("sudo_deny")
    result = env.run_tty()
    assert result.returncode == 1
    assert "setup-runtime-user.sh" in result.stderr
    assert env.calls("ansible-inventory") == []


# --- PATH, command and filter trust -------------------------------------------------------------

COMMANDS = ["ansible-inventory", "ansible", "sudo", "getent", "id", "python3"]


@pytest.mark.parametrize(
    "path", ["{bin}:.:/usr/bin:/bin", "{bin}::/usr/bin", "bin:/usr/bin", "{bin}:/usr/bin:", ""]
)
def test_relative_or_empty_path_entry_exit_2(env, path):
    result = env.run_tty(env={"PATH": path.format(bin=env.bin)})
    assert result.returncode == 2
    assert env.log() == []


@pytest.mark.parametrize("cmd", COMMANDS)
def test_untrusted_command_dir_exit_1(env, cmd):
    bad = env.tmp / "badbin"
    bad.mkdir()
    shutil.copy2(env.bin / cmd, bad / cmd)
    bad.chmod(0o777)
    result = env.run_tty(env={"PATH": f"{bad}:{env.path}"})
    bad.chmod(0o755)
    assert result.returncode == 1
    assert "untrusted" in result.stderr
    assert env.log() == []


@pytest.mark.parametrize("cmd", COMMANDS)
def test_symlink_to_untrusted_dir_exit_1(env, cmd):
    loose = env.tmp / "loose"
    loose.mkdir()
    shutil.copy2(env.bin / cmd, loose / cmd)
    loose.chmod(0o777)
    (env.bin / cmd).unlink()
    (env.bin / cmd).symlink_to(loose / cmd)
    result = env.run_tty()
    loose.chmod(0o755)
    assert result.returncode == 1
    assert "untrusted" in result.stderr
    assert env.log() == []


@pytest.mark.parametrize("cmd", COMMANDS)
def test_missing_command_exit_1(env, cmd):
    (env.bin / cmd).unlink()
    result = env.run_tty(env={"PATH": str(env.bin)})
    assert result.returncode == 1
    assert f"command not found in PATH: {cmd}" in result.stderr
    assert env.log() == []


def _copy_script(env):
    runtime = env.tmp / "runtime"
    runtime.mkdir()
    runtime.chmod(0o755)
    shutil.copy2(SCRIPT, runtime / SCRIPT.name)
    for path in (FILTER, KEYS_FILTER):
        shutil.copy2(path, runtime / path.name)
        (runtime / path.name).chmod(0o644)
    return runtime


def test_filters_next_to_the_real_script_are_used(env):
    runtime = _copy_script(env)
    link = env.cwd / "trust.sh"
    link.symlink_to(runtime / SCRIPT.name)
    result = env.run_tty(script=link)
    assert result.returncode == 0, result.stderr
    used = {argv[2] for argv in env.calls("python3")}
    assert used == {str(runtime / FILTER.name), str(runtime / KEYS_FILTER.name)}


def test_relative_script_path(env):
    runtime = _copy_script(env)
    result = env.run_tty(script="runtime/" + SCRIPT.name, cwd=env.tmp)
    assert result.returncode == 0, result.stderr
    assert {argv[2] for argv in env.calls("python3")} == {
        str(runtime / FILTER.name),
        str(runtime / KEYS_FILTER.name),
    }


@pytest.mark.parametrize("which", [FILTER.name, KEYS_FILTER.name])
@pytest.mark.parametrize("kind", ["missing", "group-writable", "dir-writable", "symlink"])
def test_untrusted_filter_exit_1(env, which, kind):
    runtime = _copy_script(env)
    target = runtime / which
    if kind == "missing":
        target.unlink()
    elif kind == "group-writable":
        target.chmod(0o664)
    elif kind == "dir-writable":
        runtime.chmod(0o777)
    elif kind == "symlink":
        target.unlink()
        target.symlink_to(ROOT / "runtime" / which)
    result = env.run_tty(script=runtime / SCRIPT.name)
    runtime.chmod(0o755)
    assert result.returncode == 1
    if kind == "dir-writable":
        expected = FILTER.name
    else:
        expected = which
    assert result.stderr.endswith(
        f"write-agent-ssh-trust: runtime/{expected} is missing or writable by group/other\n"
    )
    assert env.calls("ansible-inventory") == []
    assert env.calls("python3") == []
    assert env.calls("sudo") == []


# --- static checks ------------------------------------------------------------------------------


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
    assert "set -euo pipefail" in RAW
    assert "umask 077" in RAW


def _code_lines():
    return [line for line in RAW.splitlines() if not line.lstrip().startswith("#")]


def test_no_network_eval_or_shell_c():
    code = "\n".join(_code_lines())
    for word in ("curl", "wget", "eval", "bash -c", "sh -c", "mktemp", "<<<", "<<"):
        assert word not in code, word
    for line in code.splitlines():
        assert not re.match(r"\s*(ssh|scp|sftp)\s", line), line
    targets = re.findall(r"(?:^|\s)\d*>>?\s*([^\s)]+)", code)
    assert targets
    # Besides stderr and /dev/null only descriptor copies (the stderr pipe of
    # ansible-inventory): never a file.
    assert set(targets) <= {"&2", "/dev/null", "&1", "&3", "&4"}, targets


def test_ansible_command_is_fixed_slurp_only():
    code = "\n".join(_code_lines())
    runs = [line for line in _code_lines() if '"$ANSIBLE" ' in line and "check_trusted" not in line]
    assert len(runs) == 1
    assert "-m ansible.builtin.slurp" in code
    assert "-a 'src=/etc/ssh/ssh_host_ed25519_key.pub'" in code
    assert '"$TIMEOUT" -k 10 "$ANSIBLE_TIMEOUT"' in code
    assert "readonly ANSIBLE_TIMEOUT=300" in RAW
    assert "readonly TIMEOUT=/usr/bin/timeout" in RAW
    assert "readonly HEAD=/usr/bin/head" in RAW
    for word in ("--become", " -b ", "--extra-vars", " -e ", "shell", "ansible.builtin.command"):
        assert word not in code, word


def test_sudo_only_in_as_agent():
    uses = [line for line in _code_lines() if '"$SUDO" ' in line and "check_trusted" not in line]
    assert uses == [
        '    "$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i'
        ' HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$@"'
    ]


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
        "check_filter() {",
        "passwd_home() {",
        "as_agent() {",
    ):
        assert block(RAW, start) == block(other, start), start


def test_ansible_error_line_identical_in_both_writers():
    """The ansible_error_line function body is byte-identical in both scripts."""
    other = (ROOT / "runtime" / "write-agent-config.sh").read_text(encoding="utf-8")

    def body(text):
        start = "\nansible_error_line() {\n"
        assert text.count(start) == 1
        begin = text.index(start)
        return text[begin : text.index("\n}\n", begin) + 3]

    assert body(RAW) == body(other)
    assert "    for word in pass secret token transport_url key credential; do\n" in body(RAW)


# --- README ------------------------------------------------------------------------------------


def _step5():
    start = README.index("### 5. ssh access to the nodes")
    return " ".join(README[start : README.index("\n### ", start + 1)].split())


def test_readme_documents_the_script():
    text = _step5()
    assert "runtime/write-agent-ssh-trust.sh" in text
    assert "`--inventory PATH`" in text
    assert "-m ansible.builtin.slurp" in text
    assert "-a 'src=/etc/ssh/ssh_host_ed25519_key.pub'" in text
    assert "no become option" in text
    assert "never scanned from the network" in text
    assert "asks for confirmation" in text
    assert "there is no option to skip it" in text
    assert "never replaces a key" in text
    assert "runtime/node-host-keys.py" in text
    start = text.index("runtime/write-agent-ssh-trust.sh")
    manual = text.index("Manual steps (reference)")
    assert start < manual
    assert KEYSCAN not in text[:manual]


def test_readme_documents_update_host_keys_no():
    """R4-9: the block, the manual example and the upgrade note."""
    text = _step5()
    manual = text.index("Manual steps (reference)")
    assert "`BatchMode`, `UpdateHostKeys no`" in text[:manual]
    assert "managed block replaced" in text[:manual]
    assert "-o UpdateHostKeys=no" in text[:manual]
    assert "IdentitiesOnly yes UpdateHostKeys no" in text[manual:]
    assert "known_hosts.old" in text[manual:]
