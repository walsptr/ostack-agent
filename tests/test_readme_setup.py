"""Checks for the README setup section and access-rules.example.yaml.

The access rules are matched with the Keystone (keystonemiddleware) wildcard
semantics: ``*`` is exactly one non-empty path segment, ``**`` is anything
(zero or more segments). A fixed table maps every read method of the
``api/`` facade to the concrete request paths openstacksdk sends for it.
"""

import json
import re
from pathlib import Path
from typing import Dict, List, Tuple

import pytest
import yaml

from ostack_agent.api import client
from tests.test_skills import DOC_NETS, IPV4_RE, SECRET_RE, extract_code, validate_ostack_command

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
ACCESS_RULES = ROOT / "access-rules.example.yaml"
SETUP_HEADING = "## Setup (RHOSP 17.1)"
SERVICES = frozenset(("compute", "network", "volumev3"))
RULE_KEYS = {"service", "method", "path"}
# A trailing "/" is allowed only on a bare version document path (/v2.1/).
PATH_RE = re.compile(r"^/[A-Za-z0-9._*-]+(?:/[A-Za-z0-9._*-]+)*$")
VERSION_DOC_RE = re.compile(r"^/v\d+(?:\.\d+)?/$")
P = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"  # fictitious project ID
U = "11111111-2222-3333-4444-555555555555"  # fictitious resource ID

# Facade method -> concrete (service, path) requests it sends (query strings
# such as ?name=, ?usage=True are not part of the matched path).
FACADE_CALLS: Dict[str, List[Tuple[str, str]]] = {
    "compute.servers": [("compute", "/v2.1/servers/detail")],
    "compute.get_server": [("compute", f"/v2.1/servers/{U}")],
    "compute.find_server": [
        ("compute", "/v2.1/servers/web-1"),
        ("compute", "/v2.1/servers"),
        ("compute", "/v2.1/servers/detail"),
    ],
    "compute.server_actions": [("compute", f"/v2.1/servers/{U}/os-instance-actions")],
    "compute.hypervisors": [("compute", "/v2.1/os-hypervisors/detail")],
    "compute.get_hypervisor": [("compute", f"/v2.1/os-hypervisors/{U}")],
    "compute.find_hypervisor": [
        ("compute", "/v2.1/os-hypervisors/compute-0.example.com"),
        ("compute", "/v2.1/os-hypervisors/detail"),
        ("compute", "/v2.1/os-hypervisors"),
    ],
    "compute.services": [("compute", "/v2.1/os-services")],
    "compute.get_quota_set": [
        ("compute", f"/v2.1/os-quota-sets/{P}"),
        ("compute", f"/v2.1/os-quota-sets/{P}/detail"),
    ],
    "network.agents": [("network", "/v2.0/agents")],
    "network.get_agent": [("network", f"/v2.0/agents/{U}")],
    "network.ports": [("network", "/v2.0/ports")],
    "network.get_port": [("network", f"/v2.0/ports/{U}")],
    "network.find_port": [("network", "/v2.0/ports/port-a"), ("network", "/v2.0/ports")],
    "network.get_quota": [("network", f"/v2.0/quotas/{P}/details")],
    "block_storage.volumes": [("volumev3", f"/v3/{P}/volumes/detail")],
    "block_storage.get_volume": [("volumev3", f"/v3/{P}/volumes/{U}")],
    "block_storage.find_volume": [
        ("volumev3", f"/v3/{P}/volumes/vol-a"),
        ("volumev3", f"/v3/{P}/volumes/detail"),
        ("volumev3", f"/v3/{P}/volumes"),
    ],
    "block_storage.get_quota_set": [("volumev3", f"/v3/{P}/os-quota-sets/{P}")],
    # Version discovery of the versioned endpoints (see docs/DECISIONS.md).
    "discovery.compute": [("compute", "/v2.1"), ("compute", "/v2.1/")],
    "discovery.volumev3": [("volumev3", "/v3"), ("volumev3", "/v3/")],
}

# Requests that must never be allowed: write actions, secret-bearing reads
# and resources the agent does not use.
DENIED_PATHS: List[Tuple[str, str]] = [
    ("compute", f"/v2.1/servers/{U}/action"),
    ("compute", f"/v2.1/servers/{U}/os-server-password"),
    ("compute", f"/v2.1/servers/{U}/remote-consoles"),
    ("compute", "/v2.1/os-keypairs"),
    ("compute", f"/v2.1/os-quota-sets/{P}/defaults"),
    ("network", f"/v2.0/ports/{U}/add_allowed_address_pairs"),
    ("volumev3", f"/v3/{P}/volumes/{U}/action"),
    ("identity", "/v3/users"),
]

FACADES = {
    "compute": client.ReadOnlyCompute,
    "network": client.ReadOnlyNetwork,
    "block_storage": client.ReadOnlyBlockStorage,
}


def keystone_path_matches(request_path: str, rule_path: str) -> bool:
    """Keystone access rule matching: ``*`` one segment, ``**`` anything."""
    regex = ""
    for part in re.findall(r"\*\*|\*|[^*]+", rule_path):
        if part == "**":
            regex += ".*"
        elif part == "*":
            regex += "[^/]+"
        else:
            regex += re.escape(part)
    return re.fullmatch(regex, request_path) is not None


def _rules() -> List[Dict[str, str]]:
    return yaml.safe_load(ACCESS_RULES.read_text(encoding="utf-8"))


def _allowed(service: str, path: str) -> bool:
    return any(
        rule["service"] == service
        and rule["method"] == "GET"
        and keystone_path_matches(path, rule["path"])
        for rule in _rules()
    )


def _setup_section() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index(SETUP_HEADING)
    end = text.index("\n## ", start + len(SETUP_HEADING))
    return text[start:end]


def test_matcher_semantics() -> None:
    assert keystone_path_matches("/v2.1/servers/x", "/v2.1/servers/*")
    assert not keystone_path_matches("/v2.1/servers/x/action", "/v2.1/servers/*")
    assert not keystone_path_matches("/v2.1/servers/", "/v2.1/servers/*")
    assert keystone_path_matches("/v2.1/servers/x/action", "/v2.1/servers/**")
    assert keystone_path_matches("/v2.1/servers", "/v2.1/servers")
    assert not keystone_path_matches("/v2.1/serversx", "/v2.1/servers")


def test_access_rules_shape() -> None:
    text = ACCESS_RULES.read_text(encoding="utf-8")
    rules = yaml.safe_load(text)
    # The OpenStack client reads --access-rules files as JSON.
    assert json.loads(text) == rules
    assert isinstance(rules, list) and rules
    seen = set()
    for rule in rules:
        assert isinstance(rule, dict) and set(rule) == RULE_KEYS, rule
        assert rule["method"] == "GET", rule
        assert rule["service"] in SERVICES, rule
        path = rule["path"]
        assert isinstance(path, str), rule
        assert PATH_RE.match(path) or VERSION_DOC_RE.match(path), rule
        assert "{" not in path and "}" not in path, rule
        assert path.strip("/") not in ("*", "**"), rule
        assert "action" not in path.split("/"), rule
        assert (rule["service"], path) not in seen, rule
        seen.add((rule["service"], path))


def test_access_rules_have_no_wide_wildcards() -> None:
    for rule in _rules():
        segments = rule["path"].split("/")[1:]
        # At least the version segment and one resource segment are literal.
        assert "*" not in segments[0] and "**" not in rule["path"], rule


def test_facade_table_lists_every_facade_method() -> None:
    names = set()
    for prefix, cls in FACADES.items():
        for name, value in vars(cls).items():
            if callable(value) and not name.startswith("_"):
                names.add(f"{prefix}.{name}")
    table = {name for name in FACADE_CALLS if not name.startswith("discovery.")}
    assert table == names


@pytest.mark.parametrize("method", sorted(FACADE_CALLS))
def test_access_rules_cover_facade_calls(method: str) -> None:
    for service, path in FACADE_CALLS[method]:
        assert _allowed(service, path), (method, service, path)


@pytest.mark.parametrize("request_", DENIED_PATHS, ids=[p for _, p in DENIED_PATHS])
def test_access_rules_deny_other_paths(request_: Tuple[str, str]) -> None:
    assert not _allowed(*request_)


def test_access_rules_have_no_scrub_problems() -> None:
    text = ACCESS_RULES.read_text(encoding="utf-8")
    assert not IPV4_RE.search(text)
    assert not SECRET_RE.search(text)
    assert "://" not in text


def test_setup_heading_before_commands() -> None:
    lines = README.read_text(encoding="utf-8").splitlines()
    assert lines.count(SETUP_HEADING) == 1
    assert lines.index(SETUP_HEADING) < lines.index("## Commands")


SUBSECTIONS = (
    "### 1. Install on the director or bastion",
    "### 2. Reader application credential (operator, human step)",
    "### 3. clouds.yaml",
    "### 4. config.yaml",
    "### 5. ssh access to the nodes",
    "### 6. Verify",
    "### 7. Run the agent",
)

KEYWORDS = {
    "a-install": ("Python 3.9", "python3 -m venv", "pip install .", "No root"),
    "b-app-cred": (
        "service_type",
        "`[access_rules_config]`",
        "adjust `volumev3`",
        "short expiry",
        "openstack application credential create",
        "--role reader",
        "--access-rules access-rules.example.yaml",
        "human step",
        "never creates",
        "Do not pass `--unrestricted`",
    ),
    "c-options": (
        "Preferred when those commands are needed",
        "Not recommended",
        "`POST /v3/users`",
    ),
    "c-policy": (
        "Wallaby",
        "`os-hypervisors`",
        "`os-services`",
        "network `agents`",
        "`admin`",
        "403 Forbidden",
        "docs/DECISIONS.md",
    ),
    "d-clouds": (
        "auth_type: v3applicationcredential",
        "application_credential_id: <APP_CRED_ID>",
        "application_credential_secret: <APP_CRED_SECRET>",
        "chmod 600",
    ),
    "e-config": ("config.example.yaml", "ssh_user: ostack-ro"),
    "f-ssh": (
        "known_hosts",
        "StrictHostKeyChecking=yes",
        "BatchMode=yes",
        "node-wrapper/INSTALL.md",
        "ssh-keyscan",
        "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub",
    ),
    "h-agent": ("Claude Code", ".claude/skills/"),
}


def test_setup_subsections_in_order() -> None:
    section = _setup_section()
    positions = [section.index(heading) for heading in SUBSECTIONS]
    assert positions == sorted(positions)


@pytest.mark.parametrize("part", sorted(KEYWORDS))
def test_setup_keywords(part: str) -> None:
    section = _setup_section()
    for keyword in KEYWORDS[part]:
        assert keyword in section, (part, keyword)


def _ostack_commands(section: str) -> List[str]:
    command_lines, _, inline = extract_code(section)
    commands = [line.strip() for line in command_lines if line.split()[:1] == ["ostack"]]
    commands += [span for span in inline if span.split()[:1] == ["ostack"] and span != "ostack"]
    return commands


def test_setup_ostack_commands_are_valid() -> None:
    commands = _ostack_commands(_setup_section())
    assert commands
    for command in commands:
        assert validate_ostack_command(command) is None, command


def test_setup_verify_order() -> None:
    section = _setup_section()
    verify = section[section.index("### 6. Verify") : section.index("### 7.")]
    command_lines, _, _ = extract_code(verify)
    assert [line.strip() for line in command_lines if line.strip()] == [
        "ostack detect",
        "ostack info server",
        "ostack node <node> uptime",
        "ostack cp-health",
    ]


def test_setup_clouds_yaml_example_uses_placeholders() -> None:
    section = _setup_section()
    block = section.split("```yaml\n", 1)[1].split("```", 1)[0]
    cloud = yaml.safe_load(block)["clouds"]["overcloud-reader"]
    assert cloud["auth_type"] == "v3applicationcredential"
    for key, value in cloud["auth"].items():
        if key != "auth_url":
            assert re.fullmatch(r"<[A-Z_]+>", value), key


# Only ".json" right after the final label disables a match
# (".claude/settings.local.json" is a file name, not a host); any other
# continuation such as "ctrl.corp.example", "node.local.lab" or a ccTLD like
# ".py" / ".md" / ".sh" still matches.
HOSTNAME_RE = re.compile(
    r"\b[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.(?:com|net|org|io|local|lan|internal|corp|cloud)\b"
    r"(?!\.json\b)"
)
URL_HOST_RE = re.compile(r"https?://([^/:\s`]+)")


def test_setup_has_no_real_addresses_hosts_or_secrets() -> None:
    section = _setup_section()
    for match in IPV4_RE.finditer(section):
        assert match.group(0).startswith(DOC_NETS), match.group(0)
    for match in HOSTNAME_RE.finditer(section):
        assert match.group(0).endswith("example.com"), match.group(0)
    for host in URL_HOST_RE.findall(section):
        assert host.endswith("example.com"), host
    assert not SECRET_RE.search(section)
    for line in section.splitlines():
        if re.search(r"(secret|password)\s*:", line, re.IGNORECASE):
            assert re.search(r":\s*<[A-Z_]+>\s*$", line), line


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("ctrl-0.corp", True),
        ("see ctrl-0.corp.", True),
        ("node.example.local", True),
        ("ctrl.corp.example", True),
        ("api.example.com.br", True),
        ("node.local.lab", True),
        ("a.internal.mycompany", True),
        ("api.example.com.py", True),
        ("ctrl.corp.md", True),
        ("node.local.sh", True),
        (".claude/settings.local.json", False),
    ],
)
def test_hostname_re(text: str, found: bool) -> None:
    assert bool(HOSTNAME_RE.search(text)) is found


def test_setup_known_hosts_append_after_fingerprint_check() -> None:
    section = _setup_section()
    scan = section.index("ssh-keyscan -t ed25519")
    compare = section.index("ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub")
    append = section.index(">> ~/.ssh/known_hosts")
    assert scan < compare < append
    assert section.count(">> ~/.ssh/known_hosts") == 1
