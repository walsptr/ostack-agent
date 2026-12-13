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

# R3-12: Claude CLI ignores `Glob(...)` allow rules ("use Read(./**)");
# `Read(./**)` already covers Glob, so the profile has no Glob rule.
EXPECTED_ALLOW = frozenset(("Bash(ostack:*)", "Read(./**)", "Grep(./**)"))
# Files that must not mention the dropped rule (lab notes and the
# PROGRESS/ROADMAP/DECISIONS history are exempt).
GLOB_RULE = "Glob(./**)"
GLOB_SCAN_DIRS = ("src", "runtime", "tests")
SECRET_PATHS = (
    "~/.config/openstack/**",
    # RHOSO: kubeconfig of the ostack-agent user (docs/rhoso-rbac.md).
    "~/.kube/**",
    "~/.ssh/**",
    "**/clouds.yaml",
    "**/secure.yaml",
)
REQUIRED_DENY = (
    "Bash(openstack:*)",
    "Bash(oc:*)",
    "Bash(kubectl:*)",
    "Bash(ssh:*)",
    "Bash(scp:*)",
    "Bash(curl:*)",
    "Bash(wget:*)",
    "Bash(podman:*)",
    "Bash(sudo:*)",
    # The agent never runs the node installer playbooks (M4.6).
    "Bash(ansible:*)",
    "Bash(ansible-playbook:*)",
    "Edit",
    "Write",
    "NotebookEdit",
    "WebFetch",
    "WebSearch",
    # M5 nesting guard: no agent session inside an agent session.
    "Bash(ostack chat:*)",
    "Bash(ostack ask:*)",
    "Bash(ostack-agent:*)",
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
# M5: `ostack-agent` is the agent application, not a read tool; a session
# must never be able to start a nested agent.
ALLOWED_BASH_PREFIXES = frozenset(("ostack",))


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


def test_no_glob_allow() -> None:
    for rule in _profile()["permissions"]["allow"]:
        assert not rule.startswith("Glob"), rule


def test_dropped_glob_rule_not_referenced() -> None:
    files = [README] + [
        path
        for name in GLOB_SCAN_DIRS
        for path in sorted((ROOT / name).rglob("*"))
        if path.is_file()
        and "__pycache__" not in path.parts
        # Git-ignored build metadata (PKG-INFO copies the README), not code.
        and not any(part.endswith(".egg-info") for part in path.parts)
    ]
    offenders = [
        str(path.relative_to(ROOT))
        for path in files
        # This file names the rule only to forbid it.
        if path != Path(__file__).resolve()
        and GLOB_RULE in path.read_text(encoding="utf-8", errors="replace")
    ]
    assert offenders == []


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
    # N-3: project allow rules need workspace trust; --settings is primary.
    "Passing the profile with `--settings` is the primary way",
    "until the workspace is trusted",
    "the deny rules still apply",
    "every `ostack` call therefore asks for approval",
    "trust dialog",
    # N-4: built-in read-only commands of Claude Code are auto-approved.
    "built-in read-only commands",
    "`id`",
    "`ls`",
    "`cat`",
    "compound",
    "`ostack info server` followed by `; id`",
    'not an "`ostack` only" allowlist',
    "The deploy copy must hold no secrets",
    "Always start the session from the deploy copy",
    # M4.5 part 3 / M5: `ostack-agent` (= `ostack chat`) is the primary
    # step; claude is background.
    "Start the agent with `ostack-agent` as the user `ostack-agent`",
    "`ostack-agent` without arguments is the same as `ostack-agent chat` and as `ostack chat`",
    "`ostack chat` keeps working",
    "`ostack-agent` runs the preflight checks first",
    "refuses root and the TripleO `stack` user",
    "byte-identical to this version (profile hash, no symlink)",
    "no `.claude/settings.local.json`",
    "with `runtime/claude-settings.json` from that deploy root",
    "this is what `ostack-agent` (and `ostack chat`) runs",
    "do not start `claude` by hand",
    "when `~/.claude/settings.json` of `ostack-agent` could widen the permissions",
    '`{"theme":"auto"}`',
    "`OS_PASSWORD`",
    "never its value",
    "must not be writable by group or other",
)

# Overstated claims removed in M3.6 (N-4); checked over the whole README.
FORBIDDEN_README_PHRASES = (
    "allows only `ostack`",
    "may only run `ostack`",
)
SERVER_SIDE_HEADING = "### Server-side read-only on RHOSP 17.1 (cloud owner)"


@pytest.mark.parametrize("phrase", RUN_PHRASES)
def test_readme_run_section_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_run_section())


def test_readme_run_command_in_code_block() -> None:
    # The manual claude command stays, but only as background after the
    # primary `ostack chat` step.
    section = _run_section()
    assert "```sh\nclaude --settings runtime/claude-settings.json\n```" in section


def _code_blocks(text: str) -> list:
    return re.findall(r"```sh\n(.*?)```", text, flags=re.S)


def test_readme_run_primary_step_is_ostack_agent() -> None:
    section = _run_section()
    blocks = _code_blocks(section)
    first = blocks[0].splitlines()
    assert first == ["sudo runuser -l ostack-agent", "source ~/venv/bin/activate", "ostack-agent"]
    assert first[-1] == "ostack-agent"
    assert not any("claude" in line for line in first)
    claude_line = section.index("\nclaude --settings runtime/claude-settings.json\n")
    assert section.index("\nsudo runuser -l ostack-agent\n") < claude_line
    assert section.index("\nostack-agent\n") < claude_line


def test_readme_run_has_one_ask_example() -> None:
    blocks = _code_blocks(_run_section())
    asks = [line for b in blocks for line in b.splitlines() if line.startswith("ostack ask ")]
    assert len(asks) == 1
    assert re.fullmatch(r'ostack ask "[^"]+"', asks[0])


def test_readme_run_claude_only_as_background() -> None:
    section = _run_section()
    claude_line = section.index("\nclaude --settings runtime/claude-settings.json\n")
    background = section.index("this is what `ostack-agent` (and `ostack chat`) runs")
    assert background < claude_line


def _normalized(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("phrase", FORBIDDEN_README_PHRASES)
def test_readme_has_no_ostack_only_claim(phrase: str) -> None:
    text = README.read_text(encoding="utf-8")
    assert phrase not in _normalized(text)


def test_readme_run_section_primary_before_alternative() -> None:
    section = _run_section()
    primary = section.index("is the primary way")
    alternative = section.index("Alternatively, copy the profile")
    assert primary < alternative


def test_readme_server_side_profile_layer_wording() -> None:
    text = README.read_text(encoding="utf-8")
    start = text.index(SERVER_SIDE_HEADING)
    layer = text[start : text.index("\n3. ", start)]
    flat = _normalized(layer)
    assert "allows `ostack` without a prompt" in flat
    assert "built-in read-only commands" in flat
    assert "must hold no secrets" in flat
    for command in ("`openstack`", "`curl`", "`ssh`"):
        assert command in flat
