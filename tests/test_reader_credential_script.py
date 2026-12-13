"""Tests for runtime/create-reader-credential.sh (reader application credential).

Fakes for ``openstack``, ``sudo``, ``getent`` and ``id`` are put first in the
PATH given to the script (the real ``date`` is used). The script itself has no
test-only switch: the fakes read their configuration from the directory named
by ``FAKE_STATE``, which only the fakes look at. The fake ``sudo`` runs the
rest of its argv (``/usr/bin/env -i ...``) as the test user, so the writer
gets a clean environment exactly as in production.
"""

import datetime
import json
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
SCRIPT = ROOT / "runtime" / "create-reader-credential.sh"
BASH = shutil.which("bash") or "/bin/bash"
AUTH_URL = "https://keystone.example.com:13000"
CRED_ID = "0123456789abcdef0123456789abcdef"
SUDO_PREFIX = ["-n", "/usr/sbin/runuser", "-u", "ostack-agent", "--", "/usr/bin/env", "-i"]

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
    "openstack": """
log({"cmd": "openstack", "argv": sys.argv[1:]})
args = sys.argv[1:]
if args[:3] == ["application", "credential", "list"]:
    if flag("list_fail"):
        sys.exit(1)
    print(value("names", "other-credential"))
elif args[:3] == ["application", "credential", "create"]:
    if flag("create_signal"):
        import signal
        os.kill(os.getppid(), signal.SIGTERM)
    if flag("create_fail"):
        sys.stderr.write("create failed\\n")
        if flag("create_fail_after_output"):
            print(json.dumps({"id": value("cred_id", ""), "secret": value("secret", "")}))
        sys.exit(int(value("create_fail_code", "1")))
    print(json.dumps({"id": value("cred_id", ""), "secret": value("secret", "")}, indent=2))
elif args[:3] == ["application", "credential", "delete"]:
    if flag("delete_fail"):
        sys.exit(1)
    names = [n for n in value("names", "other-credential").splitlines() if n != args[3]]
    with open(os.path.join(STATE, "names"), "w", encoding="utf-8") as fh:
        fh.write("\\n".join(names) + "\\n")
else:
    sys.exit(3)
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
if sys.argv[1:] != ["passwd", "ostack-agent"] or flag("no_user"):
    sys.exit(2)
print("ostack-agent:x:1500:1500:OStack Agent:" + value("home", "") + ":/bin/bash")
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


def _write_exec(path, text, mode=0o755):
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)


class Env:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.state = tmp_path / "fake"
        self.home = tmp_path / "agent-home"
        self.cfg = self.home / ".config" / "openstack"
        self.clouds = self.cfg / "clouds.yaml"
        self.bin.mkdir()
        self.bin.chmod(0o755)
        self.state.mkdir()
        self.cfg.mkdir(parents=True)
        self.cfg.chmod(0o700)
        venv_bin = self.home / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        _write_exec(venv_bin / "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
        for name, body in FAKES.items():
            _write_exec(self.bin / name, f"#!{sys.executable}\n{_FAKE_COMMON}{body}")
        self.secret = "s3cr3t-" + os.urandom(16).hex()
        (self.state / "secret").write_text(self.secret + "\n", encoding="utf-8")
        (self.state / "cred_id").write_text(CRED_ID + "\n", encoding="utf-8")
        (self.state / "home").write_text(str(self.home) + "\n", encoding="utf-8")
        self.path = f"{self.bin}:/usr/bin:/bin"
        self.extra = {"OS_AUTH_URL": AUTH_URL}

    def set(self, name, value="1"):
        (self.state / name).write_text(value + "\n", encoding="utf-8")

    def run(self, *args, bash_args=(), env=None, drop=()):
        full = {
            "PATH": self.path,
            "FAKE_STATE": str(self.state),
            "HOME": str(self.tmp),
            "OS_PROJECT_NAME": "admin",
        }
        full.update(self.extra)
        full.update(env or {})
        for key in drop:
            full.pop(key, None)
        return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
            [BASH, *bash_args, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=full,
            cwd=str(self.tmp),
        )

    def log(self):
        path = self.state / "log"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def calls(self, cmd):
        return [entry["argv"] for entry in self.log() if entry["cmd"] == cmd]

    def openstack_actions(self):
        return [
            argv[2] for argv in self.calls("openstack") if argv[:2] == ["application", "credential"]
        ]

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


def _assert_no_secret_leak(env, result):
    secret = env.secret
    assert secret not in result.stdout
    assert secret not in result.stderr
    for entry in env.log():
        assert secret not in json.dumps(entry), entry["cmd"]
    allowed = {str(env.clouds), str(env.state / "secret")}
    for dirpath, _dirs, filenames in os.walk(env.tmp):
        for name in filenames:
            path = os.path.join(dirpath, name)
            if path in allowed or os.path.islink(path):
                continue
            with open(path, "rb") as fh:
                assert secret.encode() not in fh.read(), path


def _expiration(env):
    creates = [
        a for a in env.calls("openstack") if a[:3] == ["application", "credential", "create"]
    ]
    assert len(creates) == 1
    argv = creates[0]
    return argv, argv[argv.index("--expiration") + 1]


# --- success -----------------------------------------------------------------


@pytest.mark.parametrize("days", [None, 7])
def test_success_writes_entry_and_keeps_others(env, days):
    other = {"auth": {"auth_url": "https://other.example.org:5000", "token": "keep-me"}}
    env.clouds.write_text(yaml.safe_dump({"clouds": {"other": other}}), encoding="utf-8")
    env.clouds.chmod(0o640)
    args = [] if days is None else ["--expires-in-days", str(days)]
    before = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    result = env.run(*args)
    after = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    assert result.returncode == 0, result.stderr
    argv, expires = _expiration(env)
    n = 2 if days is None else days
    when = datetime.datetime.strptime(expires, "%Y-%m-%dT%H:%M:%S")
    slack = datetime.timedelta(minutes=5)
    assert before + datetime.timedelta(days=n) - slack <= when
    assert when <= after + datetime.timedelta(days=n) + slack
    assert argv == [
        "application",
        "credential",
        "create",
        "ostack-agent-reader",
        "--role",
        "reader",
        "--expiration",
        expires,
        "--description",
        "ostack-agent read-only",
        "-f",
        "json",
        "-c",
        "id",
        "-c",
        "secret",
    ]
    assert result.stdout.splitlines() == [
        "credential: ostack-agent-reader",
        f"expires: {expires} UTC",
        f"clouds.yaml: {env.clouds}",
    ]
    assert stat.S_IMODE(env.clouds.stat().st_mode) == 0o600
    doc = yaml.safe_load(env.clouds.read_text(encoding="utf-8"))
    assert doc["clouds"]["other"] == other
    assert doc["clouds"]["overcloud-reader"] == {
        "auth_type": "v3applicationcredential",
        "auth": {
            "auth_url": AUTH_URL,
            "application_credential_id": CRED_ID,
            "application_credential_secret": env.secret,
        },
        "interface": "public",
        "identity_api_version": 3,
    }
    assert sorted(os.listdir(env.cfg)) == ["clouds.yaml"]
    assert env.openstack_actions() == ["list", "create"]
    _assert_no_secret_leak(env, result)


def test_success_new_file_with_region_and_interface(env):
    result = env.run(env={"OS_REGION_NAME": "regionOne", "OS_INTERFACE": "internal"})
    assert result.returncode == 0, result.stderr
    entry = yaml.safe_load(env.clouds.read_text(encoding="utf-8"))["clouds"]["overcloud-reader"]
    assert entry["region_name"] == "regionOne"
    assert entry["interface"] == "internal"
    assert stat.S_IMODE(env.clouds.stat().st_mode) == 0o600
    _assert_no_secret_leak(env, result)


def test_existing_entry_replaced(env):
    env.clouds.write_text(
        yaml.safe_dump({"clouds": {"overcloud-reader": {"auth": {"old": "x"}}}}), encoding="utf-8"
    )
    result = env.run()
    assert result.returncode == 0, result.stderr
    entry = yaml.safe_load(env.clouds.read_text(encoding="utf-8"))["clouds"]["overcloud-reader"]
    assert "old" not in entry["auth"]
    assert entry["auth"]["application_credential_id"] == CRED_ID


def test_sudo_argv_and_env_are_fixed(env):
    result = env.run(env={"OS_PASSWORD": "operator-password"})
    assert result.returncode == 0, result.stderr
    calls = env.calls("sudo")
    assert calls
    home = str(env.home)
    fixed = SUDO_PREFIX + [f"HOME={home}", "PATH=/usr/bin:/bin"]
    for argv in calls:
        assert argv[: len(fixed)] == fixed
    writer = [a for a in calls if "-c" in a]
    assert len(writer) == 1
    tail = writer[0][len(fixed) :]
    assert tail[0] == home + "/venv/bin/python"
    assert tail[1:3] == ["-I", "-c"]
    assert tail[4:] == ["write", home, "overcloud-reader", AUTH_URL, "", "public"]
    for argv in calls:
        assert "operator-password" not in json.dumps(argv)


@pytest.mark.parametrize(
    "mode",
    [{"bash_args": ("-x",)}, {"env": {"SHELLOPTS": "xtrace"}}],
    ids=["bash-x", "shellopts"],
)
def test_xtrace_forced_off(env, mode):
    result = env.run(**mode)
    assert result.returncode == 0, result.stderr
    assert "credential create" not in result.stderr
    _assert_no_secret_leak(env, result)


# --- refusals before any openstack call ---------------------------------------


def _assert_refused(env, result, code):
    assert result.returncode == code, result.stdout + result.stderr
    assert env.openstack_actions() == []
    assert not env.clouds.exists()


@pytest.mark.parametrize(
    "name,value",
    [("uid", "0"), ("uname", "ostack-agent")],
)
def test_wrong_user_exit_2(env, name, value):
    env.set(name, value)
    before = env.files()
    result = env.run()
    _assert_refused(env, result, 2)
    assert env.calls("sudo") == []
    assert env.files() == before


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "keystone.example.com",
        "ftp://keystone.example.com",
        "https://a b",
        "https://x\x01",
    ],
)
def test_bad_auth_url_exit_2(env, value):
    marker = "MARKER-" + os.urandom(4).hex()
    before = env.files()
    if value is None:
        result = env.run(drop=("OS_AUTH_URL",))
    else:
        result = env.run(env={"OS_AUTH_URL": value + marker if value else value})
    _assert_refused(env, result, 2)
    assert "source ~/overcloudrc" in result.stderr
    assert marker not in result.stdout + result.stderr
    assert env.calls("sudo") == []
    assert env.files() == before


def test_too_long_auth_url_exit_2(env):
    result = env.run(env={"OS_AUTH_URL": "https://" + "a" * 600})
    _assert_refused(env, result, 2)


@pytest.mark.parametrize(
    "extra",
    [{"OS_REGION_NAME": "bad region"}, {"OS_INTERFACE": "private"}, {"OS_REGION_NAME": "r" * 65}],
)
def test_bad_region_or_interface_exit_2(env, extra):
    result = env.run(env=extra)
    _assert_refused(env, result, 2)
    assert env.calls("sudo") == []


def test_agent_user_missing_exit_1(env):
    env.set("no_user")
    before = env.files()
    result = env.run()
    _assert_refused(env, result, 1)
    assert "setup-runtime-user.sh" in result.stderr
    assert env.files() == before


def test_config_dir_missing_exit_1(env):
    shutil.rmtree(env.home / ".config")
    before = env.files()
    result = env.run()
    _assert_refused(env, result, 1)
    assert "setup-runtime-user.sh" in result.stderr
    assert env.files() == before


def test_config_dir_symlink_exit_1(env, tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    shutil.rmtree(env.cfg)
    env.cfg.symlink_to(real)
    before = env.files()
    result = env.run()
    assert result.returncode == 1
    assert env.openstack_actions() == []
    assert list(real.iterdir()) == []
    assert env.files() == before


def test_venv_python_missing_exit_1(env):
    (env.home / "venv" / "bin" / "python").unlink()
    result = env.run()
    _assert_refused(env, result, 1)


def test_sudo_denied_exit_1(env):
    env.set("sudo_deny")
    result = env.run()
    _assert_refused(env, result, 1)
    assert "'sudo -n /usr/sbin/runuser -u ostack-agent' is not allowed" in result.stderr
    assert "sudo -n -u" not in result.stderr
    assert not any(argv[:2] == ["application", "credential"] for argv in env.calls("openstack"))


def _assert_runuser_form(calls, home):
    """Every sudo argv is the fixed root-only runuser form (R3-6)."""
    assert calls
    fixed = [
        "-n",
        "/usr/sbin/runuser",
        "-u",
        "ostack-agent",
        "--",
        "/usr/bin/env",
        "-i",
        f"HOME={home}",
        "PATH=/usr/bin:/bin",
    ]
    for argv in calls:
        assert argv[: len(fixed)] == fixed, argv
        # sudo itself never gets -u (the "sudo -n -u ostack-agent" form needs a
        # runas rule that the TripleO default sudoers for stack does not have).
        assert "-u" not in argv[: argv.index("/usr/sbin/runuser")], argv


@pytest.mark.parametrize(
    "args,names",
    [
        ((), "other-credential"),
        (("--access-rules", str(ROOT / "access-rules.example.yaml")), "other-credential"),
        (("--revoke",), "ostack-agent-reader"),
    ],
)
def test_every_sudo_call_uses_runuser(env, args, names):
    env.set("names", names)
    result = env.run(*args)
    assert result.returncode == 0, result.stderr
    _assert_runuser_form(env.calls("sudo"), str(env.home))


@pytest.mark.parametrize(
    "path", ["{bin}:.:/usr/bin:/bin", "{bin}::/usr/bin", "bin:/usr/bin", "{bin}:/usr/bin:"]
)
def test_relative_or_empty_path_entry_exit_2(env, path):
    before = env.files()
    result = env.run(env={"PATH": path.format(bin=env.bin)})
    _assert_refused(env, result, 2)
    assert env.log() == []
    assert env.files() == before


@pytest.mark.parametrize("cmd", ["openstack", "sudo"])
def test_untrusted_command_dir_exit_1(env, cmd):
    bad = env.tmp / "badbin"
    bad.mkdir()
    shutil.copy2(env.bin / cmd, bad / cmd)
    bad.chmod(0o777)
    before = env.files()
    result = env.run(env={"PATH": f"{bad}:{env.path}"})
    _assert_refused(env, result, 1)
    assert env.log() == []
    assert env.files() == before


def test_list_failure_exit_1(env):
    env.set("list_fail")
    result = env.run()
    assert result.returncode == 1
    assert env.openstack_actions() == ["list"]
    assert not env.clouds.exists()


# --- existing credential -------------------------------------------------------


def test_existing_name_exit_1(env):
    env.set("names", "foo\nostack-agent-reader\nbar")
    result = env.run()
    assert result.returncode == 1
    assert "--revoke" in result.stderr
    assert env.openstack_actions() == ["list"]
    assert not any("-c" in argv for argv in env.calls("sudo"))
    assert not env.clouds.exists()


@pytest.mark.parametrize(
    "names", ["ostack-agent-reader-old", "x-ostack-agent-reader", "ostack.agent.reader"]
)
def test_similar_name_is_not_a_match(env, names):
    env.set("names", names)
    result = env.run()
    assert result.returncode == 0, result.stderr


# --- writer failures -------------------------------------------------------------


def _assert_cleanup(env, result):
    assert result.returncode == 1, result.stdout + result.stderr
    assert env.openstack_actions() == ["list", "create", "delete"]
    assert env.calls("openstack")[-1][3] == "ostack-agent-reader"
    assert "credential deleted" in result.stderr
    assert result.stdout == ""
    _assert_no_secret_leak(env, result)


def test_clouds_symlink_to_outside_file(env, tmp_path):
    outside = tmp_path / "outside.yaml"
    outside.write_text("clouds: {}\n", encoding="utf-8")
    env.clouds.symlink_to(outside)
    before = env.files()
    result = env.run()
    _assert_cleanup(env, result)
    assert outside.read_text(encoding="utf-8") == "clouds: {}\n"
    assert env.clouds.is_symlink()
    assert env.files() == before


def test_clouds_dangling_symlink(env, tmp_path):
    target = tmp_path / "missing.yaml"
    env.clouds.symlink_to(target)
    before = env.files()
    result = env.run()
    _assert_cleanup(env, result)
    assert not target.exists()
    assert env.files() == before


@pytest.mark.parametrize(
    "content",
    ["clouds: [unclosed\n", "- a\n- b\n", "clouds:\n  - x\n", "just a string\n"],
    ids=["invalid", "list", "clouds-list", "scalar"],
)
def test_clouds_bad_yaml_unchanged(env, content):
    env.clouds.write_text(content, encoding="utf-8")
    env.clouds.chmod(0o600)
    before = env.files()
    result = env.run()
    _assert_cleanup(env, result)
    assert env.clouds.read_text(encoding="utf-8") == content
    assert env.files() == before


def _assert_unknown_state_hint(env, result):
    assert result.returncode == 1, result.stdout + result.stderr
    assert env.openstack_actions() == ["list", "create"]
    assert result.stdout == ""
    assert "'openstack application credential list'" in result.stderr
    assert "--revoke" in result.stderr
    assert "ostack-agent-reader" in result.stderr
    _assert_no_secret_leak(env, result)


def test_create_failure_never_deletes(env):
    env.set("create_fail")
    result = env.run()
    _assert_unknown_state_hint(env, result)
    assert "create failed;" in result.stderr
    assert not env.clouds.exists()
    # openstack reported the error; the writer, given no input, says nothing.
    assert "writer:" not in result.stderr
    assert "not valid JSON" not in result.stderr


def test_create_failure_after_writer_success_never_deletes(env):
    env.set("create_fail")
    env.set("create_fail_after_output")
    result = env.run()
    _assert_unknown_state_hint(env, result)
    assert CRED_ID not in result.stdout + result.stderr


def test_writer_failure_delete_failure_message(env, tmp_path):
    env.clouds.symlink_to(tmp_path / "missing.yaml")
    env.set("delete_fail")
    result = env.run()
    assert result.returncode == 1
    assert env.openstack_actions() == ["list", "create", "delete"]
    assert "could not delete credential ostack-agent-reader; run this script with --revoke" in (
        result.stderr
    )
    _assert_no_secret_leak(env, result)


def test_signal_during_create_prints_hint_and_never_deletes(env):
    env.set("create_signal")
    result = env.run()
    _assert_unknown_state_hint(env, result)
    assert "interrupted;" in result.stderr


@pytest.mark.parametrize("secret", ["", "has space", "x" * 513, 'quote"s'])
def test_invalid_secret_rejected(env, secret):
    (env.state / "secret").write_text(secret, encoding="utf-8")
    result = env.run()
    assert result.returncode == 1
    assert env.openstack_actions() == ["list", "create", "delete"]
    assert not env.clouds.exists()
    assert sorted(os.listdir(env.cfg)) == []


# --- symlinked commands ----------------------------------------------------------


@pytest.mark.parametrize("cmd", ["openstack", "sudo"])
@pytest.mark.parametrize("mode", [0o777, 0o757, 0o775])
def test_symlink_to_untrusted_dir_exit_1(env, cmd, mode):
    target_dir = env.tmp / "loose"
    target_dir.mkdir()
    shutil.copy2(env.bin / cmd, target_dir / cmd)
    target_dir.chmod(mode)
    (env.bin / cmd).unlink()
    (env.bin / cmd).symlink_to(target_dir / cmd)
    before = env.files()
    result = env.run()
    _assert_refused(env, result, 1)
    assert "untrusted" in result.stderr
    assert env.log() == []
    assert env.files() == before


@pytest.mark.parametrize("cmd", ["openstack", "sudo"])
def test_symlink_to_group_writable_file_exit_1(env, cmd):
    target_dir = env.tmp / "tight"
    target_dir.mkdir()
    shutil.copy2(env.bin / cmd, target_dir / cmd)
    (target_dir / cmd).chmod(0o775)
    target_dir.chmod(0o755)
    (env.bin / cmd).unlink()
    (env.bin / cmd).symlink_to(target_dir / cmd)
    result = env.run()
    _assert_refused(env, result, 1)


@pytest.mark.parametrize("cmd", ["openstack", "sudo"])
def test_symlink_to_trusted_dir_ok(env, cmd):
    target_dir = env.tmp / "tight"
    target_dir.mkdir()
    shutil.copy2(env.bin / cmd, target_dir / cmd)
    target_dir.chmod(0o755)
    (env.bin / cmd).unlink()
    (env.bin / cmd).symlink_to(target_dir / cmd)
    result = env.run()
    assert result.returncode == 0, result.stderr
    _assert_no_secret_leak(env, result)


# --- writer modes (run directly, as the test user) --------------------------------


def _writer_code():
    return WRITER_PART + "\n"


def _run_writer(env, *args, stdin=""):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-c", _writer_code(), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    "args",
    [
        [],
        ["write"],
        ["write", "h", "c", "u", "r"],
        ["write", "h", "c", "u", "r", "i", "extra"],
        ["remove", "h"],
        ["remove", "h", "c", "extra"],
        ["delete", "h", "c"],
        ["WRITE", "h", "c", "u", "r", "i"],
        ["h", "c", "u", "r", "i"],
    ],
)
def test_writer_rejects_bad_mode_or_argc(env, args):
    env.clouds.write_text(yaml.safe_dump({"clouds": {"overcloud-reader": {}}}), encoding="utf-8")
    before = env.clouds.read_text(encoding="utf-8")
    result = _run_writer(env, *[str(env.home) if a == "h" else a for a in args])
    assert result.returncode == 1
    assert "bad arguments" in result.stderr
    assert env.clouds.read_text(encoding="utf-8") == before


def test_writer_empty_input_exits_1_silently(env):
    result = _run_writer(env, "write", str(env.home), "overcloud-reader", AUTH_URL, "", "public")
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr == ""
    assert not env.clouds.exists()
    assert os.listdir(env.cfg) == []


@pytest.mark.parametrize("stdin", ["\n", " ", "not json", "{", "\ufeff"])
def test_writer_non_json_input_is_reported(env, stdin):
    result = _run_writer(
        env, "write", str(env.home), "overcloud-reader", AUTH_URL, "", "public", stdin=stdin
    )
    assert result.returncode == 1
    assert (
        result.stderr == "create-reader-credential: writer: credential output is not valid JSON\n"
    )
    assert not env.clouds.exists()


# --- revoke --------------------------------------------------------------------


def _clouds_doc(env, entries):
    env.clouds.write_text(yaml.safe_dump({"clouds": entries}), encoding="utf-8")
    env.clouds.chmod(0o600)


OTHER_CLOUD = {"auth": {"auth_url": "https://other.example.org:5000", "token": "keep-me"}}


def _assert_revoke_output(env, result):
    assert result.stdout.splitlines() == [
        "credential: ostack-agent-reader",
        f"clouds.yaml: {env.clouds}",
    ]
    out = result.stdout + result.stderr
    assert CRED_ID not in out
    assert "keep-me" not in out
    _assert_no_secret_leak(env, result)
    for entry in env.log():
        assert CRED_ID not in json.dumps(entry["argv"])


def test_revoke_deletes_and_removes_entry(env):
    env.set("names", "foo\nostack-agent-reader")
    entry = {"auth": {"application_credential_id": CRED_ID}}
    _clouds_doc(env, {"other": OTHER_CLOUD, "overcloud-reader": entry})
    result = env.run("--revoke")
    assert result.returncode == 0, result.stderr
    assert env.openstack_actions() == ["list", "delete"]
    assert env.calls("openstack")[1] == [
        "application",
        "credential",
        "delete",
        "ostack-agent-reader",
    ]
    doc = yaml.safe_load(env.clouds.read_text(encoding="utf-8"))
    assert doc == {"clouds": {"other": OTHER_CLOUD}}
    assert stat.S_IMODE(env.clouds.stat().st_mode) == 0o600
    assert sorted(os.listdir(env.cfg)) == ["clouds.yaml"]
    _assert_revoke_output(env, result)


def test_revoke_sudo_argv_fixed_without_secret(env):
    env.set("names", "ostack-agent-reader")
    _clouds_doc(env, {"overcloud-reader": {"auth": {"application_credential_id": CRED_ID}}})
    result = env.run("--revoke", env={"OS_PASSWORD": "operator-password"})
    assert result.returncode == 0, result.stderr
    home = str(env.home)
    fixed = SUDO_PREFIX + [f"HOME={home}", "PATH=/usr/bin:/bin"]
    writer = [a for a in env.calls("sudo") if "-c" in a]
    assert len(writer) == 1
    tail = writer[0][len(fixed) :]
    assert writer[0][: len(fixed)] == fixed
    assert tail[0] == home + "/venv/bin/python"
    assert tail[1:3] == ["-I", "-c"]
    assert tail[4:] == ["remove", home, "overcloud-reader"]
    assert "operator-password" not in json.dumps(env.calls("sudo"))


def test_revoke_twice_is_idempotent(env):
    env.set("names", "ostack-agent-reader")
    _clouds_doc(env, {"other": OTHER_CLOUD, "overcloud-reader": {"auth": {}}})
    first = env.run("--revoke")
    assert first.returncode == 0, first.stderr
    st = env.clouds.stat()
    content = env.clouds.read_bytes()
    (env.state / "log").unlink()
    second = env.run("--revoke")
    assert second.returncode == 0, second.stderr
    assert env.openstack_actions() == ["list"]
    after = env.clouds.stat()
    assert (after.st_ino, after.st_mtime_ns) == (st.st_ino, st.st_mtime_ns)
    assert env.clouds.read_bytes() == content
    _assert_revoke_output(env, second)


def test_revoke_entry_only(env):
    _clouds_doc(env, {"overcloud-reader": {"auth": {}}})
    result = env.run("--revoke")
    assert result.returncode == 0, result.stderr
    assert env.openstack_actions() == ["list"]
    assert yaml.safe_load(env.clouds.read_text(encoding="utf-8")) == {"clouds": {}}
    _assert_revoke_output(env, result)


@pytest.mark.parametrize("content", [None, "", "clouds:\n  other: {}\n", "other: 1\n"])
def test_revoke_nothing_to_remove_writes_nothing(env, content):
    if content is not None:
        env.clouds.write_text(content, encoding="utf-8")
    before = env.files()
    st = env.clouds.stat() if content is not None else None
    result = env.run("--revoke")
    assert result.returncode == 0, result.stderr
    assert env.files() == before
    if st is not None:
        after = env.clouds.stat()
        assert (after.st_ino, after.st_mtime_ns) == (st.st_ino, st.st_mtime_ns)
    _assert_revoke_output(env, result)


@pytest.mark.parametrize("dangling", [False, True])
def test_revoke_clouds_symlink_still_deletes(env, tmp_path, dangling):
    env.set("names", "ostack-agent-reader")
    outside = tmp_path / "outside.yaml"
    content = yaml.safe_dump({"clouds": {"overcloud-reader": {"auth": {}}}})
    if not dangling:
        outside.write_text(content, encoding="utf-8")
    env.clouds.symlink_to(outside)
    before = env.files()
    result = env.run("--revoke")
    assert result.returncode == 1
    assert env.openstack_actions() == ["list", "delete"]
    assert "symlink" in result.stderr
    if dangling:
        assert not outside.exists()
    else:
        assert outside.read_text(encoding="utf-8") == content
    assert env.clouds.is_symlink()
    assert env.files() == before
    _assert_revoke_output(env, result)


@pytest.mark.parametrize(
    "content", ["clouds: [unclosed\n", "- a\n", "clouds:\n  - x\n"], ids=["bad", "list", "cl"]
)
def test_revoke_bad_yaml_unchanged(env, content):
    env.clouds.write_text(content, encoding="utf-8")
    env.clouds.chmod(0o600)
    result = env.run("--revoke")
    assert result.returncode == 1
    assert env.clouds.read_text(encoding="utf-8") == content
    _assert_revoke_output(env, result)


def test_revoke_delete_failure_still_removes_entry(env):
    env.set("names", "ostack-agent-reader")
    env.set("delete_fail")
    _clouds_doc(env, {"overcloud-reader": {"auth": {}}})
    result = env.run("--revoke")
    assert result.returncode == 1
    assert env.openstack_actions() == ["list", "delete"]
    assert "could not delete credential ostack-agent-reader" in result.stderr
    assert yaml.safe_load(env.clouds.read_text(encoding="utf-8")) == {"clouds": {}}
    _assert_revoke_output(env, result)


def test_revoke_list_failure_still_removes_entry(env):
    env.set("list_fail")
    _clouds_doc(env, {"overcloud-reader": {"auth": {}}})
    result = env.run("--revoke")
    assert result.returncode == 1
    assert env.openstack_actions() == ["list"]
    assert yaml.safe_load(env.clouds.read_text(encoding="utf-8")) == {"clouds": {}}
    _assert_revoke_output(env, result)


@pytest.mark.parametrize("names", ["ostack-agent-reader-old", "x-ostack-agent-reader", ""])
def test_revoke_similar_name_not_deleted(env, names):
    env.set("names", names)
    result = env.run("--revoke")
    assert result.returncode == 0, result.stderr
    assert env.openstack_actions() == ["list"]


@pytest.mark.parametrize(
    "setup,code",
    [
        (lambda e: e.set("uid", "0"), 2),
        (lambda e: e.set("uname", "ostack-agent"), 2),
        (lambda e: e.set("no_user"), 1),
        (lambda e: e.set("sudo_deny"), 1),
        (lambda e: shutil.rmtree(e.home / ".config"), 1),
        (lambda e: (e.home / "venv" / "bin" / "python").unlink(), 1),
    ],
    ids=["root", "agent-user", "no-user", "sudo-deny", "no-config", "no-venv"],
)
def test_revoke_prerequisites(env, setup, code):
    env.set("names", "ostack-agent-reader")
    setup(env)
    result = env.run("--revoke")
    assert result.returncode == code, result.stderr
    assert env.openstack_actions() == []
    assert result.stdout == ""


def test_revoke_requires_auth_url(env):
    result = env.run("--revoke", drop=("OS_AUTH_URL",))
    assert result.returncode == 2
    assert env.openstack_actions() == []
    assert env.calls("sudo") == []


def test_revoke_untrusted_openstack(env):
    bad = env.tmp / "badbin"
    bad.mkdir()
    shutil.copy2(env.bin / "openstack", bad / "openstack")
    bad.chmod(0o777)
    result = env.run("--revoke", env={"PATH": f"{bad}:{env.path}"})
    assert result.returncode == 1
    assert env.log() == []


# --- access rules ----------------------------------------------------------------

EXAMPLE_RULES = ROOT / "access-rules.example.yaml"
GOOD_RULE = {"service": "compute", "method": "GET", "path": "/v2.1/servers"}


def _rules_file(env, content, name="rules.json"):
    path = env.tmp / name
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _create_argv(env):
    creates = [
        a for a in env.calls("openstack") if a[:3] == ["application", "credential", "create"]
    ]
    assert len(creates) == 1
    return creates[0]


def _assert_rules_refused(env, result, before=None):
    assert result.returncode == 2, result.stdout + result.stderr
    assert env.openstack_actions() == []
    if before is None:
        assert not env.clouds.exists()
    else:
        assert env.clouds.read_text(encoding="utf-8") == before
    assert "MARKERX" not in result.stdout + result.stderr


def test_access_rules_example_passes(env):
    expected = json.loads(EXAMPLE_RULES.read_text(encoding="utf-8"))
    result = env.run("--access-rules", str(EXAMPLE_RULES))
    assert result.returncode == 0, result.stderr
    argv = _create_argv(env)
    idx = argv.index("--access-rules")
    assert argv[idx - 2 : idx] == ["--description", "ostack-agent read-only"]
    assert argv[idx + 2 :] == ["-f", "json", "-c", "id", "-c", "secret"]
    value = argv[idx + 1]
    assert json.loads(value) == expected
    assert " " not in value
    assert value == json.dumps(expected, separators=(",", ":"))
    assert env.openstack_actions() == ["list", "create"]
    assert len(result.stdout.splitlines()) == 3
    for entry in env.log():
        assert "--unrestricted" not in entry["argv"]
    _assert_no_secret_leak(env, result)


def test_access_rules_validated_as_agent_before_list(env):
    result = env.run("--access-rules", str(EXAMPLE_RULES), "--expires-in-days", "3")
    assert result.returncode == 0, result.stderr
    cmds = [(e["cmd"], e["argv"]) for e in env.log()]
    validators = [i for i, (c, a) in enumerate(cmds) if c == "sudo" and a[-1] == "rules"]
    assert len(validators) == 1
    argv = cmds[validators[0]][1]
    home = str(env.home)
    assert argv[: len(SUDO_PREFIX)] == SUDO_PREFIX
    assert argv[len(SUDO_PREFIX) :] == [
        f"HOME={home}",
        "PATH=/usr/bin:/bin",
        home + "/venv/bin/python",
        "-I",
        "-c",
        argv[-2],
        "rules",
    ]
    assert str(EXAMPLE_RULES) not in json.dumps(argv)
    first_openstack = min(i for i, (c, _a) in enumerate(cmds) if c == "openstack")
    assert validators[0] < first_openstack


def test_access_rules_yaml_block_style(env):
    content = (
        "- service: compute\n  method: GET\n  path: /v2.1/servers/*\n"
        "- {service: volumev3, method: GET, path: '/v3/*/volumes'}\n"
    )
    path = _rules_file(env, content, "rules.yaml")
    result = env.run("--expires-in-days", "1", "--access-rules", str(path))
    assert result.returncode == 0, result.stderr
    argv = _create_argv(env)
    value = argv[argv.index("--access-rules") + 1]
    assert json.loads(value) == yaml.safe_load(content)
    _assert_no_secret_leak(env, result)


def test_access_rules_canonical_key_order(env):
    path = _rules_file(env, json.dumps([{"path": "/v2.1", "method": "GET", "service": "compute"}]))
    result = env.run("--access-rules", str(path))
    assert result.returncode == 0, result.stderr
    argv = _create_argv(env)
    assert argv[argv.index("--access-rules") + 1] == (
        '[{"service":"compute","method":"GET","path":"/v2.1"}]'
    )


@pytest.mark.parametrize(
    "mode",
    [{"bash_args": ("-x",)}, {"env": {"SHELLOPTS": "xtrace"}}],
    ids=["bash-x", "shellopts"],
)
def test_access_rules_xtrace_no_leak(env, mode):
    result = env.run("--access-rules", str(EXAMPLE_RULES), **mode)
    assert result.returncode == 0, result.stderr
    assert "credential create" not in result.stderr
    _assert_no_secret_leak(env, result)


def test_access_rules_relative_path_message(env):
    result = env.run("--access-rules", "rules-MARKERX.json")
    assert result.returncode == 2
    assert '"$PWD/<file>"' in result.stderr
    assert "MARKERX" not in result.stdout + result.stderr
    assert env.log() == []


def _make_bad_file(env, tmp_path, kind):
    good = _rules_file(env, json.dumps([GOOD_RULE]), "good.json")
    target = tmp_path / "rules-MARKERX"
    if kind == "symlink":
        target.symlink_to(good)
    elif kind == "dangling":
        target.symlink_to(tmp_path / "missing.json")
    elif kind == "directory":
        target.mkdir()
    elif kind == "fifo":
        os.mkfifo(target)
    elif kind == "missing":
        pass
    elif kind == "unreadable":
        target.write_text(json.dumps([GOOD_RULE]), encoding="utf-8")
        target.chmod(0)
    elif kind == "too-large":
        target.write_text(json.dumps([GOOD_RULE]) + " " * (64 * 1024), encoding="utf-8")
    return target


@pytest.mark.parametrize(
    "kind", ["symlink", "dangling", "directory", "fifo", "missing", "unreadable", "too-large"]
)
@pytest.mark.parametrize("existing", [False, True])
def test_access_rules_file_refused_before_openstack(env, tmp_path, kind, existing):
    before = None
    if existing:
        _clouds_doc(env, {"overcloud-reader": {"auth": {"old": "x"}}})
        before = env.clouds.read_text(encoding="utf-8")
    target = _make_bad_file(env, tmp_path, kind)
    result = env.run("--access-rules", str(target))
    _assert_rules_refused(env, result, before)
    assert env.log() == []


def test_access_rules_exactly_64k_accepted(env):
    body = json.dumps([GOOD_RULE])
    path = _rules_file(env, body + " " * (64 * 1024 - len(body)))
    assert path.stat().st_size == 64 * 1024
    result = env.run("--access-rules", str(path))
    assert result.returncode == 0, result.stderr


def _rule(**changes):
    rule = dict(GOOD_RULE)
    rule.update(changes)
    return rule


BAD_RULES = {
    "not-json-or-yaml": "[MARKERX: {",
    "not-utf8": b"\xff\xfe[MARKERX]",
    "deep-nesting": "[" * 30000,
    "deep-nesting-yaml": "- " * 3000 + "MARKERX\n",
    "huge-int-yaml": "- " + "9" * 5000 + "\n",
    "huge-int-json": "[" + "9" * 5000 + "]",
    "empty-file": "",
    "scalar": json.dumps("MARKERX"),
    "object": json.dumps({"rules": [GOOD_RULE]}),
    "empty-list": "[]",
    "too-many": json.dumps([GOOD_RULE] * 101),
    "item-not-object": json.dumps(["MARKERX"]),
    "extra-key": json.dumps([_rule(id="MARKERX")]),
    "missing-key": json.dumps([{"service": "compute", "method": "GET"}]),
    "method-post": json.dumps([_rule(method="POST")]),
    "method-lower": json.dumps([_rule(method="get")]),
    "method-star": json.dumps([_rule(method="*")]),
    "method-not-str": json.dumps([_rule(method=["GET"])]),
    "service-upper": json.dumps([_rule(service="Compute-MARKERX")]),
    "service-space": json.dumps([_rule(service="com pute")]),
    "service-empty": json.dumps([_rule(service="")]),
    "service-too-long": json.dumps([_rule(service="a" * 65)]),
    "service-not-str": json.dumps([_rule(service=1)]),
    "service-newline": json.dumps([_rule(service="compute\n")]),
    "path-no-slash": json.dumps([_rule(path="v2.1/MARKERX")]),
    "path-space": json.dumps([_rule(path="/v2.1/MARKERX servers")]),
    "path-non-ascii": json.dumps([_rule(path="/v2.1/sérvers")]),
    "path-control": json.dumps([_rule(path="/v2.1/\tservers")]),
    "path-double-star": json.dumps([_rule(path="/v2.1/**")]),
    "path-too-long": json.dumps([_rule(path="/" + "a" * 255)]),
    "path-not-str": json.dumps([_rule(path=None)]),
    "second-item-bad": json.dumps([GOOD_RULE, _rule(method="DELETE")]),
}


@pytest.mark.parametrize("name", sorted(BAD_RULES))
def test_access_rules_invalid_content_exit_2(env, name):
    path = _rules_file(env, BAD_RULES[name])
    result = env.run("--access-rules", str(path))
    _assert_rules_refused(env, result)
    assert "access rules" in result.stderr
    assert env.calls("openstack") == []


def test_access_rules_limits_accepted(env):
    rules = [_rule(service="a" * 64, path="/" + "a" * 254)] * 100
    path = _rules_file(env, json.dumps(rules))
    result = env.run("--access-rules", str(path))
    assert result.returncode == 0, result.stderr
    argv = _create_argv(env)
    assert json.loads(argv[argv.index("--access-rules") + 1]) == rules


def test_validator_rejects_oversized_stdin(env):
    body = json.dumps([GOOD_RULE])
    result = _run_writer(env, "rules", stdin=body + " " * (64 * 1024 + 1 - len(body)))
    assert result.returncode == 2
    assert result.stdout == ""
    assert "larger than 64 KiB" in result.stderr


def test_validator_error_names_item_number_only(env):
    rules = [GOOD_RULE, GOOD_RULE, _rule(path="/MARKERX secret")]
    result = _run_writer(env, "rules", stdin=json.dumps(rules))
    assert result.returncode == 2
    assert result.stdout == ""
    assert "rule 3:" in result.stderr
    assert "MARKERX" not in result.stderr


@pytest.mark.parametrize("args", [["rules", "x"], ["RULES"]])
def test_validator_bad_arguments(env, args):
    result = _run_writer(env, *args, stdin=json.dumps([GOOD_RULE]))
    assert result.returncode == 1
    assert "bad arguments" in result.stderr


# --- usage -------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["--expires-in-days", "0"],
        ["--expires-in-days", "31"],
        ["--expires-in-days", "-1"],
        ["--expires-in-days", "07"],
        ["--expires-in-days", "2x"],
        ["--expires-in-days", "1e3"],
        ["--expires-in-days", ""],
        ["--expires-in-days"],
        ["--expires-in-days", "2", "--expires-in-days", "3"],
        ["--expires-in-days=2"],
        ["--revoke", "--revoke"],
        ["--revoke", "--expires-in-days", "2"],
        ["--expires-in-days", "2", "--revoke"],
        ["--revoke", "--expires-in-days"],
        ["--revoke=yes"],
        ["--dedicated-user", "admin", "--revoke", "--revoke"],
        ["--access-rules", "rules.yaml"],
        ["--access-rules", "./rules.yaml"],
        ["--access-rules", ""],
        ["--access-rules"],
        ["--access-rules=/tmp/rules.yaml"],
        ["--access-rules", "/srv/a.yaml", "--access-rules", "/srv/b.yaml"],
        ["--access-rules", "/srv/a.yaml", "--revoke"],
        ["--revoke", "--access-rules", "/srv/a.yaml"],
        ["--revoke", "--access-rules"],
        ["--unknown-MARKERX"],
        ["MARKERX"],
    ],
)
def test_usage_errors_exit_2(env, args):
    result = env.run(*args)
    assert result.returncode == 2, result.stdout + result.stderr
    assert env.log() == []
    out = result.stdout + result.stderr
    assert "MARKERX" not in out
    for value in ("07", "2x", "1e3", "31", "admin", "rules.yaml"):
        if value in args:
            assert value not in out


def test_help_exit_0(env):
    result = env.run("--help")
    assert result.returncode == 0
    assert "usage:" in result.stdout
    assert env.log() == []
    assert env.run("-h").returncode == 0


# --- static checks -----------------------------------------------------------

RAW = SCRIPT.read_text(encoding="utf-8")


def _split_heredoc(raw, delim):
    start = raw.index(f"<<'{delim}'")
    body_start = raw.index("\n", start) + 1
    end = raw.index(f"\n{delim}\n", body_start)
    return raw[:body_start] + raw[end + 1 :], raw[body_start:end]


def _split_writer(raw):
    """Shell code without the two fixed Python blocks, and the writer code."""
    rest, writer = _split_heredoc(raw, "EOF")
    shell, _identity = _split_heredoc(rest, "PYEOF")
    return shell, writer


SHELL_PART, WRITER_PART = _split_writer(RAW)


def _code_lines(text):
    lines = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"\s+#\s.*$", "", line)
        lines.append(line)
    return lines


def _logical_lines(text):
    """Code lines with backslash continuations joined."""
    out, buf = [], ""
    for line in _code_lines(text):
        if line.endswith("\\"):
            buf += line[:-1].rstrip() + " "
            continue
        out.append(buf + line)
        buf = ""
    return out


CODE = _code_lines(SHELL_PART)
LOGICAL = _logical_lines(SHELL_PART)
TEXT = "\n".join(CODE)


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


def test_set_x_off_first_then_strict_options():
    code = _code_lines("\n".join(RAW.splitlines()[1:]))
    assert code[:5] == ["set +x", "set -euo pipefail", "umask 077", "export LC_ALL=C", "cd /"]


def test_header_documents_usage_and_exit_codes():
    header = RAW.split("\nset +x\n", 1)[0]
    assert "source ~/overcloudrc" in header
    assert "stack user" in header
    assert "agent never runs this script" in header
    assert re.search(r"Exit codes: 0 ok, 1 failed", header)
    assert "2 usage error" in header
    assert "--revoke" in header
    assert "interrupted" in header
    assert "--access-rules FILE" in header
    assert "absolute path" in header
    assert "service_type" in header


def test_usage_mentions_access_rules(env):
    out = env.run("--help").stdout
    assert "--access-rules FILE" in out
    assert "absolute path" in out
    assert "GET-only" in out
    assert "service_type" in out


def test_usage_mentions_revoke_and_exit_codes(env):
    out = env.run("--help").stdout
    assert "--revoke" in out
    assert "Exit codes: 0 ok, 1 failed, 2 usage error" in out


def test_constants():
    for line in (
        "readonly AGENT_USER=ostack-agent",
        "readonly CRED_NAME=ostack-agent-reader",
        "readonly CLOUD_NAME=overcloud-reader",
        "readonly MIN_DAYS=1",
        "readonly MAX_DAYS=30",
        "readonly DEFAULT_DAYS=2",
        "readonly WRITER",
        "readonly READLINK=/usr/bin/readlink",
        "readonly STAT=/usr/bin/stat",
        "readonly MAX_RULES_BYTES=65536",
    ):
        assert line in CODE, line
    assert "IFS= read -r -d '' WRITER <<'EOF' || true" in CODE
    assert RAW.count("<<'EOF'") == 1
    assert len(re.findall(r"\bWRITER=", SHELL_PART)) == 0


BASH_BUILTIN_VARS = {"PIPESTATUS", "EUID", "BASH_REMATCH", "IFS"}
ENV_ALLOWLIST = {"PATH", "OS_AUTH_URL", "OS_REGION_NAME", "OS_INTERFACE"}


RELATIVE_RULES_MSG = "fail 2 '--access-rules needs an absolute path, e.g. \"$PWD/<file>\"'"


def test_env_allowlist():
    # The relative --access-rules message names $PWD in single quotes (literal
    # text for the operator, never expanded).
    assert RELATIVE_RULES_MSG in CODE
    used = set(re.findall(r"\$\{?([A-Z_][A-Z0-9_]*)", TEXT.replace(RELATIVE_RULES_MSG, "")))
    defined = set(re.findall(r"^(?:readonly |local )?([A-Z_][A-Z0-9_]*)\+?=", TEXT, re.M))
    defined |= set(re.findall(r"read -r -d '' ([A-Z_][A-Z0-9_]*)", TEXT))
    unknown = used - defined - BASH_BUILTIN_VARS - ENV_ALLOWLIST
    assert unknown == set()
    # Allowlisted env vars are only read with a default, never assigned.
    for name in ENV_ALLOWLIST:
        assert not re.search(rf"^(readonly |local |export )?{name}=", TEXT, re.M), name


def test_create_piped_directly_to_sudo():
    creates = [line for line in LOGICAL if "credential create" in line]
    assert len(creates) == 1
    line = creates[0]
    dedicated = [line for line in LOGICAL if '"$IDENTITY" create' in line]
    assert len(dedicated) == 1
    assert "$(" not in dedicated[0] and "`" not in dedicated[0]
    assert re.match(
        r'^"\$PYTHON3" -I -c "\$IDENTITY" create "\$DEDICATED_PROJECT" "\$AGENT_USER" '
        r'"\$CRED_NAME" "\$ROLE" "\$DESCRIPTION" "\$EXPIRES" "\$RULES_JSON" '
        r'\| "\$SUDO" -n /usr/sbin/runuser -u "\$AGENT_USER" -- '
        r'/usr/bin/env -i HOME="\$AGENT_HOME" '
        r'PATH=/usr/bin:/bin "\$AGENT_PYTHON" -I -c "\$WRITER" write "\$AGENT_HOME" "\$CLOUD_NAME" '
        r'"\$AUTH_URL" "\$REGION" "\$INTERFACE"$',
        dedicated[0],
    ), dedicated[0]
    start = LOGICAL.index(dedicated[0])
    assert LOGICAL[start - 2 : start] == [
        "trap on_signal INT TERM HUP",
        'if [ -n "$DEDICATED_PROJECT" ]; then',
    ]
    assert LOGICAL[start + 1 : start + 3] == ['STATUSES=("${PIPESTATUS[@]}")', "else"]
    assert "$(" not in line and "`" not in line
    assert re.match(
        r'^"\$OPENSTACK" application credential create "\$CRED_NAME" --role reader '
        r'--expiration "\$EXPIRES" --description "\$CRED_DESCRIPTION" "\$\{RULES_ARGS\[@\]\}" '
        r"-f json -c id -c secret "
        r'\| "\$SUDO" -n /usr/sbin/runuser -u "\$AGENT_USER" -- '
        r'/usr/bin/env -i HOME="\$AGENT_HOME" '
        r'PATH=/usr/bin:/bin "\$AGENT_PYTHON" -I -c "\$WRITER" write "\$AGENT_HOME" "\$CLOUD_NAME" '
        r'"\$AUTH_URL" "\$REGION" "\$INTERFACE"$',
        line,
    ), line
    assert 'readonly CRED_DESCRIPTION="ostack-agent read-only"' in CODE
    idx = LOGICAL.index(line)
    assert LOGICAL[idx - 1] == "else"
    assert LOGICAL[idx + 1 : idx + 3] == ['STATUSES=("${PIPESTATUS[@]}")', "fi"]
    assert LOGICAL.count("trap on_signal INT TERM HUP") == 1
    # The trap is released after the create result block, before the output.
    release = LOGICAL.index("trap - INT TERM HUP", idx)
    assert LOGICAL[release + 1] == 'say "credential: $CRED_NAME"'


def test_signal_handler_deletes_nothing():
    body = SHELL_PART[SHELL_PART.index("on_signal() {") :]
    body = body[: body.index("\n}\n")]
    assert "delete" not in body
    assert "exit 1" in body


def test_delete_only_after_create_succeeded():
    deletes = [line for line in LOGICAL if "application credential delete" in line]
    assert len(deletes) == 2  # revoke and writer-failure cleanup
    cleanup = TEXT[TEXT.index('if [ "${STATUSES[0]}" -ne 0 ]; then') :]
    first_block = cleanup[: cleanup.index("fi\n")]
    assert "delete" not in first_block
    assert "exit 1" in first_block


def test_forbidden_constructs_absent():
    assert "--unrestricted" not in RAW
    for pattern in (r"\bmktemp\b", r"\btee\b", r"\beval\b", r"\bbash\s+-c\b", r"\bsh\s+-c\b", r"`"):
        assert not re.search(pattern, TEXT), pattern


def _bad_redirects(lines):
    bad = []
    for line in lines:
        stripped = re.sub(r"\"[^\"]*\"|'[^']*'", "", line).replace("<<", "")
        for match in re.finditer(r"(\d*)([<>]+&?)\s*([^\s;|&)]*)", stripped):
            fd, op, target = match.groups()
            if op == ">" and fd in ("", "2") and target == "/dev/null":
                continue
            if op == ">&" and fd == "" and target == "2":
                continue
            bad.append(line)
    return bad


VALIDATE_LINE = (
    'RULES_JSON=$(as_agent "$AGENT_PYTHON" -I -c "$WRITER" rules <"$ACCESS_RULES") || rules_rc=$?'
)


def test_redirects_only_dev_null_or_stderr():
    # The only input redirect: the access rules file into the validator.
    assert _bad_redirects(CODE) == [VALIDATE_LINE]
    probes = ["echo x > out", "cmd 2>&1", "cmd >>log", "cmd < in", "cmd &>f", "x | tee f"]
    assert len(_bad_redirects(probes)) == 5


def test_no_sudo_runas_form():
    assert '-n -u "$AGENT_USER"' not in RAW
    for pattern in (r"\bsudo\s+-u\b", r"\bsudo\s+-iu\b", r"\bsudo\s+-n\s+-u\b"):
        assert not re.search(pattern, RAW), pattern
    assert RAW.count('"$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- ') == 3
    # runuser is an absolute constant, never resolved from the operator PATH.
    assert "resolve runuser" not in RAW


def test_sudo_argv_fixed_form():
    fixed = (
        '"$SUDO" -n /usr/sbin/runuser -u "$AGENT_USER" -- '
        '/usr/bin/env -i HOME="$AGENT_HOME" PATH=/usr/bin:/bin '
    )
    count = 0
    for line in LOGICAL:
        for match in re.finditer(r'"\$SUDO"', line):
            rest = line[match.start() :]
            if line.startswith("check_trusted "):
                continue
            assert rest.startswith(fixed), line
            count += 1
    assert count == 3  # as_agent helper and the two create pipelines
    assert TEXT.count("as_agent /usr/bin/test ") == 3
    assert len(re.findall(r"\bas_agent\s", TEXT)) == 5
    assert VALIDATE_LINE in LOGICAL
    assert 'RULES_ARGS=(--access-rules "$RULES_JSON")' in LOGICAL
    assert (
        'if ! as_agent "$AGENT_PYTHON" -I -c "$WRITER" remove "$AGENT_HOME" "$CLOUD_NAME"; then'
        in LOGICAL
    )


def test_commands_called_by_absolute_resolved_path():
    for cmd in ("openstack", "sudo", "getent", "date"):
        for line in CODE:
            assert not re.match(rf"^{cmd}\s", line), line
    assert "OPENSTACK=$(resolve openstack)" in CODE
    assert 'check_trusted "$OPENSTACK" openstack' in CODE
    assert 'check_trusted "$SUDO" sudo' in CODE
    assert '"$STAT" -L -c %a -- "$1"' in TEXT
    assert 'real=$("$READLINK" -f -- "$path") || real=""' in TEXT
    assert not re.search(r"(?<![$\w])readlink\s", TEXT.replace("READLINK=/usr/bin/readlink", ""))


def test_no_real_hosts_or_ips():
    assert not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", RAW)
    assert not re.search(r"https?://[A-Za-z0-9]", RAW)


def test_writer_shape():
    assert "yaml.safe_load" in WRITER_PART
    assert "yaml.safe_dump" in WRITER_PART
    assert "tempfile.mkstemp" in WRITER_PART
    assert "os.replace" in WRITER_PART
    assert "os.fsync" in WRITER_PART
    assert "64 * 1024" in WRITER_PART
    assert "print(" not in WRITER_PART
    assert "yaml.load(" not in WRITER_PART
    assert 'len(args) == 6 and args[0] == "write"' in WRITER_PART
    assert 'len(args) == 3 and args[0] == "remove"' in WRITER_PART
    assert 'len(args) == 1 and args[0] == "rules"' in WRITER_PART
    assert 'separators=(",", ":")' in WRITER_PART
    compile(WRITER_PART, "writer", "exec")


def _scanned_files(target):
    """Files under ``target``, without git-ignored build metadata (``*.egg-info``)."""
    if target.is_file():
        return [target]
    return [
        p
        for p in target.rglob("*")
        if p.is_file()
        and not any(part.endswith(".egg-info") for part in p.relative_to(target).parts)
    ]


def _agent_path_offenders(targets):
    offenders = []
    for target in targets:
        for path in _scanned_files(target):
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            if "create-reader-credential" in text:
                offenders.append(path)
    return offenders


def test_agent_path_scan_skips_egg_info_only(tmp_path):
    src = tmp_path / "src"
    egg = src / "x.egg-info"
    egg.mkdir(parents=True)
    (egg / "PKG-INFO").write_text("see runtime/create-reader-credential.sh\n", encoding="utf-8")
    assert _agent_path_offenders([src]) == []
    module = src / "pkg" / "mod.py"
    module.parent.mkdir()
    module.write_text("# create-reader-credential\n", encoding="utf-8")
    assert _agent_path_offenders([src]) == [module]


def test_no_agent_path_references_script():
    targets = [ROOT / "src", ROOT / ".claude" / "skills", ROOT / "runtime" / "claude-settings.json"]
    assert _agent_path_offenders(targets) == []
    profile = json.loads((ROOT / "runtime" / "claude-settings.json").read_text(encoding="utf-8"))
    deny = profile["permissions"]["deny"]
    assert "Bash(openstack:*)" in deny
    assert "Bash(sudo:*)" in deny
