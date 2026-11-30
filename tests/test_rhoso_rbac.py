"""Checks for the RHOSO read-only RBAC manifest and its document.

``rhoso-rbac.example.yaml`` is the cluster-side read-only boundary of the
agent on RHOSO 18; ``docs/rhoso-rbac.md`` explains how a cluster admin
applies it. The checks are fail-closed: the Role rules must match the
allowlist below exactly.
"""

import re
import shlex
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

import pytest
import yaml

from ostack_agent import readonly
from ostack_agent.readonly import ReadOnlyViolation

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "rhoso-rbac.example.yaml"
DOC = ROOT / "docs" / "rhoso-rbac.md"
README = ROOT / "README.md"

NAME = "ostack-agent-reader"
NAMESPACE = "openstack"
RBAC_API = "rbac.authorization.k8s.io/v1"
ALLOWED_VERBS = frozenset(("get", "list"))
ALLOWED_PAIRS = frozenset(
    (
        ("", "pods"),
        ("", "pods/log"),
        ("", "events"),
        ("core.openstack.org", "openstackcontrolplanes"),
        ("core.openstack.org", "openstackversions"),
        ("dataplane.openstack.org", "openstackdataplanenodesets"),
        ("dataplane.openstack.org", "openstackdataplanedeployments"),
    )
)
FORBIDDEN_RESOURCES = (
    "secrets",
    "configmaps",
    "pods/exec",
    "pods/attach",
    "pods/portforward",
    "pods/proxy",
    "services/proxy",
    "serviceaccounts/token",
    "nodes/proxy",
    "nodes",
    "rolebindings",
    "roles",
    "impersonate",
)
BUILTIN_ROLES = ("view", "edit", "admin", "cluster-admin")

ADMIN_MARK = "(cluster admin)"
AGENT_HEADING = "## 5. Verify as the agent user (`ostack-agent`)"
SETUP_HEADING = "## 4. Write the kubeconfig (operator, runtime host)"
CREATE_HEADING = "## 3. Create the token (cluster admin)"
RUNUSER_PREFIX = (
    "runuser -u ostack-agent -- env -i HOME=/home/ostack-agent PATH=/usr/bin:/bin bash -c '"
)
HEADING_RE = re.compile(r"^#{2,3} ", re.MULTILINE)
FENCE_RE = re.compile(r"^```[a-z]*\n(.*?)^```", re.MULTILINE | re.DOTALL)

# Scrub checks: documentation addresses only, no real hosts or secrets.
IPV4_RE = re.compile(r"(?<![\d.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?![\d.])")
DOC_NET = "192.0.2."
HOST_RE = re.compile(
    r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|local|localdomain|lan)\b",
    re.IGNORECASE,
)
# API group / label domains that are not hosts.
NON_HOST_DOMAINS = (
    "core.openstack.org",
    "dataplane.openstack.org",
    "nova.openstack.org",
    "rbac.authorization.k8s.io",
    "app.kubernetes.io",
    "kubernetes.io",
)
# A literal value is a finding; a shell expansion such as TOKEN="$(...)" is not.
SECRET_RE = re.compile(
    r"\b(?:password|passwd|token|secret|transport_url)\s*[=:]\s*(?![\"']?\$)\S",
    re.IGNORECASE,
)
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}")
SHA_TOKEN_RE = re.compile(r"\bsha256~[A-Za-z0-9_-]{10,}")


def _docs() -> List[Dict[str, Any]]:
    with MANIFEST.open(encoding="utf-8") as handle:
        return [doc for doc in yaml.safe_load_all(handle)]


def _by_kind(kind: str) -> Dict[str, Any]:
    matches = [doc for doc in _docs() if doc["kind"] == kind]
    assert len(matches) == 1, kind
    return matches[0]


def _rules() -> List[Dict[str, Any]]:
    return _by_kind("Role")["rules"]


def _pairs() -> Set[Tuple[str, str]]:
    pairs = set()
    for rule in _rules():
        for group in rule["apiGroups"]:
            for resource in rule["resources"]:
                pairs.add((group, resource))
    return pairs


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _doc_text() -> str:
    return DOC.read_text(encoding="utf-8")


def _sections() -> List[Tuple[str, str]]:
    """Return (heading line, body) for every ## / ### section of the doc."""
    text = _doc_text()
    starts = [m.start() for m in HEADING_RE.finditer(text)]
    sections = [("", text[: starts[0]])] if starts else [("", text)]
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(text)
        body = text[start:end]
        sections.append((body.split("\n", 1)[0], body))
    return sections


def _oc_lines(body: str) -> List[str]:
    lines = []
    for block in FENCE_RE.findall(body):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("oc "):
                lines.append(line)
    return lines


def _agent_oc_lines() -> List[str]:
    lines = []
    for heading, body in _sections():
        if ADMIN_MARK not in heading:
            lines.extend(_oc_lines(body))
    return lines


def _admin_oc_lines() -> List[str]:
    lines = []
    for heading, body in _sections():
        if ADMIN_MARK in heading:
            lines.extend(_oc_lines(body))
    return lines


def _argv(line: str) -> List[str]:
    return shlex.split(line, comments=True)[1:]


# --------------------------------------------------------------------------
# Manifest structure (criterion 1)
# --------------------------------------------------------------------------


def test_manifest_has_exactly_three_documents() -> None:
    docs = _docs()
    assert len(docs) == 3
    assert sorted(doc["kind"] for doc in docs) == ["Role", "RoleBinding", "ServiceAccount"]


def test_all_documents_in_openstack_namespace() -> None:
    for doc in _docs():
        assert doc["metadata"]["namespace"] == NAMESPACE, doc["kind"]
        assert doc["metadata"]["name"] == NAME, doc["kind"]


def test_service_account() -> None:
    sa = _by_kind("ServiceAccount")
    assert sa["apiVersion"] == "v1"
    assert sa.get("automountServiceAccountToken") is False
    assert "secrets" not in sa


def test_role_is_namespaced_role() -> None:
    role = _by_kind("Role")
    assert role["apiVersion"] == RBAC_API
    assert role["kind"] == "Role"
    assert "aggregationRule" not in role
    assert not [doc for doc in _docs() if doc["kind"] == "ClusterRole"]
    assert not [doc for doc in _docs() if doc["kind"] == "ClusterRoleBinding"]


def test_role_binding_binds_role_to_service_account() -> None:
    binding = _by_kind("RoleBinding")
    assert binding["apiVersion"] == RBAC_API
    assert binding["roleRef"] == {
        "apiGroup": "rbac.authorization.k8s.io",
        "kind": "Role",
        "name": NAME,
    }
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": NAME, "namespace": NAMESPACE}]


@pytest.mark.parametrize("role", BUILTIN_ROLES)
def test_no_builtin_cluster_role(role: str) -> None:
    binding = _by_kind("RoleBinding")
    assert binding["roleRef"]["name"] != role
    assert binding["roleRef"]["kind"] != "ClusterRole"


# --------------------------------------------------------------------------
# Rules (criteria 2 and 3)
# --------------------------------------------------------------------------


def test_rules_only_get_and_list() -> None:
    rules = _rules()
    assert rules
    for rule in rules:
        assert set(rule) <= {"apiGroups", "resources", "verbs"}, rule
        assert rule["verbs"], rule
        assert set(rule["verbs"]) <= ALLOWED_VERBS, rule


def test_rules_have_no_wildcards_or_non_resource_urls() -> None:
    for rule in _rules():
        assert "nonResourceURLs" not in rule
        assert "resourceNames" not in rule
        for key in ("apiGroups", "resources", "verbs"):
            values = rule[key]
            assert isinstance(values, list), (key, rule)
            for value in values:
                assert isinstance(value, str), (key, value)
                assert "*" not in value, (key, value)


def test_rule_pairs_match_allowlist_exactly() -> None:
    assert _pairs() == ALLOWED_PAIRS


@pytest.mark.parametrize("resource", FORBIDDEN_RESOURCES)
def test_forbidden_resource_absent(resource: str) -> None:
    resources = {res for _, res in _pairs()}
    assert resource not in resources


@pytest.mark.parametrize("verb", ("watch", "create", "update", "patch", "delete", "*"))
def test_forbidden_verb_absent(verb: str) -> None:
    for rule in _rules():
        assert verb not in rule["verbs"]


def test_manifest_labelled_not_verified() -> None:
    assert "not verified in a lab" in MANIFEST.read_text(encoding="utf-8")


# --------------------------------------------------------------------------
# Document: oc commands (criterion 4)
# --------------------------------------------------------------------------


def test_doc_has_agent_and_admin_sections() -> None:
    headings = [heading for heading, _ in _sections()]
    assert AGENT_HEADING in headings
    assert len([h for h in headings if ADMIN_MARK in h]) >= 3


def test_agent_commands_exist() -> None:
    lines = _agent_oc_lines()
    assert "oc get openstackcontrolplane -n openstack -o json" in lines
    assert any(line.startswith("oc logs ") for line in lines)
    assert len(lines) >= 5


def test_agent_commands_pass_readonly_guard() -> None:
    for line in _agent_oc_lines():
        readonly.check_oc_argv(_argv(line))


def test_admin_commands_are_not_agent_commands() -> None:
    # Admin lines would be rejected by the guard; they must stay in admin
    # sections only.
    admin = _admin_oc_lines()
    assert any(line.startswith("oc apply ") for line in admin)
    assert any(line.startswith("oc create token ") for line in admin)
    assert any(line.startswith("oc get serviceaccount,role,rolebinding ") for line in admin)
    for line in admin:
        with pytest.raises(ReadOnlyViolation):
            readonly.check_oc_argv(_argv(line))
    assert "oc create token" in _admin_text()


def _admin_text() -> str:
    return "".join(body for heading, body in _sections() if ADMIN_MARK in heading)


def test_auth_can_i_only_in_admin_sections() -> None:
    for heading, body in _sections():
        if "auth can-i" in body:
            assert ADMIN_MARK in heading, heading


@pytest.mark.parametrize(
    "check", ("get secrets", "create pods/exec", "delete pods"), ids=lambda c: c
)
def test_negative_can_i_documented(check: str) -> None:
    lines = [line for line in _admin_oc_lines() if line.startswith(f"oc auth can-i {check} ")]
    assert lines, check
    for line in lines:
        assert "--as" in line
        assert line.rstrip().endswith("# no"), line


# --------------------------------------------------------------------------
# Guard <-> manifest sync: check_oc_argv reads exactly what the Role grants
# --------------------------------------------------------------------------

LOG_PAIR = ("", "pods/log")


def test_guard_kinds_match_manifest_exactly() -> None:
    assert set(readonly.OC_ALLOWED_KINDS.values()) == _pairs() - {LOG_PAIR}


@pytest.mark.parametrize("kind", sorted(readonly.OC_ALLOWED_KINDS))
def test_every_guard_kind_is_granted_by_manifest(kind: str) -> None:
    assert readonly.OC_ALLOWED_KINDS[kind] in _pairs()


@pytest.mark.parametrize("pair", sorted(ALLOWED_PAIRS - {LOG_PAIR}), ids=lambda p: p[1])
def test_every_manifest_resource_readable_through_guard(pair: Tuple[str, str]) -> None:
    group, resource = pair
    readonly.check_oc_argv(["get", resource, "-n", NAMESPACE, "-o", "json"])
    readonly.check_oc_argv(["describe", resource, "-n", NAMESPACE])
    if group:
        readonly.check_oc_argv(["get", f"{resource}.{group}", "-n", NAMESPACE])
    else:
        with pytest.raises(ReadOnlyViolation):
            readonly.check_oc_argv(["get", f"{resource}.v1"])


def test_pod_logs_only_through_logs() -> None:
    assert LOG_PAIR in _pairs()
    readonly.check_oc_argv(["logs", "nova-api-0", "-n", NAMESPACE, "-c", "nova-api"])
    readonly.check_oc_argv(["logs", "pod/nova-api-0", "-n", NAMESPACE])
    assert "log" not in readonly.OC_ALLOWED_KINDS


# "get pods/exec" is the kind/name form (a pod named "exec"), not a
# subresource read, so only top-level resources are checked here.
@pytest.mark.parametrize("resource", [r for r in FORBIDDEN_RESOURCES if "/" not in r])
def test_guard_rejects_resources_absent_from_manifest(resource: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        readonly.check_oc_argv(["get", resource, "-n", NAMESPACE])


def test_guard_rejects_auth_can_i() -> None:
    with pytest.raises(ReadOnlyViolation):
        readonly.check_oc_argv(["auth", "can-i", "get", "secrets"])


# --------------------------------------------------------------------------
# Document: credentials and agent behaviour (criterion 5)
# --------------------------------------------------------------------------

DOC_PHRASES = (
    "not verified in a lab",
    "`oc create token ... --duration`",
    "short lifetime",
    "There is no permanent token Secret",
    "`~ostack-agent/.kube/config`, mode 600",
    "owned by the `ostack-agent` user",
    "never in the repository or the deploy copy",
    "never uses `oc exec`, `oc rsh`",
    "never passes `--token` or `--kubeconfig`",
    "`ostack_agent.readonly.check_oc_argv` rejects",
    "still go through the secret redaction",
    "`Bash(kubectl:*)`, `Read(~/.kube/**)`",
    "Never use `--insecure-skip-tls-verify`",
    "`rhoso-rbac.example.yaml`",
    "Root never writes, `chown`s or `chmod`s inside the `ostack-agent` home",
    "could plant symlinks",
    "the token is read from a hidden prompt, never passed on a command line",
)


@pytest.mark.parametrize("phrase", DOC_PHRASES)
def test_doc_phrases(phrase: str) -> None:
    assert _normalized(phrase) in _normalized(_doc_text())


def test_token_command_uses_short_duration() -> None:
    lines = [line for line in _admin_text().splitlines() if "oc create token" in line]
    assert lines
    for line in lines:
        match = re.search(r"--duration[= ](\d+)h\b", line)
        assert match, line
        assert int(match.group(1)) <= 24


def _section(heading: str) -> str:
    matches = [body for head, body in _sections() if head == heading]
    assert len(matches) == 1, heading
    return matches[0]


def _code_blocks() -> List[str]:
    return FENCE_RE.findall(_doc_text())


def _setup_block() -> str:
    blocks = FENCE_RE.findall(_section(SETUP_HEADING))
    assert len(blocks) == 1
    return blocks[0]


def test_token_created_on_admin_workstation() -> None:
    token = _section(CREATE_HEADING)
    assert "On the admin workstation, not on the runtime host" in _normalized(token)
    assert FENCE_RE.findall(token) == [
        "oc create token ostack-agent-reader -n openstack --duration=8h\n"
    ]
    flat = _normalized(_doc_text())
    assert "No cluster admin login ever exists on the runtime host" in flat
    assert "root there holds no kubeconfig" in flat


def test_kubeconfig_written_only_to_agent_home() -> None:
    block = _setup_block()
    assert block.startswith(RUNUSER_PREFIX + "\n"), block.split("\n", 1)[0]
    assert block.rstrip("\n").endswith("\n'")
    assert 'cd "$HOME"' in block
    assert "umask 077" in block
    assert "chmod 700 .kube" in block
    assert 'tmp="$(mktemp .kube/config.XXXXXX)"' in block
    assert 'mv -f "$tmp" .kube/config' in block
    # The only target of a write is the agent's own ~/.kube.
    for line in block.splitlines():
        if ">" in line.replace(">&2", ""):
            assert line.rstrip().endswith('> "$tmp"'), line


def test_symlink_refused_before_any_write() -> None:
    block = _setup_block()
    check = block.index("if [ -L .kube ] || [ -L .kube/config ]; then")
    assert "exit 1" in block[check : block.index("\nfi\n", check)]
    for write in ("mkdir -p .kube", "chmod 700 .kube", "mktemp", "mv -f"):
        assert check < block.index(write), write


def test_token_not_on_a_command_line() -> None:
    block = _setup_block()
    assert 'IFS= read -rsp "Paste the token (hidden): " TOKEN' in block
    assert "set -eu" in block
    text = _doc_text()
    assert "oc login" not in text
    for code in _code_blocks():
        assert "--token" not in code
        assert "--kubeconfig" not in code
        assert "TOKEN=" not in code


@pytest.mark.parametrize("tool", ("chown", "install ", "chmod", "mkdir", "mv ", "tee", "cp "))
def test_root_does_not_write_into_agent_home(tool: str) -> None:
    # Root may run only the runuser line; every write is inside the
    # ostack-agent shell, never with an absolute ~ostack-agent path.
    setup = _setup_block()
    for code in _code_blocks():
        if code == setup:
            continue
        assert ".kube" not in code
        assert tool not in code
    body = setup.split("\n", 1)[1]
    assert "~ostack-agent" not in body
    assert "/home/ostack-agent" not in body
    assert "chown" not in setup


def test_agent_pod_output_redaction_noted() -> None:
    flat = _normalized(_doc_text())
    assert "including literal `env` values, so pod output must be redacted too" in flat


def test_readme_points_to_rbac_doc() -> None:
    text = _normalized(README.read_text(encoding="utf-8"))
    assert "## RHOSO 18 (preview)" in text
    assert "docs/rhoso-rbac.md" in text
    assert "rhoso-rbac.example.yaml" in text


# --------------------------------------------------------------------------
# Scrub (criterion 7)
# --------------------------------------------------------------------------


def _assert_scrubbed(text: str, where: str) -> None:
    for match in IPV4_RE.finditer(text):
        assert match.group(0).startswith(DOC_NET), (where, match.group(0))
    for match in HOST_RE.finditer(text):
        host = match.group(0).lower()
        # A resource.group name such as openstackcontrolplanes.core.openstack.org
        # is not a host either.
        ok = host.endswith("example.com") or any(
            host == domain or host.endswith("." + domain) for domain in NON_HOST_DOMAINS
        )
        assert ok, (where, host)
    assert not SECRET_RE.search(text), where
    assert not JWT_RE.search(text), where
    assert not SHA_TOKEN_RE.search(text), where


@pytest.mark.parametrize("path", (MANIFEST, DOC), ids=lambda p: p.name)
def test_files_are_scrubbed(path: Path) -> None:
    _assert_scrubbed(path.read_text(encoding="utf-8"), path.name)


@pytest.mark.parametrize(
    "bad",
    (
        "server: https://10.1.2.3:6443",
        "oc login https://api.ocp.acme.com:6443",
        "token: abcdef",
        'TOKEN="abcdef"',
        "eyJhbGciOiJSUzI1NiIsImtpZCI6",
        "sha256~AbCdEfGhIjKlMnOp",
    ),
)
def test_scrub_check_catches_real_values(bad: str) -> None:
    with pytest.raises(AssertionError):
        _assert_scrubbed(bad, "sample")
