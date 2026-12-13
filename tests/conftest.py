"""Shared pytest fixtures.

Platform detection reads /etc/rhosp-release and may run one ``oc get`` by
default. Every test gets a detector that reports ``unknown`` instead, so no
test depends on (or reads) the host's /etc; tests that need detection
replace ``cli.platform_detector``. The default RHOSO probe of ``detect`` is
also replaced by one that finds nothing, so a test calling ``detect`` without
``rhoso_probe`` never runs a real ``oc``.

The ``ostack chat`` / ``ostack ask`` launch hooks are replaced by ones that
fail hard, so no test can ever start a real ``claude``; tests that need a
launch install recording fakes. The same holds for the ``claude auth``
hooks of ``ostack-agent login``/``logout`` (``agent_cli.claude_auth_login``,
``claude_logged_in``, ``claude_auth_logout``); only the explicit
fake-claude tests of ``claude_auth`` start a (fake) claude. The Claude CLI
login file is reported absent (``agent_cli.cli_login_present``).

The ``ostack os`` runners (in-process python-openstackclient and
subprocess) and binary resolver are replaced by ones that fail hard, so no
test can ever run a real ``openstack``; tests of ``ostack os`` install
recording fakes.

The nesting-guard variables (``OSTACK_AGENT_SESSION``, ``CLAUDECODE``) are
removed from every test's environment, so the suite behaves the same when it
runs inside Claude Code; tests of the guard set them explicitly.

The passwd home lookup of the provider token store fails hard, so no test
can ever read or write the real ``~/.config/ostack-agent``; tests of the
store pass ``home`` or install a temporary home. The claude-code path's
token hook (``agent_app.load_provider_token``) reports "no stored token" by
default; tests of the token hand-off install their own.

The passwd home lookup of the launcher (``launcher._home_dir``, used for the
installed Claude CLI at ``~/.local/bin/claude`` and for the user settings
when ``HOME`` is unset) returns a directory that does not exist, so no test
picks up a real installed ``claude`` or reads the real user settings; tests
pass ``home_dir`` to ``preflight`` when they need a home.

The credential probe of the line chat banner (``agent_app.credential_probe``)
returns None without a process, so no test ever runs the real ``ostack info
credential``; tests of the banner line install their own probe.

The default audit log of ``ostack-agent ask``/``chat``
(``agent_app.new_audit_log``) writes under a temporary home of its own, so
no test ever writes the real ``~/.local/state/ostack-agent``; tests of the
audit wiring pass ``audit=`` or install their own. That fixture only works
in-process: a test that runs ``ask``/``chat`` in a child interpreter must give
the child its own log under a temporary home. As a last line of defence the
whole session fails when the real ``~/.local/state/ostack-agent`` (looked up
in the passwd database, read with ``lstat`` only) differs after the run.
"""

import os
import pwd
from typing import Dict, Optional, Tuple

import pytest

from ostack_agent import agent_app, agent_cli, claude_auth, cli, launcher, provider_token
from ostack_agent import detect as platform_detect
from ostack_agent.audit import AuditLog
from ostack_agent.detect import Detection


def _unknown_detector(cfg):  # type: ignore[no-untyped-def]
    if cfg.platform != "auto":
        return Detection(platform=cfg.platform, source="config")
    return Detection(platform="unknown", source="none")


@pytest.fixture(autouse=True)
def _no_host_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "platform_detector", _unknown_detector)
    monkeypatch.setattr(platform_detect, "default_rhoso_probe", lambda: None)


def _no_real_claude(*args, **kwargs):  # type: ignore[no-untyped-def]
    pytest.fail("a test tried to start the real claude CLI", pytrace=False)


@pytest.fixture(autouse=True)
def _no_claude_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "launcher_exec", _no_real_claude)
    monkeypatch.setattr(cli, "launcher_run", _no_real_claude)
    monkeypatch.setattr(agent_app, "claude_popen", _no_real_claude)
    monkeypatch.setattr(agent_cli, "claude_auth_login", _no_real_claude)
    monkeypatch.setattr(agent_cli, "claude_logged_in", _no_real_claude)
    monkeypatch.setattr(agent_cli, "claude_auth_logout", _no_real_claude)
    monkeypatch.setattr(claude_auth, "popen", _no_real_claude)
    monkeypatch.setattr(agent_cli, "cli_login_present", lambda: False)


@pytest.fixture(autouse=True)
def _outside_agent_session(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in launcher.NESTED_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _no_real_openstack(*args, **kwargs):  # type: ignore[no-untyped-def]
    pytest.fail("a test tried to run the real openstack CLI", pytrace=False)


@pytest.fixture(autouse=True)
def _no_openstack_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "osc_inprocess_runner", _no_real_openstack)
    monkeypatch.setattr(cli, "osc_role_check", _no_real_openstack)
    monkeypatch.setattr(cli, "osc_runner", _no_real_openstack)
    monkeypatch.setattr(cli, "osc_resolve", _no_real_openstack)


def _no_real_home():  # type: ignore[no-untyped-def]
    pytest.fail("a test tried to use the real home of the provider token", pytrace=False)


@pytest.fixture(autouse=True)
def _no_real_token_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(provider_token, "passwd_home", _no_real_home)


@pytest.fixture(autouse=True)
def _no_stored_provider_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_app, "load_provider_token", lambda: None)


@pytest.fixture(autouse=True)
def _no_credential_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_app, "credential_probe", lambda: None)


@pytest.fixture(autouse=True)
def _no_real_launcher_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "_home_dir", lambda uid: "/nonexistent/ostack-test-passwd-home")


@pytest.fixture(autouse=True)
def _temporary_audit_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    def new_audit_log() -> AuditLog:
        home = tmp_path_factory.mktemp("audit-home")
        return AuditLog(home=str(home))

    monkeypatch.setattr(agent_app, "new_audit_log", new_audit_log)


def _real_audit_state() -> Optional[Dict[str, Tuple[int, int, int]]]:
    """``name -> (inode, size, mtime_ns)`` of the real audit directory (lstat only)."""
    try:
        home = pwd.getpwuid(os.geteuid()).pw_dir
    except KeyError:
        return None
    directory = os.path.join(home, ".local", "state", "ostack-agent")
    try:
        names = os.listdir(directory)
    except OSError:
        return {}
    state = {}
    for name in names:
        try:
            st = os.lstat(os.path.join(directory, name))
        except OSError:
            continue
        state[name] = (st.st_ino, st.st_size, st.st_mtime_ns)
    return state


@pytest.fixture(autouse=True, scope="session")
def _real_audit_log_untouched():
    before = _real_audit_state()
    yield
    after = _real_audit_state()
    if before != after:
        pytest.fail(
            "the test run wrote the real ~/.local/state/ostack-agent audit log", pytrace=False
        )
