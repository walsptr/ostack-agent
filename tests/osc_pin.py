"""Test helpers for the pinned clouds.yaml of the `openstack_cli` path (R4-e2d).

Only scrubbed placeholder values (example.invalid, no credential).
"""

from pathlib import Path
from typing import Any, Sequence

import pytest

from ostack_agent import osc

CLOUDS_YAML = (
    "clouds:\n"
    "  lab-reader:\n"
    "    auth:\n"
    "      auth_url: https://keystone.example.invalid:5000/v3\n"
    "    region_name: regionOne\n"
)


def make_clouds_home(base: Path, name: str = "osc-home", cloud: str = "lab-reader") -> Path:
    """A HOME holding ``.config/openstack/clouds.yaml`` with an entry for
    ``cloud``; returns the HOME path."""
    home = base / name
    directory = home / ".config" / "openstack"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "clouds.yaml").write_text(
        CLOUDS_YAML.replace("lab-reader", cloud), encoding="utf-8"
    )
    return home


def use_clouds_home(base: Path, monkeypatch: pytest.MonkeyPatch, cloud: str = "lab-reader") -> Path:
    """Point HOME at a clouds home and the site directory at an empty one.

    Calling it again for the same ``base`` is fine (same paths).
    """
    home = make_clouds_home(base, cloud=cloud)
    site = base / "osc-site"
    site.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(osc, "SITE_OPENSTACK_DIR", str(site))
    return home


def reader_roles(cfg: Any, clouds: osc.CloudsFiles) -> Sequence[str]:
    return ("reader",)
