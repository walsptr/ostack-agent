"""Checks for node-wrapper/INSTALL.md: TripleO sshd notes (I-10, I-12), RHOSO 18 EDPM."""

import json
import re
from pathlib import Path

import yaml

from ostack_agent import config as config_mod
from ostack_agent.platform import rhoso, rhosp
from tests.test_install_playbook import ANSIBLE_CMD_RE, REREAD_MSG, _agent_files
from tests.test_install_playbook import _vars as install_vars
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
    recursive = [line for line in setfacl if line.startswith("setfacl -R")]
    assert len(recursive) == 2
    for line in recursive:
        assert line.split()[:3] == ["setfacl", "-R", "-P"], line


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


# Install with Ansible (M4.6 part 5)

ANSIBLE_HEADING = "## Install with Ansible (recommended)"
MANUAL_HEADING = "## Manual steps (reference)"
PLAYBOOKS = {
    "node-wrapper/install.yml": "install",
    "node-wrapper/uninstall.yml": "uninstall",
}
INVENTORY = "~/overcloud-deploy/<stack>/tripleo-ansible-inventory.yaml"
OPTIONAL_INSTALL_VARS = {
    "ostack_skip_ssh_verify",
    "ostack_controller_group",
    "ostack_agent_pubkey_file",
}
E_KV_RE = re.compile(r"-e ([a-z_]+)=")
E_JSON_RE = re.compile(r"""-e '\{"([a-z_]+)": [^}]*\}'""")
REQUIRED_RE = re.compile(r"^#\s+-e ([a-z_]+)=")


def _ansible() -> str:
    return _section(ANSIBLE_HEADING, MANUAL_HEADING)


def _ansible_part(heading: str) -> str:
    text = _ansible()
    begin = text.index(heading)
    end = text.find("\n### ", begin + len(heading))
    return text[begin:] if end < 0 else text[begin:end]


def _required_inputs(playbook: str) -> set:
    """Names listed under "Required inputs" in the playbook header comment."""
    lines = (ROOT / playbook).read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("# Required inputs"))
    names = []
    for line in lines[start + 1 :]:
        match = REQUIRED_RE.match(line)
        if not match:
            break
        names.append(match.group(1))
    assert names, playbook
    return set(names)


def _e_vars(text: str) -> set:
    return set(E_KV_RE.findall(text)) | set(E_JSON_RE.findall(text))


def _playbook_commands() -> list:
    """(playbook, joined command) for every ansible-playbook line in sh blocks."""
    blocks = re.findall(r"^```sh\n(.*?)^```", _ansible(), re.MULTILINE | re.DOTALL)
    commands = []
    for block in blocks:
        joined = re.sub(r"\\\n\s*", "", block)
        for line in joined.splitlines():
            words = line.split()
            if words[:1] != ["ansible-playbook"]:
                continue
            books = [w for w in words if w in PLAYBOOKS]
            assert len(books) == 1, line
            commands.append((books[0], line))
    return commands


def test_ansible_section_before_manual_steps() -> None:
    doc = _doc()
    assert doc.count(ANSIBLE_HEADING + "\n") == 1
    assert doc.count(MANUAL_HEADING + "\n") == 1
    assert doc.index(ANSIBLE_HEADING) < doc.index(MANUAL_HEADING) < doc.index("## 1. ")
    intro = _flat(doc[: doc.index(ANSIBLE_HEADING)])
    assert "(#install-with-ansible-recommended)" in intro
    # The manual steps stay as the reference.
    for number in range(1, 9):
        assert f"\n## {number}. " in doc, number


def test_playbook_paths_exist() -> None:
    text = _ansible()
    for path in PLAYBOOKS:
        assert (ROOT / path).is_file(), path
        assert f"`{path}`" in text, path
    assert "`node-wrapper/install-vars.yml`" in text
    assert (ROOT / "node-wrapper" / "install-vars.yml").is_file()


def test_commands_match_required_inputs_both_ways() -> None:
    commands = _playbook_commands()
    optional = {"install": OPTIONAL_INSTALL_VARS, "uninstall": set()}
    seen = set()
    for playbook, line in commands:
        kind = PLAYBOOKS[playbook]
        required = _required_inputs(playbook)
        names = _e_vars(line)
        # Every required input of the header is in each command ...
        assert required <= names, line
        # ... and every -e name is a required (or documented optional) input.
        assert names - required <= optional[kind], line
        assert line.startswith(f"ansible-playbook -i {INVENTORY} {playbook} "), line
        if names == required:
            seen.add(kind)
    # Each playbook has a command with exactly its required inputs.
    assert seen == {"install", "uninstall"}
    uninstall = [line for book, line in commands if PLAYBOOKS[book] == "uninstall"]
    assert uninstall
    for line in uninstall:
        assert "pubkey" not in line, line


def test_check_run_comes_before_real_run() -> None:
    for playbook in PLAYBOOKS:
        lines = [line for book, line in _playbook_commands() if book == playbook]
        assert lines[0].endswith(" --check"), playbook
        assert any(not line.endswith(" --check") for line in lines[1:]), playbook


def test_example_values_are_placeholders() -> None:
    for _, line in _playbook_commands():
        for addr in re.findall(r"ostack_agent_addr=(\S+)", line):
            assert addr.startswith("192.0.2."), line
        for path in re.findall(r"ostack_agent_pubkey_file=(\S+)", line):
            assert path.startswith("/"), line
            assert path.endswith(".pub"), line


def test_documented_variable_names_exist() -> None:
    known = set(install_vars())
    for playbook in PLAYBOOKS:
        known |= _required_inputs(playbook)
    named = set(re.findall(r"\bostack_[a-z_]+\b", _ansible()))
    assert OPTIONAL_INSTALL_VARS <= named
    for name in named:
        assert name in known, name
    assert OPTIONAL_INSTALL_VARS <= known


def test_inputs_are_explained() -> None:
    text = _flat(_ansible_part("### Inputs"))
    assert "absolute path" in text
    assert "exactly one line `ssh-ed25519 <key> [comment]`, without key options" in text
    assert "IPv4 address of the agent host" in text
    assert '`from="..."`' in text
    assert "exists and is not empty" in text
    for group in ("`Controller`", "`Compute`", "`ControllerSriov`", "EDPM"):
        assert group in text, group
    assert """-e '{"ostack_skip_ssh_verify": true}'""" in text
    assert "JSON boolean" in text
    assert "-e ostack_controller_group=ControllerSriov" in text


def test_recommended_order() -> None:
    text = _flat(_ansible_part("### Install"))
    assert "`--check` first" in text
    assert "the ACL tasks" in text
    assert "ssh `version`" in text
    assert "do not exist yet" in text
    assert "`serial: 1`" in text
    assert "must report 0 changed" in text
    assert "as `stack`" in text


def test_prerequisites_and_limits() -> None:
    text = _flat(_ansible_part("### Prerequisites and limits"))
    # (a) re-run after deploy, old block not moved automatically.
    assert "Run `install.yml` again after every `openstack overcloud deploy`" in text
    assert "update or upgrade" in text
    assert "is not moved automatically" in text
    assert "by hand as in step 4" in text
    # (b) sudoers only on the controller group.
    assert "only on hosts of the controller group" in text
    assert "`cp containers` and `cp pacemaker` answer `check failed`" in text
    # (c) ssh check on localhost as ostack-agent.
    assert "as the `ostack-agent` user" in text
    assert "`become` goes from `stack` to root only" in text
    assert "`/usr/sbin/runuser -u ostack-agent -- /usr/bin/env -i" in text
    assert "`(root) NOPASSWD: ALL`, is enough" in text
    assert "`acl` package" not in text and "pipelining" not in text
    assert "not verified in a lab" in text
    assert """`-e '{"ostack_skip_ssh_verify": true}'`""" in text
    assert "`ssh ostack-ro@<node> version` by hand as `ostack-agent`" in text
    assert "`known_hosts` of `ostack-agent`" in text
    assert "`StrictHostKeyChecking=yes`" in text
    # (d) backups.
    assert "`/etc/ssh/sshd_config.<pid>.<timestamp>~`" in text
    assert "Remove old ones by hand" in text
    # (e) restore and manual recovery.
    assert "restores the backup, reloads sshd and stops" in text
    assert "interrupted" in text
    assert "`sshd -t`" in text
    assert "`systemctl reload sshd`" in text
    assert "`sshd -T -C user=root,host=agent,addr=192.0.2.10`" in text
    # (f) uninstall limits.
    assert "removes the key file before anything else" in text
    assert "SSSD/LDAP" in text
    assert "`userdel` fails" in text
    assert "running processes" in text
    assert "(no `force`)" in text
    assert "numeric uid" in text


def test_old_manual_comment_line_is_documented() -> None:
    # M5.1 R3-5: adoption and uninstall remove the old comment line above the block.
    comment = "`# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)`"
    adopt = _flat(_ansible_part("### Nodes where the Match block was added by hand"))
    assert f"exactly the old comment line {comment}" in adopt
    assert "removed in the same write" in adopt
    remove = _flat(_ansible_part("### Remove"))
    assert f"exactly the old comment line {comment}" in remove
    assert "Remove the old manual comment line above the Match block" in remove
    assert "does not remove that line; `uninstall.yml` does" in remove


def test_sshd_config_change_during_the_play_is_documented() -> None:
    # M5.1 R3-4 follow-up a: both writes from the first read stop on a change.
    adopt = _flat(_ansible_part("### Nodes where the Match block was added by hand"))
    assert (
        "The adoption (`install.yml`) and the removal of the old comment line "
        "(`uninstall.yml`) stop on that node without changing `sshd_config` (no "
        "write, no backup, no reload) when `sshd_config` was changed by someone else "
        "during the play" in adopt
    )
    assert "run the playbook again." in adopt
    quoted = '("sshd_config changed since the start of the play")'
    assert quoted in adopt
    assert REREAD_MSG.startswith(quoted[2:-2])


def test_ansible_edpm_subsection() -> None:
    text = _flat(_ansible_part("### With Ansible on RHOSO 18 EDPM nodes"))
    assert text.startswith("### With Ansible on RHOSO 18 EDPM nodes **Not verified in a lab.**")
    assert "same `install.yml` and `uninstall.yml`" in text
    assert "data plane inventory" in text
    assert "the group of EDPM compute nodes" in text
    assert "never uses the `cloud-admin` user or its ssh key" in text
    assert "(#rhoso-18-edpm-compute-nodes)" in text
    commands, _, _ = extract_code(_ansible())
    for line in commands:
        assert "cloud-admin" not in line, line


def test_agent_never_runs_the_playbooks() -> None:
    text = _flat(_ansible())
    assert "Only the operator runs them" in text
    assert "The agent never runs these playbooks" in text
    assert "denies `ansible` and `ansible-playbook`" in text
    settings = json.loads((ROOT / "runtime" / "claude-settings.json").read_text("utf-8"))
    deny = settings["permissions"]["deny"]
    assert "Bash(ansible:*)" in deny
    assert "Bash(ansible-playbook:*)" in deny
    # Same file set as test_install_playbook.py (src/ostack_agent, .claude/skills).
    files = _agent_files()
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert "ansible-playbook" not in text, path
        assert not ANSIBLE_CMD_RE.search(text), path


def test_ansible_section_is_scrubbed() -> None:
    text = _ansible()
    for match in IPV4_RE.finditer(text):
        assert match.group(0).startswith("192.0.2."), match.group(0)
    assert not SECRET_RE.search(text)
    assert not HOST_RE.search(text)
    assert "ssh-ed25519 AAAA" not in text


def test_readme_points_to_ansible_section() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    start = readme.index("### 5. ssh access to the nodes")
    section = _flat(readme[start : readme.index("\n### ", start + 1)])
    assert "node-wrapper/INSTALL.md#install-with-ansible-recommended" in section
    assert "never the agent" in section


INVENTORY_CMD_RE = re.compile(r"`(ansible-inventory [^`]*)`")
NON_UTF8_NOTE = (
    "A log path whose name is not valid UTF-8 (or that getfacl prints with an escape"
    " the filter does not know) is skipped by the filter"
)


def test_tripleo_compute_group_names() -> None:
    # M5.1 R3-15: TripleO role groups differ between clouds.
    inputs = _flat(_ansible_part("### Inputs"))
    assert "`ComputeInstanceHA`" in inputs
    assert "Any role group that exists and is not empty works" in inputs
    install = _flat(_ansible_part("### Install"))
    assert "Repeat with `-e ostack_target_group=Compute`" in install
    assert "`-e ostack_target_group=ComputeInstanceHA`" in install


def test_inventory_group_listing_is_read_only() -> None:
    commands = INVENTORY_CMD_RE.findall(_flat(_ansible_part("### Inputs")))
    assert commands
    for command in commands:
        words = command.split()
        assert words[:3] == ["ansible-inventory", "-i", INVENTORY], command
        options = [w for w in words[3:] if w.startswith("-")]
        assert options, command
        assert set(options) <= {"--graph", "--list"}, command
        # No --output file and no shell redirection ("<stack>" is the placeholder).
        assert "--output" not in command, command
        assert not any(w.startswith((">", "|")) or w.endswith(">") for w in words[3:]), command
    # Never in a sh block (only the playbook commands are run blocks).
    blocks = re.findall(r"^```sh\n(.*?)^```", _ansible(), re.MULTILINE | re.DOTALL)
    for block in blocks:
        assert not re.search(r"^\s*ansible-inventory\b", block, re.MULTILINE), block


def test_non_utf8_log_names_are_documented() -> None:
    install = _flat(_ansible_part("### Install"))
    assert NON_UTF8_NOTE + " and gets no ACL entry" in install
    assert "`getfacl --absolute-names --physical /var/log/containers/<service>/<file>`" in install
    assert "`setfacl --physical -m u:ostack-ro:rX -- <path>`" in install
    assert "on a directory also `setfacl --physical -d -m u:ostack-ro:rX -- <path>`" in install
    remove = _flat(_ansible_part("### Remove"))
    assert NON_UTF8_NOTE + " and keeps its ACL entry of `ostack-ro`" in remove
    assert "`getfacl --absolute-names --physical --recursive --skip-base" in remove
    assert "`setfacl --physical -x u:ostack-ro -- <path>`" in remove
    assert "on a directory also `setfacl --physical -x d:u:ostack-ro -- <path>`" in remove
    # The user is deleted after the ACL step: by hand before uninstall.yml, or by uid.
    assert "deletes the `ostack-ro` user after the ACL step" in remove
    assert "**before** running `uninstall.yml`" in remove
    assert "`id -u ostack-ro`" in remove
    assert "`u:<uid>` and `d:u:<uid>`" in remove
    assert "`setfacl -x u:ostack-ro`" not in remove


def test_pubkey_file_is_optional_with_the_setup_script_default() -> None:
    text = _flat(_ansible_part("### Inputs"))
    optional = text.split("Optional inputs of `install.yml`:", 1)[1]
    assert "`-e ostack_agent_pubkey_file=<path>`" in optional
    assert "the default is `/var/lib/ostack-agent/ostack-ro.pub`" in optional
    assert "`runtime/setup-runtime-user.sh`" in optional
    assert "`-e` always wins over the default" in optional
    assert install_vars()["ostack_agent_pubkey_file"] == "/var/lib/ostack-agent/ostack-ro.pub"
    # The main install commands rely on the default.
    install = [line for book, line in _playbook_commands() if PLAYBOOKS[book] == "install"]
    assert sum("ostack_agent_pubkey_file" not in line for line in install) >= 2
    assert any("ostack_agent_pubkey_file" in line for line in install)
