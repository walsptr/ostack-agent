"""Tests of claude_auth (R5-1c) with a fake ``claude`` script."""

import ast
import json
import sys
from pathlib import Path

import pytest

from ostack_agent import claude_auth

PKG = Path(claude_auth.__file__).resolve().parent

FAKE = r"""#!{python}
import json, os, sys, time
mode = os.environ.get("FAKE_MODE", "ok")
with open({record!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(),
                         "token": "CLAUDE_CODE_OAUTH_TOKEN" in os.environ,
                         "ospw": "OS_PASSWORD" in os.environ}}) + "\n")
word = sys.argv[2] if len(sys.argv) > 2 else ""
if mode == "hang":
    time.sleep(60)
if word == "login":
    sys.exit(0 if mode == "ok" else 1)
if word == "status":
    if mode == "garbage":
        print("not json")
    elif mode == "nobool":
        print(json.dumps({{"loggedIn": "yes"}}))
    else:
        print(json.dumps({{"loggedIn": mode == "ok", "authMethod": "claude.ai"}}))
    sys.exit(0 if mode == "ok" else 1)
if word == "logout":
    sys.exit(0 if mode == "ok" else 2)
sys.exit(9)
"""


@pytest.fixture
def fake(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setattr(claude_auth, "popen", subprocess.Popen)
    record = tmp_path / "record.jsonl"
    script = tmp_path / "claude"
    script.write_text(FAKE.format(python=sys.executable, record=str(record)))
    script.chmod(0o755)
    return str(script), record


def _env(mode, extra=None):
    env = {"PATH": "/usr/bin:/bin", "FAKE_MODE": mode}
    env.update(extra or {})
    return env


def _records(record):
    return [json.loads(line) for line in record.read_text().splitlines()]


def test_login_status_logout_ok(fake):
    script, record = fake
    env = _env("ok")
    assert claude_auth.login(script, env) == 0
    assert claude_auth.logged_in(script, env) is True
    assert claude_auth.logout(script, env) is True
    recs = _records(record)
    assert [r["argv"] for r in recs] == [["auth", "login"], ["auth", "status"], ["auth", "logout"]]
    assert all(r["cwd"] == "/" for r in recs)


@pytest.mark.parametrize("mode, expected", [("bad", False), ("garbage", None), ("nobool", None)])
def test_logged_in_fails_closed(fake, mode, expected):
    script, _ = fake
    assert claude_auth.logged_in(script, _env(mode)) is expected


def test_failures(fake):
    script, _ = fake
    assert claude_auth.login(script, _env("bad")) == 1
    assert claude_auth.logout(script, _env("bad")) is False


def test_login_timeout_kills_the_child(fake):
    script, _ = fake
    assert claude_auth.login(script, _env("hang"), timeout_s=0.5) == claude_auth.TIMED_OUT


def test_quick_timeout(fake, monkeypatch):
    script, _ = fake
    monkeypatch.setattr(claude_auth, "QUICK_TIMEOUT_S", 0.5)
    assert claude_auth.logged_in(script, _env("hang")) is None
    assert claude_auth.logout(script, _env("hang")) is False


def test_missing_binary(fake, tmp_path):
    missing = str(tmp_path / "nope")
    assert claude_auth.login(missing, {}) == -1
    assert claude_auth.logged_in(missing, {}) is None
    assert claude_auth.logout(missing, {}) is False


@pytest.mark.parametrize("bad", ["claude", "", "rel/claude", "/x\0y", None])
def test_relative_path_refused(bad):
    for fn in (claude_auth.login, claude_auth.logged_in, claude_auth.logout):
        with pytest.raises(ValueError, match="absolute path"):
            fn(bad, {})


def test_auth_env_drops_secrets_and_the_token():
    env = claude_auth.auth_env(
        {"PATH": "/usr/bin", "OS_PASSWORD": "x", "CLAUDE_CODE_OAUTH_TOKEN": "y", "LANG": "C"}
    )
    assert "OS_PASSWORD" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["LANG"] == "C"


def test_status_output_is_bounded(fake, monkeypatch):
    script, _ = fake
    monkeypatch.setattr(claude_auth, "MAX_STATUS_BYTES", 5)
    assert claude_auth.logged_in(script, _env("ok")) is None


def test_argv_is_fixed_and_no_shell():
    tree = ast.parse((PKG / "claude_auth.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "shell":
            assert isinstance(node.value, ast.Constant) and node.value.value is False


def test_login_ctrl_c_ends_and_reaps_the_child(fake, monkeypatch):
    script, _ = fake

    class Proc:
        def __init__(self):
            self.signals = []
            self.waits = 0
            self.done = False

        def wait(self, timeout=None):
            self.waits += 1
            if self.waits == 1:
                raise KeyboardInterrupt
            if self.waits == 2:
                raise KeyboardInterrupt  # a second Ctrl-C in the grace wait
            if not self.done:
                raise claude_auth.subprocess.TimeoutExpired("claude", timeout)
            return -15

        def poll(self):
            return -15 if self.done else None

        def send_signal(self, sig):
            self.signals.append(sig)
            self.done = True

    proc = Proc()
    monkeypatch.setattr(claude_auth, "popen", lambda *a, **k: proc)
    assert claude_auth.login(script, {}) == claude_auth.CANCELLED
    assert proc.signals == [claude_auth.signal.SIGTERM]
    assert claude_auth.signal.getsignal(claude_auth.signal.SIGINT) is not (
        claude_auth.signal.SIG_IGN
    )
