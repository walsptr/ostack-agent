"""Shared pytest fixtures.

Platform detection reads /etc/rhosp-release and may run one ``oc get`` by
default. Every test gets a detector that reports ``unknown`` instead, so no
test depends on (or reads) the host's /etc; tests that need detection
replace ``cli.platform_detector``. The default RHOSO probe of ``detect`` is
also replaced by one that finds nothing, so a test calling ``detect`` without
``rhoso_probe`` never runs a real ``oc``.

The ``ostack chat`` / ``ostack ask`` launch hooks are replaced by ones that
fail hard, so no test can ever start a real ``claude``; tests that need a
launch install recording fakes.

The ``ostack os`` runner and binary resolver are replaced by ones that fail
hard, so no test can ever run a real ``openstack``; tests of ``ostack os``
install recording fakes.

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
"""

import pytest

from ostack_agent import agent_app, cli, launcher, provider_token
from ostack_agent import detect as platform_detect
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


@pytest.fixture(autouse=True)
def _outside_agent_session(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in launcher.NESTED_ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _no_real_openstack(*args, **kwargs):  # type: ignore[no-untyped-def]
    pytest.fail("a test tried to run the real openstack CLI", pytrace=False)


@pytest.fixture(autouse=True)
def _no_openstack_run(monkeypatch: pytest.MonkeyPatch) -> None:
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
def _no_real_launcher_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launcher, "_home_dir", lambda uid: "/nonexistent/ostack-test-passwd-home")
