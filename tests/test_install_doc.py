"""Checks for node-wrapper/INSTALL.md: TripleO sshd notes (I-10, I-12), RHOSO 18 EDPM."""

import re
from pathlib import Path

import yaml

from ostack_agent import config as config_mod
from ostack_agent.platform import rhoso, rhosp
from tests.test_skills import DOC_NETS, IPV4_RE, SECRET_RE, extract_code, validate_ostack_command

ROOT = Path(__file__).resolve().parent.parent
INSTALL = ROOT / "node-wrapper" / "INSTALL.md"
WRAPPER = "/usr/local/bin/ostack-node-wrapper"
KEY_FILE = "/etc/ssh/authorized_keys/%u"
# Any dotted name ending in a common public or internal suffix is treated as
# a real hostname unless it is a reserved example domain.
HOST_RE = re.compile(
    r"\b(?:[A-Za-z0-9-]+\.)+(?:com|net|org|io|local|lan|internal|corp|localdomain)\b",
    re.IGNORECASE,
)
EXAMPLE_HOST_RE = re.compile(r"(?:^|\.)example\.(?:com|net|org)$", re.IGNORECASE)
EDPM_HEADING = "## RHOSO 18 EDPM compute nodes"
LOG_ROW_RE = re.compile(r"^\| `([a-z0-9-]+)` \| `([a-z0-9_-]+)/[^`]+` \|$", re.MULTILINE)


def _doc() -> str:
    return INSTALL.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _section(start: str, end: str) -> str:
    doc = _doc()
    begin = doc.index(start)
    return doc[begin : doc.index(end, begin + len(start))]


def _step4() -> str:
    return _section("## 4. Enforce it in sshd", "## 5. ")


def _step8() -> str:
    return _section("## 8. Verify", EDPM_HEADING)


def _edpm() -> str:
    return _section(EDPM_HEADING, "## Protocol")


def _edpm_part(heading: str) -> str:
    edpm = _edpm()
    begin = edpm.index(heading)
    end = edpm.find("\n### ", begin + len(heading))
    return edpm[begin:] if end < 0 else edpm[begin:end]


def _yaml_blocks(text: str):
    return re.findall(r"^```yaml\n(.*?)^```", text, re.MULTILINE | re.DOTALL)


def test_tripleo_has_no_include_and_drop_in_not_read() -> None:
    step4 = _flat(_step4())
    assert "has no `Include /etc/ssh/sshd_config.d/*` line" in step4
    assert "`/etc/ssh/sshd_config.d/` is not read on TripleO nodes" in step4
    assert "grep -i '^Include' /etc/ssh/sshd_config" in step4


def test_match_block_at_end_of_sshd_config_after_backup() -> None:
    step4 = _flat(_step4())
    assert "at the end of `/etc/ssh/sshd_config`" in step4
    assert "cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.bak-ostack-" in step4
    assert step4.index("sshd_config.bak-ostack-") < step4.index("Match User ostack-ro")


def test_drop_in_only_with_include() -> None:
    step4 = _flat(_step4())
    assert "only when `sshd_config` really has an `Include` line" in step4
    assert "Where `sshd_config.d` is included, the `AcceptEnv LANG LC_*` line" in step4
    assert "On TripleO nodes that file is not read" in step4
    assert "grep -i acceptenv" in step4
    # The old wording offered the drop-in as an equal alternative.
    assert "(or a drop-in in" not in step4


def test_overcloud_deploy_may_overwrite_and_reverify() -> None:
    step4 = _flat(_step4())
    assert "`openstack overcloud deploy`" in step4
    assert "can overwrite `sshd_config`" in step4
    assert "After every deploy, update or upgrade, verify again" in step4
    assert "sshd -T -C user=ostack-ro," in step4


def test_ssh_server_options_route_with_warnings() -> None:
    step4 = _flat(_step4())
    assert "`SshServerOptions` replaces the whole default dict" in step4
    assert "Start from the template defaults" in step4
    assert "`SshServerOptionsOverrides`" in step4
    assert "not verified in a lab" in step4
    assert "needs an `overcloud deploy`" in step4
    assert "cloud owner" in step4
    assert "`sshd -t`" in step4
    assert "the `Match` key may not end up last" in step4
    assert "silently revert that global setting" in step4
    assert "is the last block in the generated `/etc/ssh/sshd_config`" in step4
    assert "with no global option after it" in step4
    assert "grep -n -A20 '^Match' /etc/ssh/sshd_config" in step4
    assert "sshd -T -C user=root,host=agent,addr=192.0.2.10" in step4
    assert "passwordauthentication|permitrootlogin|banner|x11forwarding" in step4
    assert "compare the global settings of a normal user before and after" in step4
    assert "If the `Match` block is not last" in step4
    assert "do not use this route" in step4
    assert "use the manual append instead" in step4


def test_yaml_example_parses_and_forces_wrapper() -> None:
    blocks = _yaml_blocks(_step4())
    assert len(blocks) == 1
    text = blocks[0]
    data = yaml.safe_load(text)
    params = data["parameter_defaults"]
    assert list(params) == ["SshServerOptionsOverrides"]
    match = params["SshServerOptionsOverrides"]["Match User ostack-ro"]
    assert match["ForceCommand"] == WRAPPER
    assert match["AuthorizedKeysFile"] == KEY_FILE
    assert match["AuthenticationMethods"] == "publickey"
    assert match["PermitTTY"] == "no"
    lowered = text.lower()
    assert "permituserenvironment" not in lowered
    assert "acceptenv" not in lowered
    assert not IPV4_RE.search(text)


def test_banner_on_stderr_note_in_step8() -> None:
    step8 = _flat(_step8())
    assert "`/etc/issue` banner" in step8
    assert "on stderr, not stdout" in step8
    assert "`2>/dev/null`" in step8
    assert "parses stdout only" in step8
    assert "exit 255" in step8
    assert "Do not turn the banner off" in step8


def test_install_doc_is_scrubbed() -> None:
    doc = _doc()
    for match in IPV4_RE.finditer(doc):
        assert match.group(0).startswith(DOC_NETS), match.group(0)
    assert not SECRET_RE.search(doc)
    for match in HOST_RE.finditer(doc):
        assert EXAMPLE_HOST_RE.search(match.group(0)), match.group(0)


def test_scrub_check_catches_real_values() -> None:
    assert IPV4_RE.search("addr=10.0.0.5")
    assert not "10.0.0.5".startswith(DOC_NETS)
    host = HOST_RE.search("ssh ostack-ro@ctl0.prod.acme.com")
    assert host and not EXAMPLE_HOST_RE.search(host.group(0))
    ok = HOST_RE.search("node.example.com")
    assert ok and EXAMPLE_HOST_RE.search(ok.group(0))


# RHOSO 18 EDPM compute nodes


def test_title_and_intro_name_both_platforms() -> None:
    doc = _doc()
    title = doc.splitlines()[0]
    assert "RHOSP 17.1" in title
    assert "RHOSO 18 EDPM" in title
    intro = _flat(doc[: doc.index("## 1. ")])
    assert "RHOSP 17.1" in intro
    assert "EDPM data plane compute nodes" in intro
    assert "(#rhoso-18-edpm-compute-nodes)" in intro
    assert doc.count(EDPM_HEADING + "\n") == 1
    assert _flat(_edpm()).startswith(EDPM_HEADING + " **Not verified in a lab.**")


def test_edpm_role_matches_code_and_scope() -> None:
    text = _flat(_edpm_part("### Which nodes"))
    assert f"the role `{rhoso.EDPM_ROLE}` (case-sensitive" in text
    assert (
        "only to EDPM compute hosts that already have this wrapper as "
        "`ForceCommand` for `ostack-ro`" in text
    )
    assert "Never give it to an OpenShift node or a control plane node" in text
    assert "only through read-only `oc` calls, never over ssh" in text


def test_edpm_config_example_loads() -> None:
    blocks = _yaml_blocks(_edpm())
    assert len(blocks) == 1
    data = yaml.safe_load(blocks[0])
    cfg = config_mod.parse_config(data, "INSTALL.md")
    assert cfg.platform == "rhoso"
    assert cfg.ssh_user == "ostack-ro"
    assert cfg.nodes
    for node in cfg.nodes:
        assert node.roles == (rhoso.EDPM_ROLE,)
        assert node.address.startswith("192.0.2."), node.address


def test_edpm_services_match_code() -> None:
    part = _edpm()
    begin = part.index("Log services that `ostack` reads on EDPM nodes:")
    block = part[begin:].split("\n\n")[1]
    services = re.findall(r"^- `([a-z0-9-]+)`$", block, re.MULTILINE)
    assert len(services) == len(block.splitlines())
    assert tuple(services) == rhoso.EDPM_LOG_SERVICES
    for service in services:
        assert service in rhosp.SERVICES


def test_edpm_steps_listed() -> None:
    steps = _flat(_edpm_part("### Steps that apply on EDPM nodes"))
    for number in range(1, 6):
        assert f" {number}. " in steps, number
    assert "exactly as in step 1" in steps
    assert "exactly as in step 2" in steps
    assert "do not reuse `cloud-admin`" in steps
    assert '`restrict` and `from="<agent address>"`' in steps
    assert "`Match User ostack-ro` block from step 4" in steps
    assert "grep -i '^Include' /etc/ssh/sshd_config" in steps
    assert "only when this prints an `Include` line" in steps
    assert "comes before any other `Match` block" in steps
    assert "sshd -T -C user=ostack-ro,host=agent,addr=192.0.2.10" in steps


def test_edpm_acl_only_for_service_log_dirs() -> None:
    # Directories of the EDPM services, taken from the protocol log table.
    table = dict(LOG_ROW_RE.findall(_section("## Protocol", "Exit codes:")))
    dirs = {table[s] for s in rhoso.EDPM_LOG_SERVICES}
    assert dirs == {"nova"}
    commands, _, _ = extract_code(_edpm())
    setfacl = [line.strip() for line in commands if line.strip().startswith("setfacl")]
    assert len(setfacl) == 3
    targets = {line.split()[-1] for line in setfacl}
    assert targets == {"/var/log/containers"} | {f"/var/log/containers/{d}" for d in dirs}
    assert "for d in" not in _edpm()


def test_edpm_no_sudoers() -> None:
    edpm = _edpm()
    text = _flat(edpm)
    assert "do not install the sudoers file from step 6 on EDPM nodes" in text
    assert "skip step 7" in text
    assert (
        "`ostack cp-health` reads the status of the control plane and data plane "
        "custom resources through `oc`" in text
    )
    assert "sudo -l -U ostack-ro" in text
    commands, _, inline = extract_code(edpm)
    for line in commands + inline:
        assert "sudoers" not in line, line
        assert "visudo" not in line, line
    assert "/etc/sudoers.d/ostack-ro" not in edpm


def test_edpm_deployment_may_undo_setup() -> None:
    text = _flat(_edpm_part("### Data plane deployments may undo the setup"))
    assert "managed by edpm-ansible" in text
    assert "The next `OpenStackDataPlaneDeployment` can overwrite or remove" in text
    assert "After every `OpenStackDataPlaneDeployment`, verify again" in text
    assert "sshd -T -C user=ostack-ro,host=agent,addr=192.0.2.10" in text
    assert "owned by the cloud owner; it is not verified" in text
    assert "does not name any variable" in text


def test_edpm_no_cloud_admin_or_oc_node_access() -> None:
    text = _flat(_edpm())
    assert "never uses the `cloud-admin` user or its ssh key" in text
    assert "never uses `oc debug node`, `oc rsh` or `oc exec`" in text
    commands, _, _ = extract_code(_edpm())
    for line in commands:
        assert not line.strip().startswith("oc "), line
        assert "cloud-admin" not in line, line


def test_edpm_verify_commands() -> None:
    part = _edpm_part("### Verify on EDPM nodes")
    text = _flat(part)
    assert "`/var/log/containers/nova/nova-compute.log` is not verified in a lab" in text
    assert "as root on the node" in text
    commands, _, _ = extract_code(part)
    lines = [line.strip() for line in commands]
    assert "ls -l /var/log/containers/nova/nova-compute.log" in lines
    ssh = [line for line in lines if line.startswith("ssh ")]
    wanted = ("version", "tail nova-compute 20", "check uptime", "'cat /etc/passwd'")
    for request, line in zip(wanted, ssh):
        assert line.startswith(f"ssh -i <key> ostack-ro@<edpm-node> {request}"), line
    assert len(ssh) == len(wanted)
    assert "must be rejected (exit 2)" in ssh[-1]
    ostack = [line for line in lines if line.split()[:1] == ["ostack"]]
    assert ostack == ["ostack node <edpm-node> uptime", "ostack logs nova-compute --since 1h"]


def test_edpm_ostack_commands_are_valid() -> None:
    commands, _, inline = extract_code(_edpm())
    found = [line.strip() for line in commands if line.split()[:1] == ["ostack"]]
    found += [span for span in inline if span.split()[:1] == ["ostack"] and span != "ostack"]
    assert found
    for command in found:
        assert validate_ostack_command(command) is None, command


def test_readme_points_to_edpm_install_section() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index("### `ostack node` on RHOSO (EDPM)")
    section = _flat(readme[start : readme.index("\n### ", start + 1)])
    assert "node-wrapper/INSTALL.md#rhoso-18-edpm-compute-nodes" in section
    assert f"only `{rhoso.EDPM_ROLE}` (lower case) marks an EDPM node" in section
    assert "case-sensitive" in section
    assert "EDPM-specific details follow later" not in readme
