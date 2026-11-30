"""Shared pytest fixtures.

Platform detection reads /etc/rhosp-release and may run one ``oc get`` by
default. Every test gets a detector that reports ``unknown`` instead, so no
test depends on (or reads) the host's /etc; tests that need detection
replace ``cli.platform_detector``. The default RHOSO probe of ``detect`` is
also replaced by one that finds nothing, so a test calling ``detect`` without
``rhoso_probe`` never runs a real ``oc``.
"""

import pytest

from ostack_agent import cli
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
