"""Checks for the runtime permission profile runtime/claude-settings.json.

The profile is the Claude Code permission layer of the operator session
(next to ``ostack_agent.readonly`` and the node wrapper). The checks are
fail-closed: any allow rule outside the expected set fails.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict

import pytest

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "runtime" / "claude-settings.json"
PROJECT_SETTINGS = ROOT / ".claude" / "settings.json"
README = ROOT / "README.md"
RUN_HEADING = "### 7. Run the agent"

EXPECTED_ALLOW = frozenset(
    ("Bash(ostack:*)", "Bash(ostack-agent:*)", "Read(./**)", "Grep(./**)", "Glob(./**)")
)
SECRET_PATHS = (
    "~/.config/openstack/**",
    "~/.ssh/**",
    "**/clouds.yaml",
    "**/secure.yaml",
)
REQUIRED_DENY = (
    "Bash(openstack:*)",
    "Bash(oc:*)",
    "Bash(ssh:*)",
    "Bash(scp:*)",
    "Bash(curl:*)",
    "Bash(wget:*)",
    "Bash(podman:*)",
    "Bash(sudo:*)",
    "Edit",
    "Write",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
) + tuple(f"{tool}({path})" for tool in ("Read", "Grep") for path in SECRET_PATHS)
# Director (TripleO) secrets of the stack user and /etc/openstack.
DIRECTOR_SECRET_DENY = (
    "Read(//etc/openstack/**)",
    "Read(~/overcloudrc)",
    "Read(~/stackrc)",
    "Read(~/*rc)",
    "Read(~/overcloud-deploy/**)",
    "Read(~/tripleo-deploy/**)",
    "Read(~/undercloud-passwords.conf)",
)
# Unscoped file tools would reach every file of the user running the agent.
UNSCOPED_FILE_ALLOWS = ("Read", "Grep", "Glob", "Read(**)", "Read(~/**)", "Read(//**)")
GENERIC_SHELL_ALLOWS = (
    "Bash",
    "Bash(*)",
    "Bash(:*)",
    "Bash(bash:*)",
    "Bash(sh:*)",
    "Bash(zsh:*)",
    "Bash(python*:*)",
    "Bash(python3:*)",
    "Bash(env:*)",
    "Bash(xargs:*)",
    "Bash(sudo:*)",
)
BASH_RULE_RE = re.compile(r"^Bash(?:\((?P<prefix>[^:()]*):\*\))?$")
ALLOWED_BASH_PREFIXES = frozenset(("ostack", "ostack-agent"))


def _profile() -> Dict[str, Any]:
    return json.loads(PROFILE.read_text(encoding="utf-8"))


def _run_section() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index(RUN_HEADING)
    end = text.index("\n## ", start)
    return text[start:end]


def test_profile_is_valid_json_object() -> None:
    profile = _profile()
    assert isinstance(profile, dict)
    assert isinstance(profile["permissions"], dict)
    assert isinstance(profile["permissions"]["allow"], list)
    assert isinstance(profile["permissions"]["deny"], list)


def test_allow_is_exactly_expected_set() -> None:
    allow = _profile()["permissions"]["allow"]
    assert len(allow) == len(set(allow))
    assert set(allow) == EXPECTED_ALLOW


@pytest.mark.parametrize("rule", REQUIRED_DENY + DIRECTOR_SECRET_DENY)
def test_required_deny_present(rule: str) -> None:
    assert rule in _profile()["permissions"]["deny"]


def test_bypass_permissions_mode_disabled() -> None:
    assert _profile()["permissions"]["disableBypassPermissionsMode"] == "disable"


@pytest.mark.parametrize("rule", GENERIC_SHELL_ALLOWS)
def test_no_generic_shell_allow(rule: str) -> None:
    assert rule not in _profile()["permissions"]["allow"]


@pytest.mark.parametrize("rule", UNSCOPED_FILE_ALLOWS)
def test_no_unscoped_file_allow(rule: str) -> None:
    assert rule not in _profile()["permissions"]["allow"]


def test_file_tool_allows_scoped_to_start_directory() -> None:
    for rule in _profile()["permissions"]["allow"]:
        if not rule.startswith("Bash"):
            assert rule.endswith("(./**)"), rule


def test_bash_allows_only_ostack() -> None:
    for rule in _profile()["permissions"]["allow"]:
        if not rule.startswith("Bash"):
            continue
        match = BASH_RULE_RE.match(rule)
        assert match is not None, rule
        assert match.group("prefix") in ALLOWED_BASH_PREFIXES, rule


def test_allow_and_deny_do_not_overlap() -> None:
    permissions = _profile()["permissions"]
    assert not set(permissions["allow"]) & set(permissions["deny"])


def test_profile_has_no_other_permission_keys() -> None:
    permissions = _profile()["permissions"]
    assert set(permissions) == {"allow", "deny", "disableBypassPermissionsMode"}
    assert set(_profile()) == {"permissions"}


def test_root_project_settings_do_not_block_development() -> None:
    if not PROJECT_SETTINGS.exists():
        return
    settings = json.loads(PROJECT_SETTINGS.read_text(encoding="utf-8"))
    deny = settings.get("permissions", {}).get("deny", [])
    for tool in ("Edit", "Write"):
        assert not [rule for rule in deny if rule == tool or rule.startswith(f"{tool}(")], tool


RUN_PHRASES = (
    "runtime/claude-settings.json",
    "claude --settings runtime/claude-settings.json",
    "copy the profile to `.claude/settings.json` only in the\noperator's deploy copy",
    "`~/.claude/settings.json`",
    "`.claude/settings.json`",
    "`.claude/settings.local.json`",
    "`--settings`",
    "can allow again",
    "There must be no `.claude/settings.local.json`",
    "Refuse every permission prompt for a command that is not `ostack`",
    "`Read(./**)`",
    "`/etc/openstack/**`",
    "`~/overcloudrc`",
    "`~/stackrc`",
    "`~/overcloud-deploy/**`",
    "`~/tripleo-deploy/**`",
    "`~/undercloud-passwords.conf`",
    "relative to the start directory",
    "`ls .claude/settings.local.json` must fail",
    "no permissive allow rules at the user level",
    "--expiration",
    "1–2 days",
    "openstack application credential delete",
    "human step",
    "Never run the operator agent with `--dangerously-skip-permissions`",
)


@pytest.mark.parametrize("phrase", RUN_PHRASES)
def test_readme_run_section_phrases(phrase: str) -> None:
    assert phrase in _run_section()


def test_readme_run_command_in_code_block() -> None:
    section = _run_section()
    assert "```sh\nclaude --settings runtime/claude-settings.json\n```" in section
