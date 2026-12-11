"""Tests for runtime/write-agent-config.sh (config.yaml from the TripleO inventory).

Fakes for ``ansible-inventory``, ``ansible``, ``sudo``, ``getent``, ``id`` and
``python3`` are put first in the PATH given to the script (the fake
``python3`` logs its argv and runs the real interpreter, so the real
inventory and time zone filters run). The fake ``ansible`` prints a
``--one-line`` stat result for every host of its pattern (``UTC`` by
default) or the canned output of the test. The script has no test-only
switch: the fakes read their configuration from the
directory named by ``FAKE_STATE`` (the fake agent python has that path built
in, because ``env -i`` clears the environment). The fake ``sudo`` runs the
rest of its argv (``/usr/bin/env -i ...``) as the test user. The fake agent
python records its argv and stdin and runs the real ``config_writer`` for
``preview`` (which opens no file); ``write`` is faked so that nothing is
written to the real home of the test user. The confirmation is answered
through a pseudo terminal.
"""

import importlib.util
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

from ostack_agent import config_writer

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "write-agent-config.sh"
RAW = SCRIPT.read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
BASH = shutil.which("bash") or "/bin/bash"
FIXTURES = ROOT / "tests" / "fixtures" / "rhosp" / "inventory"
LEAK = (FIXTURES / "leak.json").read_bytes()
FILTER = ROOT / "runtime" / "minimize-inventory.py"
TZ_FILTER = ROOT / "runtime" / "node-timezones.py"
NODES = (
    "overcloud-computeinstanceha-0,overcloud-controller-0,overcloud-controller-1,"
    "overcloud-controller-2,overcloud-novacompute-0,overcloud-novacompute-1"
)
STAT_ARGS = "path=/etc/localtime get_checksum=false get_mime=false get_attributes=false"
ANSIBLE_ARGV = ["--one-line", "-m", "ansible.builtin.stat", "-a", STAT_ARGS]
TZ_LINE = "log_timezone: UTC (from /etc/localtime on 6 nodes)\n"
TZ_HINT = (
    "write-agent-config: cannot read the time zone of the nodes; nothing written;"
    " set it with --log-timezone TZ\n"
)
_spec = importlib.util.spec_from_file_location("minimize_inventory", FILTER)
mi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mi)
MINIMAL = mi.minimize_bytes(LEAK)
SECRET_KEYS = (
    b"overcloud_admin_password",
    b"ansible_password",
    b"transport_url",
    b"mysql_root_password",
    b"keystone_admin_token",
    b"ssh_private_key",
    b'"vars"',
)
SUDO_PREFIX = ["-n", "/usr/sbin/runuser", "-u", "ostack-agent", "--", "/usr/bin/env", "-i"]
WRITER = ["-I", "-m", "ostack_agent.config_writer"]
MAX = 8 * 1024 * 1024
USAGE_LINE = "write-agent-config: invalid arguments (see --help)\n"
PROMPT = "Write this to ~ostack-agent/.config/ostack-agent/config.yaml? [y/N] "
SECRET_ARG = "FAKE-arg-0042"  # noqa: S105 - fake value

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
if flag("inv_big"):
    out = sys.stdout.buffer
    try:
        out.write(b"x" * int(value("inv_big", "0")))
        out.flush()
    except BrokenPipeError:
        sys.exit(141)
    sys.exit(0)
with open(os.path.join(STATE, "inventory_output"), "rb") as fh:
    sys.stdout.buffer.write(fh.read())
sys.exit(int(value("inv_rc", "0")))
""",
    "ansible": """
log({"cmd": "ansible", "argv": sys.argv[1:], "stdin_tty": os.isatty(0), "cwd": os.getcwd(),
     "lc_all": os.environ.get("LC_ALL"),
     "env": {k: v for k, v in os.environ.items() if k.startswith("ANSIBLE_")}})
sys.stderr.write("[WARNING]: ansible-stderr-marker\\n")
out = sys.stdout.buffer
if flag("ansible_big"):
    try:
        out.write(b"x" * int(value("ansible_big", "0")))
        out.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        sys.exit(141)
    sys.exit(0)
if flag("ansible_output"):
    with open(os.path.join(STATE, "ansible_output"), "rb") as fh:
        out.write(fh.read())
else:
    target = value("ansible_zone", "../usr/share/zoneinfo/UTC")
    for host in sys.argv[-1].split(","):
        result = {"changed": False, "stat": {"exists": True, "islnk": True,
                  "lnk_target": target, "lnk_source": "/usr/share/zoneinfo/UTC"}}
        out.write((host + " | SUCCESS => " + json.dumps(result) + "\\n").encode())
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
log({{"cmd": "python3", "argv": sys.argv[1:], "stdin_tty": os.isatty(0)}})
if flag("filter_rc"):
    sys.stdin.buffer.read()
    sys.exit(int(value("filter_rc", "1")))
if flag("filter_big"):
    sys.stdin.buffer.read()
    try:
        sys.stdout.buffer.write(b"{{}}" + b" " * int(value("filter_big", "0")))
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        sys.exit(141)
    sys.exit(0)
os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])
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
}

# The agent python: env -i clears FAKE_STATE, so the state path is built in.
_FAKE_PYTHON = """\
import io, json, os, sys
STATE = {state!r}
sys.path.insert(0, {src!r})
args = sys.argv[1:]
data = sys.stdin.buffer.read()
with open(os.path.join(STATE, "log"), "a", encoding="utf-8") as fh:
    fh.write(json.dumps({{"cmd": "python", "argv": args, "env": dict(os.environ)}}) + "\\n")
mode = args[3] if len(args) > 3 else ""
count = len([n for n in os.listdir(STATE) if n.startswith("stdin.")])
name = "check_stdin" if mode == "check" else "stdin." + str(count)
with open(os.path.join(STATE, name), "wb") as fh:
    fh.write(data)
override = os.path.join(STATE, mode + "_rc")
if os.path.exists(override):
    with open(override, encoding="utf-8") as fh:
        sys.exit(int(fh.read().strip()))
if mode == "check":
    path = os.path.join(STATE, "check_output")
    if os.path.exists(path):
        with open(path, "rb") as fh:
            sys.stdout.buffer.write(fh.read())
    else:
        sys.stdout.write("absent\\n")
    sys.exit(0)
if mode == "preview":
    from ostack_agent import config_writer
    sys.exit(config_writer.main(args[3:], stdin=io.BytesIO(data)))
if mode == "write":
    if os.path.exists(os.path.join(STATE, "write_exists")):
        sys.stderr.write(config_writer_exists + "\\n")
        sys.exit(1)
    print("config writer: wrote ~/.config/ostack-agent/config.yaml (6 nodes)")
    sys.exit(0)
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
        body = _FAKE_PYTHON.format(state=str(self.state), src=str(ROOT / "src")).replace(
            "config_writer_exists", repr(config_writer.ERR_EXISTS)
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
        self.set_output(LEAK)
        self.path = f"{self.bin}:/usr/bin:/bin"

    def set(self, name, value="1"):
        (self.state / name).write_text(value + "\n", encoding="utf-8")

    def set_output(self, data):
        (self.state / "inventory_output").write_bytes(data)

    def _env(self, env, drop):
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

    def run(self, *args, bash_args=(), env=None, drop=()):
        """Run with stdin from /dev/null (not a terminal)."""
        return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, *bash_args, str(SCRIPT), *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=self._env(env, drop),
            cwd=str(self.cwd),
        )

    def run_tty(self, *args, answer=b"y\n", bash_args=(), env=None):
        """Run with stdin on a pseudo terminal; ``answer`` is typed ahead."""
        master, slave = pty.openpty()
        try:
            proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
                [BASH, *bash_args, str(SCRIPT), *args],
                stdin=slave,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._env(env, ()),
                cwd=str(self.cwd),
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

    def all_writer_calls(self):
        """Argv after ``-I -m ostack_agent.config_writer`` of each writer run."""
        return [a[3:] for a in self.calls("python") if a[:3] == WRITER]

    def check_calls(self):
        """The ``check`` runs of the writer (stdin kept in ``check_stdin``)."""
        return [a for a in self.all_writer_calls() if a[:1] == ["check"]]

    def writer_calls(self):
        """The ``preview``/``write`` runs of the writer (stdin in ``stdin.N``)."""
        return [a for a in self.all_writer_calls() if a[:1] != ["check"]]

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
    for entry in env.log():
        assert "FAKE-" not in json.dumps(entry), entry["cmd"]
    for dirpath, _dirs, filenames in os.walk(env.tmp):
        if Path(dirpath) == env.state:
            continue
        for name in filenames:
            path = os.path.join(dirpath, name)
            if os.path.islink(path):
                continue
            with open(path, "rb") as fh:
                assert b"FAKE-" not in fh.read(), path


def _preview_text(*extra):
    """What the real writer prints for the leak fixture."""
    import io

    out = io.BytesIO()
    err = io.StringIO()
    argv = ["preview", "--cloud", "overcloud-reader", *extra]
    assert config_writer.main(argv, stdin=io.BytesIO(LEAK), stdout=out, stderr=err) == 0
    return out.getvalue().decode("utf-8"), err.getvalue()


# --- success -----------------------------------------------------------------


def test_success_preview_confirm_write(env):
    before = env.files()
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    preview, warnings = _preview_text("--log-timezone", "UTC")
    assert result.stdout == (
        f"inventory: {env.inventory}\n"
        + TZ_LINE
        + preview
        + "config writer: wrote ~/.config/ostack-agent/config.yaml (6 nodes)\n"
    )
    assert result.stderr == warnings + PROMPT
    assert env.calls("ansible-inventory") == [["-i", str(env.inventory), "--list"]]
    assert env.calls("ansible") == [["-i", str(env.inventory), *ANSIBLE_ARGV, NODES]]
    assert env.writer_calls() == [
        ["preview", "--cloud", "overcloud-reader", "--log-timezone", "UTC"],
        ["write", "--cloud", "overcloud-reader", "--log-timezone", "UTC"],
    ]
    assert env.stdins() == [MINIMAL, MINIMAL]
    # No temporary file, nothing new in TMPDIR, cwd or either home.
    assert env.files() == before
    assert os.listdir(env.tmpdir) == []
    _assert_no_leak(env, result)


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
    for argv in calls[1:]:
        assert argv[len(fixed) : len(fixed) + 4] == [str(env.python), *WRITER]
    for entry in env.log():
        if entry["cmd"] == "python":
            assert set(entry["env"]) <= {"HOME", "PATH", "PWD", "SHLVL", "_", "LC_CTYPE"}
            assert entry["env"]["HOME"] == str(env.home)


def test_options_reach_the_writer(env):
    result = env.run_tty(
        "--cloud", "other-cloud", "--log-timezone", "+07:00", "--force",
        "--inventory", str(env.inventory),
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    common = ["--cloud", "other-cloud", "--log-timezone", "+07:00"]
    assert env.writer_calls() == [["preview", *common], ["write", *common, "--force"]]
    # --inventory given: the path is not printed.
    assert "inventory:" not in result.stdout
    assert "log_timezone: '+07:00'" in result.stdout or "+07:00" in result.stdout


def test_force_only_on_write(env):
    result = env.run_tty("--force")
    assert result.returncode == 0, result.stderr
    preview, write = env.writer_calls()
    assert "--force" not in preview
    assert write[-1] == "--force"


@pytest.mark.parametrize("answer", [b"y\n", b"Y\n", b"yes\n", b"YES\n", b"Yes\n", b"yEs\n"])
def test_yes_answers_write(env, answer):
    result = env.run_tty(answer=answer)
    assert result.returncode == 0, result.stderr
    assert [c[0] for c in env.writer_calls()] == ["preview", "write"]


@pytest.mark.parametrize(
    "answer",
    [b"\n", b"n\n", b"no\n", b"N\n", b"yess\n", b" y\n", b"y \n", b"ye\n", b"yes ok\n", b"\x04"],
    ids=["empty", "n", "no", "N", "yess", "lead-space", "trail-space", "ye", "sentence", "eof"],
)
def test_other_answers_not_written(env, answer):
    result = env.run_tty(answer=answer)
    assert result.returncode == 1
    assert result.stderr.endswith("write-agent-config: not written\n")
    assert PROMPT in result.stderr
    assert [c[0] for c in env.writer_calls()] == ["preview"]
    assert "wrote" not in result.stdout


def test_trailing_newlines_ignored_same_bytes_for_preview_and_write(env):
    data = LEAK.rstrip(b"\n") + b"\n\n\n"
    env.set_output(data)
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert env.stdins() == [MINIMAL, MINIMAL]


# --- minimal inventory: what crosses to the agent user -------------------------------


def test_secrets_never_reach_the_agent_user(env):
    for key in (b"overcloud_admin_password", b"ansible_password", b"transport_url"):
        assert key in LEAK
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    stdins = env.stdins()
    assert [c[0] for c in env.writer_calls()] == ["preview", "write"]
    assert len(stdins) == 2
    for data in stdins:
        assert b"FAKE-" not in data
        assert b"rabbit://" not in data
        for key in SECRET_KEYS:
            assert key not in data, key
        inventory = json.loads(data)
        for name, body in inventory.items():
            if name == "_meta":
                for vars_ in body["hostvars"].values():
                    assert set(vars_) <= {"ctlplane_ip"}
            else:
                assert set(body) <= {"hosts", "children"}
    for entry in env.log():
        if entry["cmd"] in ("sudo", "python"):
            assert "FAKE-" not in json.dumps(entry)


def test_filter_runs_once_as_operator_with_fixed_argv(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    order = [e["cmd"] for e in env.log()]
    assert env.calls("python3") == [
        ["-I", "-S", str(FILTER)],
        ["-I", "-S", str(TZ_FILTER), "hosts"],
        ["-I", "-S", str(TZ_FILTER), "zone", NODES],
    ]
    for entry in env.log():
        if entry["cmd"] == "python3":
            assert entry["stdin_tty"] is False
    # After the listing, before any writer run; never through sudo.
    assert order.index("ansible-inventory") < order.index("python3") < order.index("python")
    for argv in env.calls("sudo"):
        assert str(FILTER) not in argv
        assert "-S" not in argv


@pytest.mark.parametrize(
    "data",
    [b"not json FAKE-x\n", b"[1]\n", b'{"Controller": {"hosts": "FAKE-x"}}\n', b"{" * 100000],
    ids=["text", "list", "bad-type", "deep"],
)
def test_bad_listing_rejected_before_the_agent_user(env, data):
    env.set_output(data)
    before = env.files()
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr.endswith(
        "write-agent-config: the inventory filter failed; nothing sent to ostack-agent\n"
    )
    assert "FAKE-" not in result.stdout + result.stderr
    assert env.writer_calls() == []
    assert env.stdins() == []
    assert len(env.calls("sudo")) == 1  # only the prerequisite check
    assert env.files() == before


def test_filter_failure_writer_not_called(env):
    env.set("filter_rc", "1")
    result = env.run_tty()
    assert result.returncode == 1
    assert "inventory filter failed" in result.stderr
    assert env.writer_calls() == []


def test_filter_output_over_8_mib_writer_not_called(env):
    env.set("filter_big", str(MAX))
    result = env.run_tty()
    assert result.returncode == 1
    assert "inventory filter failed" in result.stderr
    assert env.writer_calls() == []
    assert len(result.stdout + result.stderr) < 1000


def _copy_script(env):
    """A copy of the script and filters in their own directory (mode 755)."""
    runtime = env.tmp / "runtime"
    runtime.mkdir()
    runtime.chmod(0o755)
    shutil.copy2(SCRIPT, runtime / SCRIPT.name)
    for path in (FILTER, TZ_FILTER):
        shutil.copy2(path, runtime / path.name)
        (runtime / path.name).chmod(0o644)
    return runtime


def _copy_calls(runtime):
    return [
        ["-I", "-S", str(runtime / FILTER.name)],
        ["-I", "-S", str(runtime / TZ_FILTER.name), "hosts"],
        ["-I", "-S", str(runtime / TZ_FILTER.name), "zone", NODES],
    ]


def _run_copy(env, script):
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, str(script)],
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env._env(None, ()),
            cwd=str(env.cwd),
        )
    finally:
        os.close(slave)
    try:
        os.write(master, b"y\n")
        out, err = proc.communicate(timeout=60)
    finally:
        os.close(master)
    return proc.returncode, out.decode(), err.decode()


def test_filter_next_to_the_script_is_used(env):
    runtime = _copy_script(env)
    rc, _out, err = _run_copy(env, runtime / SCRIPT.name)
    assert rc == 0, err
    assert env.calls("python3") == _copy_calls(runtime)


def test_symlinked_script_uses_the_real_directory(env):
    runtime = _copy_script(env)
    link = env.tmp / "cwd" / "wac.sh"
    link.symlink_to(runtime / SCRIPT.name)
    rc, _out, err = _run_copy(env, link)
    assert rc == 0, err
    assert env.calls("python3") == _copy_calls(runtime)


def test_relative_script_path(env):
    runtime = _copy_script(env)
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, "runtime/" + SCRIPT.name],
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env._env(None, ()),
            cwd=str(env.tmp),
        )
    finally:
        os.close(slave)
    try:
        os.write(master, b"y\n")
        _out, err = proc.communicate(timeout=60)
    finally:
        os.close(master)
    assert proc.returncode == 0, err
    assert env.calls("python3") == _copy_calls(runtime)


@pytest.mark.parametrize("kind", ["missing", "group-writable", "dir-writable", "symlink"])
def test_untrusted_filter_exit_1(env, kind):
    runtime = _copy_script(env)
    target = runtime / FILTER.name
    if kind == "missing":
        target.unlink()
    elif kind == "group-writable":
        target.chmod(0o664)
    elif kind == "dir-writable":
        runtime.chmod(0o777)
    elif kind == "symlink":
        target.unlink()
        target.symlink_to(FILTER)
    rc, _out, err = _run_copy(env, runtime / SCRIPT.name)
    runtime.chmod(0o755)
    assert rc == 1
    assert err.endswith(
        "write-agent-config: runtime/minimize-inventory.py is missing or writable by group/other\n"
    )
    assert env.calls("ansible-inventory") == []
    assert env.calls("python3") == []
    assert env.calls("sudo") == []


# --- log time zone from the nodes ---------------------------------------------------

TZ_OUTPUTS = ROOT / "tests" / "fixtures" / "rhosp" / "node_timezones"


def _stat_line(host, target):
    stat_ = {"exists": True, "islnk": True, "lnk_target": target}
    return f"{host} | SUCCESS => {json.dumps({'changed': False, 'stat': stat_})}\n"


def _stat_output(targets):
    hosts = NODES.split(",")
    if isinstance(targets, str):
        targets = [targets] * len(hosts)
    return "".join(_stat_line(h, t) for h, t in zip(hosts, targets)).encode()


def test_zone_step_order_and_argv(env):
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    steps = []
    for entry in env.log():
        if entry["cmd"] == "python3":
            steps.append("zone" if "zone" in entry["argv"] else entry["argv"][-1])
        elif entry["cmd"] == "python" and entry["argv"][:3] == WRITER:
            steps.append(entry["argv"][3])
        elif entry["cmd"] in ("ansible-inventory", "ansible"):
            steps.append(entry["cmd"])
    assert steps == [
        "ansible-inventory", str(FILTER), "hosts", "ansible", "zone", "check", "preview",
        "write",
    ]  # fmt: skip
    # The zone line comes before the preview and the prompt.
    assert result.stdout.index(TZ_LINE) < result.stdout.index("platform: rhosp")
    (entry,) = [e for e in env.log() if e["cmd"] == "ansible"]
    assert entry["argv"] == ["-i", str(env.inventory), *ANSIBLE_ARGV, NODES]
    assert entry["stdin_tty"] is False
    assert entry["cwd"] == "/"
    assert entry["env"]["ANSIBLE_NOCOLOR"] == "1"
    assert entry["env"]["ANSIBLE_FORCE_COLOR"] == "0"
    assert entry["env"]["ANSIBLE_LOAD_CALLBACK_PLUGINS"] == "0"
    for word in ("-b", "--become", "-K", "-e", "--extra-vars", "-l", "--limit"):
        assert word not in entry["argv"]
    # Never through sudo, never as the agent user.
    for argv in env.calls("sudo"):
        assert "ansible" not in " ".join(argv)
    assert "ansible-stderr-marker" not in result.stderr
    _assert_no_leak(env, result)


def test_zone_uses_inventory_option_path(env):
    other = env.tmp / "inv" / SECRET_ARG
    other.parent.mkdir()
    other.write_text("# other\n", encoding="utf-8")
    result = env.run_tty("--inventory", str(other))
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible") == [["-i", str(other), *ANSIBLE_ARGV, NODES]]
    assert SECRET_ARG not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "target,zone",
    [
        ("../usr/share/zoneinfo/Asia/Jakarta", "Asia/Jakarta"),
        ("/usr/share/zoneinfo/Etc/UTC", "UTC"),
        ("../usr/share/zoneinfo/Europe/Amsterdam", "Europe/Amsterdam"),
    ],
)
def test_detected_zone_previewed_and_written(env, target, zone):
    env.set("ansible_zone", target)
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert f"log_timezone: {zone} (from /etc/localtime on 6 nodes)\n" in result.stdout
    common = ["--cloud", "overcloud-reader", "--log-timezone", zone]
    assert env.writer_calls() == [["preview", *common], ["write", *common]]
    preview, _warnings = _preview_text("--log-timezone", zone)
    assert preview in result.stdout
    assert f"log_timezone: {zone}" in preview


def test_explicit_timezone_never_runs_ansible(env):
    _write_exec(env.bin / "ansible", f"#!{sys.executable}\nimport sys\nsys.exit(99)\n")
    env.set("ansible_rc", "99")
    result = env.run_tty("--log-timezone", "+07:00")
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible") == []
    assert env.calls("python3") == [["-I", "-S", str(FILTER)]]
    assert "from /etc/localtime" not in result.stdout
    common = ["--cloud", "overcloud-reader", "--log-timezone", "+07:00"]
    assert env.writer_calls() == [["preview", *common], ["write", *common]]


def test_explicit_timezone_needs_no_ansible_command(env):
    (env.bin / "ansible").unlink()
    result = env.run_tty("--log-timezone", "UTC", env={"PATH": str(env.bin)})
    assert result.returncode == 0, result.stderr


def test_missing_ansible_without_timezone_exit_1(env):
    (env.bin / "ansible").unlink()
    result = env.run_tty(env={"PATH": str(env.bin)})
    assert result.returncode == 1
    assert "command not found in PATH: ansible\n" in result.stderr
    assert env.log() == []


def _assert_zone_failure(env, result, *expected):
    assert result.returncode == 1
    assert result.stderr.endswith(expected[-1])
    for text in expected[:-1]:
        assert text in result.stderr
    assert env.writer_calls() == []
    assert env.stdins() == []
    assert PROMPT not in result.stderr
    assert "log_timezone:" not in result.stdout
    for name in NODES.split(","):
        assert name not in result.stdout + result.stderr
    assert "ansible-stderr-marker" not in result.stderr
    _assert_no_leak(env, result)


@pytest.mark.parametrize(
    "name,message",
    [
        ("unreachable", "is unreachable or its stat of /etc/localtime failed"),
        ("failed", "is unreachable or its stat of /etc/localtime failed"),
        ("not_symlink", "is not a symlink"),
        ("right", "unknown zone"),
        ("traversal", "unknown zone"),
        ("missing_host", "missing from the ansible output"),
    ],
)
def test_zone_failures_fail_closed(env, name, message):
    # The fixture hosts are a subset of the six nodes: never a silent UTC.
    env.set("ansible_output", "")
    (env.state / "ansible_output").write_bytes((TZ_OUTPUTS / f"{name}.txt").read_bytes())
    result = env.run_tty()
    _assert_zone_failure(env, result, message, TZ_HINT)


@pytest.mark.parametrize(
    "targets,message",
    [
        (["../usr/share/zoneinfo/UTC"] * 5 + ["../usr/share/zoneinfo/Asia/Jakarta"], "different"),
        ("../usr/share/zoneinfo/posix/Asia/Jakarta", "unknown zone"),
        ("../usr/share/zoneinfo/../../etc/passwd", "unknown zone"),
    ],
    ids=["mixed", "posix", "traversal"],
)
def test_zone_failures_six_nodes(env, targets, message):
    env.set("ansible_output", "")
    (env.state / "ansible_output").write_bytes(_stat_output(targets))
    result = env.run_tty()
    _assert_zone_failure(env, result, message, TZ_HINT)


def test_zone_empty_ansible_output(env):
    env.set("ansible_output", "")
    (env.state / "ansible_output").write_bytes(b"")
    result = env.run_tty()
    _assert_zone_failure(env, result, "missing from the ansible output", TZ_HINT)


@pytest.mark.parametrize("code", ["2", "4", "124", "137"])
def test_ansible_failure_or_timeout_exit_1(env, code):
    env.set("ansible_rc", code)
    result = env.run_tty()
    _assert_zone_failure(
        env,
        result,
        "write-agent-config: ansible could not stat /etc/localtime on every node"
        " (unreachable, failed or timed out); " + TZ_HINT[len("write-agent-config: ") :],
    )
    assert env.calls("python3") == [
        ["-I", "-S", str(FILTER)],
        ["-I", "-S", str(TZ_FILTER), "hosts"],
    ]


def test_ansible_output_over_4_mib_exit_1(env):
    env.set("ansible_big", str(4 * 1024 * 1024 + 1))
    before = env.files()
    result = env.run_tty()
    _assert_zone_failure(env, result, "larger than 4 MiB", TZ_HINT[len("write-agent-config: ") :])
    assert len(result.stdout + result.stderr) < 1000
    assert env.files() == before


def test_ansible_runs_under_timeout():
    code = "\n".join(_code_lines())
    assert "readonly TIMEOUT=/usr/bin/timeout" in code
    assert '"$TIMEOUT" -k 10 "$ANSIBLE_TIMEOUT"' in code
    assert re.search(r"^readonly ANSIBLE_TIMEOUT=\d+$", code, re.M)


def test_host_named_like_a_group_stops_before_ansible(env):
    inventory = {
        "Controller": {"hosts": ["Compute"]},
        "Compute": {"hosts": []},
        "_meta": {"hostvars": {"Compute": {"ctlplane_ip": "192.0.2.10"}}},
    }
    env.set_output(json.dumps(inventory).encode())
    result = env.run_tty()
    assert result.returncode == 1
    assert "also a group name" in result.stderr
    assert result.stderr.endswith(TZ_HINT)
    assert env.calls("ansible") == []
    assert env.writer_calls() == []


@pytest.mark.parametrize("kind", ["missing", "group-writable", "dir-writable", "symlink"])
def test_untrusted_tz_filter_exit_1(env, kind):
    runtime = _copy_script(env)
    target = runtime / TZ_FILTER.name
    if kind == "missing":
        target.unlink()
    elif kind == "group-writable":
        target.chmod(0o664)
    elif kind == "dir-writable":
        runtime.chmod(0o777)
    elif kind == "symlink":
        target.unlink()
        target.symlink_to(TZ_FILTER)
    rc, _out, err = _run_copy(env, runtime / SCRIPT.name)
    runtime.chmod(0o755)
    assert rc == 1
    if kind == "dir-writable":
        assert err.endswith("is missing or writable by group/other\n")
    else:
        assert err.endswith(
            "write-agent-config: runtime/node-timezones.py is missing or writable by group/other\n"
        )
    assert env.calls("ansible-inventory") == []
    assert env.calls("ansible") == []
    assert env.calls("sudo") == []


def test_tz_filter_not_needed_with_explicit_timezone(env):
    runtime = _copy_script(env)
    (runtime / TZ_FILTER.name).unlink()
    master, slave = pty.openpty()
    try:
        proc = subprocess.Popen(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, str(runtime / SCRIPT.name), "--log-timezone", "UTC"],
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env._env(None, ()),
            cwd=str(env.cwd),
        )
    finally:
        os.close(slave)
    try:
        os.write(master, b"y\n")
        _out, err = proc.communicate(timeout=60)
    finally:
        os.close(master)
    assert proc.returncode == 0, err


def test_ansible_command_is_fixed_stat_only():
    code = "\n".join(_code_lines())
    assert code.count('"$ANSIBLE" -i') == 1
    assert code.count("-m ansible.builtin.stat") == 1
    assert (
        "-a 'path=/etc/localtime get_checksum=false get_mime=false get_attributes=false'"
    ) in code
    for word in (
        "--become", " -b ", "-b\n", "ansible.builtin.command", "ansible.builtin.shell",
        "ansible.builtin.raw", "-m command", "-m shell", "-m raw", "--extra-vars",
    ):  # fmt: skip
        assert word not in code, word
    # The module list is exactly one stat.
    modules = re.findall(r"-m\s+(\S+)", code)
    assert modules == [
        "ansible.builtin.stat", "ostack_agent.config_writer", "ostack_agent.config_writer",
    ]  # fmt: skip


# --- no terminal ----------------------------------------------------------------


def test_no_tty_shows_preview_and_never_writes(env):
    before = env.files()
    result = env.run()
    assert result.returncode == 1
    preview, warnings = _preview_text("--log-timezone", "UTC")
    assert result.stdout == f"inventory: {env.inventory}\n" + TZ_LINE + preview
    assert result.stderr == (
        warnings + "write-agent-config: stdin is not a terminal; the confirmation needs one;"
        " not written\n"
    )
    assert [c[0] for c in env.writer_calls()] == ["preview"]
    assert env.files() == before
    _assert_no_leak(env, result)


def test_no_yes_option(env):
    result = env.run_tty("--yes")
    assert result.returncode == 2
    assert result.stderr == USAGE_LINE
    assert "--yes" not in RAW.replace("y/yes", "")


# --- writer failures ------------------------------------------------------------


@pytest.mark.parametrize("code", [1, 2])
def test_preview_failure_stops_with_same_code(env, code):
    env.set("preview_rc", str(code))
    result = env.run_tty()
    assert result.returncode == code
    assert result.stderr.endswith("write-agent-config: preview failed; nothing written\n")
    assert PROMPT not in result.stderr
    assert [c[0] for c in env.writer_calls()] == ["preview"]


def test_preview_other_code_is_1(env):
    env.set("preview_rc", "120")
    result = env.run_tty()
    assert result.returncode == 1
    assert [c[0] for c in env.writer_calls()] == ["preview"]


def test_real_preview_rejects_inventory_without_controller(env):
    env.set_output(b'{"Compute": {"hosts": ["c0"]}, "_meta": {"hostvars": {}}}\n')
    result = env.run_tty("--log-timezone", "UTC")
    assert result.returncode == 1
    assert "no host in group Controller" in result.stderr
    assert result.stderr.endswith("write-agent-config: preview failed; nothing written\n")
    assert [c[0] for c in env.writer_calls()] == ["preview"]


def test_inventory_without_controller_stops_before_ansible(env):
    env.set_output(b'{"Compute": {"hosts": ["c0"]}, "_meta": {"hostvars": {}}}\n')
    result = env.run_tty()
    assert result.returncode == 1
    assert "no host in group Controller" in result.stderr
    assert result.stderr.endswith(TZ_HINT)
    assert env.calls("ansible") == []
    assert env.writer_calls() == []


def test_existing_config_without_force_is_not_retried(env):
    env.set("write_exists")
    result = env.run_tty()
    assert result.returncode == 1
    assert config_writer.ERR_EXISTS in result.stderr
    assert result.stderr.endswith("write-agent-config: write failed\n")
    assert [c[0] for c in env.writer_calls()] == ["preview", "write"]


@pytest.mark.parametrize("code", [1, 2])
def test_write_failure_code_passed_on(env, code):
    env.set("write_rc", str(code))
    result = env.run_tty()
    assert result.returncode == code
    assert [c[0] for c in env.writer_calls()] == ["preview", "write"]


# --- existing config.yaml: check before the preview (R4-5a) ---------------------------

UNCHANGED_LINE = "~ostack-agent/.config/ostack-agent/config.yaml unchanged; nothing to write\n"
DIFFERS_LINE = (
    "write-agent-config: ~ostack-agent/.config/ostack-agent/config.yaml exists with other"
    " content; nothing written; rerun with --force to replace it (the old file is backed up"
    " first)\n"
)
CHECK_FAILED = "write-agent-config: cannot compare with the existing config.yaml; nothing written\n"
CHECK_ODD = "write-agent-config: unexpected answer from the config writer check; nothing written\n"


def test_check_runs_before_preview_with_fixed_argv_and_minimal_input(env):
    result = env.run_tty("--force")
    assert result.returncode == 0, result.stderr
    common = ["--cloud", "overcloud-reader", "--log-timezone", "UTC"]
    assert env.all_writer_calls() == [
        ["check", *common],
        ["preview", *common],
        ["write", *common, "--force"],
    ]
    assert (env.state / "check_stdin").read_bytes() == MINIMAL
    for entry in env.log():
        if entry["cmd"] == "sudo" and "check" in entry["argv"]:
            assert entry["argv"][: len(SUDO_PREFIX)] == SUDO_PREFIX


@pytest.mark.parametrize("force", [False, True])
def test_unchanged_config_exits_0_without_preview_or_prompt(env, force):
    env.set("check_output", "unchanged")
    before = env.files()
    result = env.run(*(["--force"] if force else []))  # stdin is not a terminal
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"inventory: {env.inventory}\n" + TZ_LINE + UNCHANGED_LINE
    assert result.stderr == ""
    assert "[y/N]" not in result.stderr
    assert env.writer_calls() == []
    assert env.check_calls() == [["check", "--cloud", "overcloud-reader", "--log-timezone", "UTC"]]
    assert env.files() == before
    _assert_no_leak(env, result)


def test_unchanged_config_does_not_read_the_terminal(env):
    env.set("check_output", "unchanged")
    result = env.run_tty(answer=b"n\n")
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith(UNCHANGED_LINE)
    assert PROMPT not in result.stderr
    assert env.writer_calls() == []


def test_differs_without_force_stops_before_preview(env):
    env.set("check_output", "differs")
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr == DIFFERS_LINE
    assert PROMPT not in result.stderr
    assert "platform: rhosp" not in result.stdout
    assert env.writer_calls() == []


def test_differs_with_force_previews_confirms_and_writes_with_force(env):
    env.set("check_output", "differs")
    result = env.run_tty("--force")
    assert result.returncode == 0, result.stderr
    preview, warnings = _preview_text("--log-timezone", "UTC")
    assert result.stdout.endswith(
        preview + "config writer: wrote ~/.config/ostack-agent/config.yaml (6 nodes)\n"
    )
    assert result.stderr == warnings + PROMPT
    assert [c[0] for c in env.writer_calls()] == ["preview", "write"]
    assert env.writer_calls()[1][-1] == "--force"
    assert env.check_calls()[0][-1] != "--force"


def test_absent_keeps_preview_prompt_write(env):
    env.set("check_output", "absent")
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert PROMPT in result.stderr
    assert [c[0] for c in env.writer_calls()] == ["preview", "write"]


@pytest.mark.parametrize(
    "output",
    [
        "",
        "unchanged",
        "unchanged\n\n",
        " unchanged\n",
        "UNCHANGED\n",
        "same\n",
        "absent\nunchanged\n",
        "unchanged\r\n",
        "x" * 200 + "\n",
        SECRET_ARG + "\n",
    ],
    ids=["empty", "no-newline", "two-newlines", "lead-space", "upper", "other-word",
         "two-words", "crlf", "long", "secret"],
)  # fmt: skip
def test_other_check_output_fails_closed(env, output):
    (env.state / "check_output").write_text(output, encoding="utf-8")
    result = env.run_tty("--force")
    assert result.returncode == 1
    assert result.stderr == CHECK_ODD
    assert SECRET_ARG not in result.stdout + result.stderr
    assert env.writer_calls() == []


@pytest.mark.parametrize(("code", "expected"), [(1, 1), (2, 2), (3, 1), (120, 1)])
def test_check_failure_stops_before_preview(env, code, expected):
    env.set("check_rc", str(code))
    result = env.run_tty()
    assert result.returncode == expected
    assert result.stderr.endswith(CHECK_FAILED)
    assert PROMPT not in result.stderr
    assert env.writer_calls() == []


def test_readme_documents_the_unchanged_rerun():
    text = " ".join(README.split())
    assert "unchanged; nothing to write" in text
    assert "--force" in text


# --- usage errors ------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        [SECRET_ARG],
        ["--" + SECRET_ARG],
        ["--cloud=" + SECRET_ARG],
        ["--yes"],
        ["-y"],
        ["--cloud"],
        ["--log-timezone"],
        ["--inventory"],
        ["--cloud", "a", "--cloud", SECRET_ARG],
        ["--log-timezone", "UTC", "--log-timezone", SECRET_ARG],
        ["--inventory", "/a", "--inventory", "/" + SECRET_ARG],
        ["--force", "--force"],
        ["--force", SECRET_ARG],
        ["--cloud", "a", SECRET_ARG],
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
    for word in ("--inventory", "--cloud", "--log-timezone", "--force", "overcloud-reader"):
        assert word in result.stdout
    assert "confirmation" in result.stdout
    assert env.log() == []
    assert env.run("-h").stdout == result.stdout


def test_inventory_relative_path_exit_2(env):
    result = env.run_tty("--inventory", "rel/" + SECRET_ARG)
    assert result.returncode == 2
    assert SECRET_ARG not in result.stderr
    assert env.log() == []


# --- wrong user and prerequisites ----------------------------------------------------


@pytest.mark.parametrize("name,value", [("uid", "0"), ("uname", "ostack-agent")])
def test_wrong_user_exit_2(env, name, value):
    env.set(name, value)
    result = env.run_tty()
    assert result.returncode == 2
    assert result.stderr.startswith("write-agent-config: must not be run as")
    assert {e["cmd"] for e in env.log()} <= {"id"}


def test_missing_agent_user_exit_1(env):
    env.set("no_user")
    result = env.run_tty()
    assert result.returncode == 1
    assert "setup-runtime-user.sh" in result.stderr
    assert env.calls("sudo") == []
    assert env.calls("ansible-inventory") == []


@pytest.mark.parametrize("home", ["relative/home", "/", "/a:b"])
def test_bad_agent_passwd_entry_exit_1(env, home):
    env.set("home", home)
    result = env.run_tty()
    assert result.returncode == 1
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


# --- PATH and command trust ---------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["{bin}:.:/usr/bin:/bin", "{bin}::/usr/bin", "bin:/usr/bin", "{bin}:/usr/bin:", ""]
)
def test_relative_or_empty_path_entry_exit_2(env, path):
    result = env.run_tty(env={"PATH": path.format(bin=env.bin)})
    assert result.returncode == 2
    assert env.log() == []


@pytest.mark.parametrize("cmd", ["ansible-inventory", "ansible", "sudo", "getent", "id", "python3"])
def test_untrusted_command_dir_exit_1(env, cmd):
    bad = env.tmp / "badbin"
    bad.mkdir()
    shutil.copy2(env.bin / cmd, bad / cmd)
    bad.chmod(0o777)
    result = env.run_tty(env={"PATH": f"{bad}:{env.path}"})
    assert result.returncode == 1
    assert "untrusted" in result.stderr
    assert env.log() == []


@pytest.mark.parametrize("cmd", ["ansible-inventory", "ansible", "sudo", "getent", "id", "python3"])
def test_symlink_to_untrusted_dir_exit_1(env, cmd):
    loose = env.tmp / "loose"
    loose.mkdir()
    shutil.copy2(env.bin / cmd, loose / cmd)
    loose.chmod(0o777)
    (env.bin / cmd).unlink()
    (env.bin / cmd).symlink_to(loose / cmd)
    result = env.run_tty()
    assert result.returncode == 1
    assert "untrusted" in result.stderr
    assert env.log() == []


@pytest.mark.parametrize("cmd", ["ansible-inventory", "ansible", "sudo", "python3"])
def test_symlink_to_trusted_dir_ok(env, cmd):
    tight = env.tmp / "tight"
    tight.mkdir()
    shutil.copy2(env.bin / cmd, tight / cmd)
    tight.chmod(0o755)
    (env.bin / cmd).unlink()
    (env.bin / cmd).symlink_to(tight / cmd)
    result = env.run_tty()
    assert result.returncode == 0, result.stderr


def test_missing_command_exit_1(env):
    (env.bin / "ansible-inventory").unlink()
    result = env.run_tty(env={"PATH": str(env.bin)})
    assert result.returncode == 1
    assert "command not found in PATH: ansible-inventory" in result.stderr
    assert env.log() == []


# --- inventory selection -----------------------------------------------------------------


def test_inventory_option_used(env):
    other = env.tmp / "inv" / SECRET_ARG
    other.parent.mkdir()
    other.write_text("# other\n", encoding="utf-8")
    result = env.run_tty("--inventory", str(other))
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible-inventory") == [["-i", str(other), "--list"]]
    assert SECRET_ARG not in result.stdout + result.stderr


def test_inventory_option_symlink_followed(env):
    link = env.tmp / "link.yaml"
    link.symlink_to(env.inventory)
    result = env.run_tty("--inventory", str(link))
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible-inventory") == [["-i", str(link), "--list"]]


@pytest.mark.parametrize("kind", ["missing", "directory", "unreadable", "foreign", "dangling"])
def test_inventory_option_unusable_exit_2(env, kind):
    target = env.tmp / ("inv-" + SECRET_ARG)
    if kind == "directory":
        target.mkdir()
    elif kind == "unreadable":
        target.write_text("x", encoding="utf-8")
        target.chmod(0)
    elif kind == "foreign":
        target.write_text("x", encoding="utf-8")
        env.set("uid", str(os.getuid() + 1))
    elif kind == "dangling":
        target.symlink_to(env.tmp / "nowhere")
    result = env.run_tty("--inventory", str(target))
    assert result.returncode == 2
    assert SECRET_ARG not in result.stdout + result.stderr
    assert env.calls("ansible-inventory") == []
    assert env.calls("sudo") == []


def test_no_inventory_found_exit_1(env):
    shutil.rmtree(env.op_home / "overcloud-deploy")
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr == (
        "write-agent-config: no single ~/overcloud-deploy/*/tripleo-ansible-inventory.yaml"
        " found; use --inventory PATH\n"
    )
    assert env.calls("ansible-inventory") == []


def test_two_inventories_exit_1(env):
    second = env.op_home / "overcloud-deploy" / "edge" / "tripleo-ansible-inventory.yaml"
    second.parent.mkdir()
    second.write_text("# edge\n", encoding="utf-8")
    result = env.run_tty()
    assert result.returncode == 1
    assert "use --inventory PATH" in result.stderr
    assert env.calls("ansible-inventory") == []


def test_discovery_uses_passwd_home_not_home_env(env):
    elsewhere = env.tmp / "elsewhere"
    (elsewhere / "overcloud-deploy" / "x").mkdir(parents=True)
    (elsewhere / "overcloud-deploy" / "x" / "tripleo-ansible-inventory.yaml").write_text("")
    result = env.run_tty(env={"HOME": str(elsewhere)})
    assert result.returncode == 0, result.stderr
    assert env.calls("ansible-inventory") == [["-i", str(env.inventory), "--list"]]


def test_discovered_inventory_foreign_exit_1(env):
    env.set("uid", str(os.getuid() + 1))
    result = env.run_tty()
    assert result.returncode == 1
    assert "use --inventory PATH" in result.stderr
    assert env.calls("ansible-inventory") == []


def test_operator_passwd_missing_exit_1(env):
    env.set("no_operator")
    result = env.run_tty()
    assert result.returncode == 1
    assert env.calls("ansible-inventory") == []


# --- ansible-inventory output ------------------------------------------------------------


def test_ansible_inventory_failure_exit_1(env):
    env.set("inv_rc", "4")
    result = env.run_tty()
    assert result.returncode == 1
    assert result.stderr.endswith(
        "write-agent-config: ansible-inventory --list failed (no Ansible ERROR line)\n"
    )
    assert "ansible-stderr-marker" not in result.stderr
    assert env.calls("python") == []
    _assert_no_leak(env, result)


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


REAL_ANSIBLE_INVENTORY = shutil.which("ansible-inventory")


@pytest.mark.skipif(REAL_ANSIBLE_INVENTORY is None, reason="no real ansible-inventory in PATH")
@pytest.mark.parametrize("mode", ["--list", "--graph"])
def test_real_ansible_inventory_runs_with_the_script_locale(tmp_path, mode):
    """The real ansible-inventory runs with the env of the scripts' calls."""
    inventory = tmp_path / "inventory.yaml"
    inventory.write_text(
        "Controller:\n  hosts:\n    overcloud-controller-0:\n"
        "      ctlplane_ip: 192.0.2.10\n      ansible_connection: local\n",
        encoding="utf-8",
    )
    # The scripts keep the operator's environment (PATH included) and only set
    # LC_ALL for the call; Ansible state goes to tmp_path, not the real home.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ANSIBLE_", "LC_"))}
    env.update(
        LC_ALL="C.UTF-8",
        ANSIBLE_HOME=str(tmp_path / "ansible-home"),
        ANSIBLE_LOCAL_TEMP=str(tmp_path / "ansible-tmp"),
    )
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, fictional inventory
        [REAL_ANSIBLE_INVENTORY, "-i", str(inventory), mode],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        cwd="/",
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "overcloud-controller-0" in result.stdout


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
    assert result.stderr == f"write-agent-config: ansible-inventory --list failed: {LOCALE_ERROR}\n"
    assert "LEAKMARK" not in result.stdout + result.stderr
    assert "FAKE-" not in result.stdout + result.stderr
    assert "check the inventory file" not in result.stderr
    assert env.calls("python") == []
    _assert_no_leak(env, result)


def test_inventory_error_line_first_line_without_newline(env):
    result = _inventory_fails_with(env, LOCALE_ERROR.encode())
    assert result.returncode == 1
    assert result.stderr == f"write-agent-config: ansible-inventory --list failed: {LOCALE_ERROR}\n"


def test_inventory_failure_without_error_line_has_no_echo(env):
    result = _inventory_fails_with(
        env, b"[WARNING]: LEAKMARK-1\nERROR! LEAKMARK-2\n x ERROR: LEAKMARK-3\n"
    )
    assert result.returncode == 1
    assert (
        result.stderr
        == "write-agent-config: ansible-inventory --list failed (no Ansible ERROR line)\n"
    )
    assert "LEAKMARK" not in result.stdout + result.stderr


def test_inventory_error_line_cleaned_and_cut(env):
    line = b"ERROR: a\x1b[31mb\x07c\td\xc3\xa9\r" + b"y" * 400 + b"LEAKMARK"
    result = _inventory_fails_with(env, b"noise\n" + line + b"\n")
    assert result.returncode == 1
    prefix = "write-agent-config: ansible-inventory --list failed: "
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
        f"write-agent-config: ansible-inventory --list failed: "
        f"ERROR: bad value for {kept} [REDACTED]\n"
    )
    assert "FAKE-" not in result.stderr


def test_inventory_error_line_only_from_first_64_kib(env):
    stderr = b"w" * 70000 + b"\n" + LOCALE_ERROR.encode() + b"\n"
    result = _inventory_fails_with(env, stderr)
    assert result.returncode == 1
    assert (
        result.stderr
        == "write-agent-config: ansible-inventory --list failed (no Ansible ERROR line)\n"
    )


def test_large_inventory_stderr_does_not_break_success(env):
    (env.state / "inv_stderr").write_bytes(b"[WARNING]: LEAKMARK\n" * 100000)
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert "LEAKMARK" not in result.stdout + result.stderr


def test_ansible_inventory_empty_output_exit_1(env):
    env.set_output(b"")
    result = env.run_tty()
    assert result.returncode == 1
    assert env.calls("python") == []


def test_output_over_8_mib_exit_1(env):
    env.set("inv_big", str(MAX + 1))
    before = env.files()
    result = env.run_tty()
    assert result.returncode == 1
    assert "larger than 8 MiB" in result.stderr
    assert env.calls("python") == []
    assert env.files() == before
    assert len(result.stdout + result.stderr) < 1000


def test_output_of_8_mib_passed_on(env):
    env.set_output(LEAK.rstrip(b"\n") + b" " * (MAX - len(LEAK.rstrip(b"\n"))))
    result = env.run_tty()
    assert result.returncode == 0, result.stderr
    assert env.stdins() == [MINIMAL, MINIMAL]


@pytest.mark.parametrize(
    "mode",
    [{"bash_args": ("-x",)}, {"env": {"SHELLOPTS": "xtrace"}}],
    ids=["bash-x", "shellopts"],
)
def test_xtrace_forced_off(env, mode):
    result = env.run_tty(**mode)
    assert result.returncode == 0, result.stderr
    assert "config_writer" not in result.stderr
    _assert_no_leak(env, result)


# --- static checks ---------------------------------------------------------------------------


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


def _code_lines():
    return [line for line in RAW.splitlines() if not line.lstrip().startswith("#")]


def test_no_network_eval_or_shell_c():
    code = "\n".join(_code_lines())
    for word in ("curl", "wget", "ssh", "eval", "bash -c", "sh -c", "mktemp", "<<<", "<<"):
        assert word not in code, word
    # The only output redirections are to stderr and /dev/null (no file).
    targets = re.findall(r"(?:^|\s)\d*>>?\s*([^\s)]+)", code)
    assert targets
    # Besides stderr and /dev/null only descriptor copies (the stderr pipe of
    # ansible-inventory): never a file.
    assert set(targets) <= {"&2", "/dev/null", "&1", "&3", "&4"}, targets


def test_sudo_only_in_as_agent():
    uses = [line for line in _code_lines() if '"$SUDO" ' in line and "check_trusted" not in line]
    assert uses == [
        '    "$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- /usr/bin/env -i'
        ' HOME="$AGENT_HOME" PATH=/usr/bin:/bin "$@"'
    ]


# --- README --------------------------------------------------------------------------------------


def test_readme_documents_the_script():
    text = " ".join(README.split())
    assert "runtime/write-agent-config.sh" in text
    for option in ("--inventory", "--cloud", "--log-timezone", "--force", "--help"):
        assert f"`{option}" in text, option
    assert "asks for confirmation" in text
    assert "backup" in text
    assert "never written to a file" in text
    assert "is planned" not in text


def test_readme_documents_the_minimal_inventory():
    text = " ".join(README.split())
    assert "runtime/minimize-inventory.py" in text
    assert "Only this minimal JSON (group and host names plus `ctlplane_ip`)" in text
    assert "never pipe the full listing to `runuser`" in text
    # Every manual pipe to runuser has the filter right before it.
    lines = README.splitlines()
    runuser = [i for i, line in enumerate(lines) if "| sudo runuser -u ostack-agent" in line]
    assert len(runuser) == 2
    for i in runuser:
        assert "minimize-inventory.py" in lines[i - 1]
        assert "--list" in lines[i - 2]


def test_readme_documents_the_zone_detection():
    text = " ".join(README.split())
    assert "runtime/node-timezones.py" in text
    assert "only to `stat /etc/localtime`" in text
    assert "`tripleo-admin` channel" in text
    assert STAT_ARGS in text
    assert "never falling back to `UTC`" in text
    assert "log_timezone: Asia/Jakarta (from /etc/localtime on 6 nodes)" in text
    assert "with `--log-timezone` Ansible is not run at all" in text
    assert "(default `UTC`, e.g." not in text
