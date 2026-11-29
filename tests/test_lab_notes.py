"""Checks for the lab findings documented in the skills and README.

I-8: nova-api can log a stale request ID on later ``OPTIONS /`` / ``GET /``
lines; the skills must tell the agent to ignore them as evidence.
I-9: every controller must be in the ``nodes`` inventory with role
``controller``; with an incomplete inventory an empty search is Unknown.
"""

import re
from pathlib import Path

import pytest
import yaml

from ostack_agent.config import parse_config

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / ".claude" / "skills"
TRACE = SKILLS / "trace-request-id" / "SKILL.md"
RCA = SKILLS / "openstack-rca" / "SKILL.md"
RCA_RHOSP = SKILLS / "openstack-rca" / "references" / "rhosp.md"
README = ROOT / "README.md"
CONFIG_HEADING = "## Configuration"


def _flat(path: Path) -> str:
    """File text with whitespace collapsed, so wrapped sentences match."""
    return " ".join(path.read_text(encoding="utf-8").split())


@pytest.mark.parametrize(
    "path", [TRACE, RCA, RCA_RHOSP], ids=lambda p: p.parent.name + "/" + p.name
)
def test_stale_request_id_note(path: Path) -> None:
    text = _flat(path)
    assert "`OPTIONS /`" in text
    assert "`GET /`" in text
    assert "stale" in text.lower()
    assert "nova-api" in text
    assert re.search(r"never (?:use|cite) them as evidence|they are never evidence", text)


@pytest.mark.parametrize("path", [TRACE, RCA, README], ids=lambda p: p.name)
def test_all_controllers_in_inventory_note(path: Path) -> None:
    text = _flat(path)
    lower = text.lower()
    assert "controller" in lower
    assert re.search(r"(?:all|every)\**\s+controllers?", lower)
    for service in ("nova-scheduler", "nova-conductor", "placement-api"):
        assert service in text
    assert "any controller" in lower
    assert "not evidence" in lower
    assert "ruled out" in lower


@pytest.mark.parametrize("path", [TRACE, RCA], ids=lambda p: p.parent.name)
def test_incomplete_inventory_is_unknown(path: Path) -> None:
    text = _flat(path)
    assert re.search(r"incomplete inventory[^.]*\"no matching lines\" is Unknown", text)


def _readme_config_example() -> str:
    text = README.read_text(encoding="utf-8")
    section = text.split(CONFIG_HEADING, 1)[1]
    match = re.search(r"```yaml\n(.*?)```", section, re.S)
    assert match, "no yaml example in the README Configuration section"
    return match.group(1)


def test_readme_config_example_lists_three_controllers() -> None:
    cfg = parse_config(yaml.safe_load(_readme_config_example()), "README")
    controllers = [n.name for n in cfg.nodes if "controller" in n.roles]
    assert controllers == [f"overcloud-controller-{i}" for i in range(3)]
    for node in cfg.nodes:
        assert node.address.startswith("192.0.2.") or node.address.endswith("example.com")
