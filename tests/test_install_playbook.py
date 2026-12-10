"""Checks for the node wrapper Ansible installer (M4.6 parts 1, 2a, 2b, 3a, 3b).

``node-wrapper/install-vars.yml`` must hold exactly the values of the manual
steps in ``node-wrapper/INSTALL.md`` and the log map of the wrapper, and
``node-wrapper/install.yml`` must validate its inputs before any other task
(the target group in a first play on localhost), then install the wrapper,
the read-only user, its key file, the log ACLs, (controllers only) the
sudoers file and the sshd Match block exactly as INSTALL.md does, and last
check the wrapper ``version`` over ssh as the agent user. The only command
tasks run the read-only ``/usr/sbin/sshd -T``, ``/usr/bin/ssh ... version``
and ``/usr/bin/getfacl`` with a fixed argv, and ``/usr/bin/setfacl
--physical -m`` on batches of log paths (M5.1 R3-7b). The agent itself never
runs ansible.
"""

import base64
import functools
import ipaddress
import json
import os
import pwd
import re
import shutil
import subprocess  # nosec B404 - fixed argv, test only
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from ostack_agent.platform import rhosp

ROOT = Path(__file__).resolve().parent.parent
NODE_WRAPPER = ROOT / "node-wrapper"
VARS_FILE = NODE_WRAPPER / "install-vars.yml"
PLAYBOOK = NODE_WRAPPER / "install.yml"
INSTALL = NODE_WRAPPER / "INSTALL.md"
WRAPPER = NODE_WRAPPER / "ostack-node-wrapper.sh"
REQUIRED_INPUTS = ("ostack_agent_addr", "ostack_target_group")
# Optional input with a default in install-vars.yml: the root-owned copy that
# runtime/setup-runtime-user.sh writes (PUB_FILE there).
PUBKEY_FILE_DEFAULT = "/var/lib/ostack-agent/ostack-ro.pub"
FORBIDDEN_MODULES = ("shell", "command", "raw", "script")
# ansible.builtin.command is allowed only for the read-only "sshd -T" checks,
# the one ssh "version" check from the agent host and the three log ACL
# command tasks (getfacl, setfacl -m in batches; see _is_acl_command).
SSHD_T_MODULE = "ansible.builtin.command"
SSHD_BIN = "/usr/sbin/sshd"
SSH_BIN = "/usr/bin/ssh"
# The only module outside ansible.builtin, used by the log ACL tasks only.
ACL_MODULE = "ansible.posix.acl"
VALIDATION_MODULES = ("ansible.builtin.assert", "ansible.builtin.fail", "ansible.builtin.set_fact")
TASK_KEYWORDS = frozenset(
    (
        "name",
        "run_once",
        "delegate_to",
        "become",
        "become_user",
        "no_log",
        "when",
        "tags",
        "register",
        "changed_when",
        "failed_when",
        "check_mode",
        "vars",
        "notify",
        "loop",
        "loop_control",
        "environment",
    )
)
# kolla-ansible is a product name, not an ansible command.
ANSIBLE_CMD_RE = re.compile(r"(?<![\w-])ansible(?:-[a-z]+)?(?![\w-])")


class _VarsLoader(yaml.SafeLoader):
    """SafeLoader that also accepts Ansible's ``!unsafe`` tag on scalars."""


_VarsLoader.add_constructor("!unsafe", lambda loader, node: loader.construct_scalar(node))


def _vars() -> Dict[str, Any]:
    loader = _VarsLoader(VARS_FILE.read_text(encoding="utf-8"))
    try:
        data = loader.get_single_data()
    finally:
        loader.dispose()
    assert isinstance(data, dict)
    return data


def _plays() -> List[Dict[str, Any]]:
    data = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def _check_play() -> Dict[str, Any]:
    """Play 1: input checks on localhost."""
    return _plays()[0]


def _node_play() -> Dict[str, Any]:
    """Play 2: the install on the target group."""
    return _plays()[1]


def _tasks() -> List[Dict[str, Any]]:
    return _node_play()["tasks"]


def _all_tasks() -> List[Dict[str, Any]]:
    return [task for play in _plays() for task in play["tasks"]]


def _module(task: Dict[str, Any]) -> str:
    modules = [key for key in task if key not in TASK_KEYWORDS]
    assert len(modules) == 1, task
    return modules[0]


def _doc_section(start: str, end: str) -> str:
    doc = INSTALL.read_text(encoding="utf-8")
    begin = doc.index(start)
    return doc[begin : doc.index(end, begin + len(start))]


def _text_blocks(text: str) -> List[str]:
    return re.findall(r"^```text\n(.*?)^```", text, re.MULTILINE | re.DOTALL)


def _fake_key(seed: int = 1) -> str:
    blob = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(
        (seed + i) % 256 for i in range(32)
    )
    return "ssh-ed25519 " + base64.b64encode(blob).decode("ascii")


def _key_ok(content: str) -> bool:
    # Same as install.yml: one trailing newline is dropped, then full match.
    if content.endswith("\n"):
        content = content[:-1]
    return re.fullmatch(_vars()["ostack_pubkey_regex"], content) is not None


# --- 1. install-vars.yml matches INSTALL.md and the wrapper -----------------


def test_wrapper_and_user_values() -> None:
    v = _vars()
    step1 = _doc_section("## 1. Install the wrapper", "## 2. ")
    assert (
        f"install -o {v['ostack_wrapper_owner']} -g {v['ostack_wrapper_group']} "
        f"-m {v['ostack_wrapper_mode']} {v['ostack_wrapper_src']} {v['ostack_wrapper_path']}"
    ) in step1
    step2 = " ".join(_doc_section("## 2. Create the read-only user", "## 3. ").split())
    assert (
        f"useradd --system --create-home --home-dir {v['ostack_ro_home']} "
        f'--shell {v["ostack_ro_shell"]} \\ --comment "{v["ostack_ro_comment"]}" '
        f"{v['ostack_ro_user']}"
    ) in step2
    owner = f"{v['ostack_ro_home_owner']}:{v['ostack_ro_home_group']}"
    assert f"chown {owner} {v['ostack_ro_home']}" in step2
    assert f"chmod {v['ostack_ro_home_mode']} {v['ostack_ro_home']}" in step2


def test_key_file_and_options() -> None:
    v = _vars()
    step3 = _doc_section("## 3. Install the SSH key", "## 4. ")
    (line,) = [b for b in _text_blocks(step3)]
    options, _, rest = line.strip().partition(" ")
    assert rest.startswith("ssh-ed25519 ")
    assert options == v["ostack_key_options_template"].replace("{addr}", "192.0.2.10")
    assert v["ostack_key_options_template"].count("{addr}") == 1
    assert (
        f"install -d -o {v['ostack_keys_dir_owner']} -g {v['ostack_keys_dir_group']} "
        f"-m {v['ostack_keys_dir_mode']} {v['ostack_keys_dir']}"
    ) in step3
    assert (
        f"install -o {v['ostack_key_file_owner']} -g {v['ostack_key_file_group']} "
        f"-m {v['ostack_key_file_mode']} authorized_keys {v['ostack_key_file']}"
    ) in step3
    assert v["ostack_key_file"] == f"{v['ostack_keys_dir']}/{v['ostack_ro_user']}"


def test_sshd_match_lines() -> None:
    step4 = _doc_section("## 4. Enforce it in sshd", "## 5. ")
    blocks = [b for b in _text_blocks(step4) if b.startswith("Match ")]
    assert len(blocks) == 1
    expected = blocks[0].rstrip("\n").split("\n")
    lines = _vars()["ostack_sshd_match_lines"]
    assert len(lines) == 12
    assert lines == expected


def test_log_acl_dirs_match_doc_and_wrapper() -> None:
    v = _vars()
    step5 = _doc_section("## 5. Grant read access", "## 6. ")
    loop = re.search(r"^for d in ([a-z ]+); do$", step5, re.MULTILINE)
    assert loop is not None
    assert v["ostack_log_dirs"] == loop.group(1).split()
    assert f"setfacl -m u:{v['ostack_ro_user']}:x {v['ostack_log_root']}" in step5
    wrapper = WRAPPER.read_text(encoding="utf-8")
    assert f"readonly LOG_ROOT={v['ostack_log_root']}\n" in wrapper
    wrapper_dirs = set(re.findall(r'echo "\$LOG_ROOT/([a-z]+)/', wrapper))
    # Every directory the wrapper serves has an ACL, and no ACL is granted on
    # a directory the wrapper does not serve.
    assert wrapper_dirs == set(v["ostack_log_dirs"])
    assert len(v["ostack_log_dirs"]) == len(set(v["ostack_log_dirs"]))
    assert "ACL not installed yet" not in " ".join(step5.split())


def test_manual_log_acl_loop_is_physical_and_guarded() -> None:
    step5 = _doc_section("## 5. Grant read access", "## 6. ")
    block = step5.split("```sh\n", 1)[1].split("```", 1)[0]
    lines = [line.strip() for line in block.splitlines()]
    loop = lines[lines.index(next(x for x in lines if x.startswith("for d in "))) :]
    assert loop[1] == 'p="/var/log/containers/$d"'
    # The guard comes before any setfacl: a missing directory (libvirt/ and
    # openvswitch/ on a controller) or a symlink is skipped without error.
    assert loop[2] == '[ -d "$p" ] && [ ! -L "$p" ] || continue'
    recursive = [line for line in lines if line.startswith("setfacl -R")]
    assert len(recursive) == 2
    for line in recursive:
        assert line.split()[:3] == ["setfacl", "-R", "-P"], line
        assert line.endswith(' "$p"'), line
    assert [line for line in lines if line.startswith("setfacl")] == [
        "setfacl -m u:ostack-ro:x /var/log/containers"
    ] + recursive
    flat = " ".join(step5.split())
    assert "so skip it there" not in flat
    assert "The guard line skips a directory that is missing" in flat
    assert "`-P` (`--physical`) makes the recursive `setfacl` never follow a symlink" in flat


def test_sudoers_rules_match_heredoc() -> None:
    v = _vars()
    step6 = _doc_section("## 6. Control plane status", "## 7. ")
    heredoc = re.search(r"<<'SUDOERS'\n(.*?)\nSUDOERS\n", step6, re.DOTALL)
    assert heredoc is not None
    assert v["ostack_sudoers_rules"] == heredoc.group(1).split("\n")
    assert len(v["ostack_sudoers_rules"]) == 2
    assert f"cat > {v['ostack_sudoers_file']} <<'SUDOERS'" in step6
    assert f"chmod {v['ostack_sudoers_mode']} {v['ostack_sudoers_file']}" in step6
    owner = f"{v['ostack_sudoers_owner']}:{v['ostack_sudoers_group']}"
    assert f"chown {owner} {v['ostack_sudoers_file']}" in step6


def test_templated_values_are_unsafe() -> None:
    # Ansible would template "{{" in vars; such values must carry !unsafe.
    for line in VARS_FILE.read_text(encoding="utf-8").splitlines():
        if "{{" in line and not line.lstrip().startswith("#"):
            assert "!unsafe" in line, line


# --- 2. public key validation ------------------------------------------------


@pytest.mark.parametrize(
    "content",
    (
        _fake_key(),
        _fake_key() + "\n",
        _fake_key(7) + " ostack-agent",
        _fake_key(9) + " ostack-agent@agent.example.com\n",
    ),
)
def test_pubkey_accepted(content: str) -> None:
    assert _key_ok(content)


@pytest.mark.parametrize(
    "content",
    (
        "ssh-rsa " + base64.b64encode(b"\x00\x00\x00\x07ssh-rsa" + b"\x01" * 40).decode(),
        "ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTY= x",
        f'restrict,command="/bin/sh" {_fake_key()}',
        f'from="x" {_fake_key()}',
        f"{_fake_key()}\n{_fake_key(2)}",
        f"{_fake_key()}\n{_fake_key(2)}\n",
        _fake_key() + "\r\n",
        _fake_key() + " a\rb",
        _fake_key() + " a\nb",
        _fake_key() + "\n\n",
        "",
        "\n",
        " " + _fake_key(),
        _fake_key() + " ",
        _fake_key()[:-1] + "!",
        _fake_key()[:-4] + "a-b_",
        _fake_key() + "AAAA",
        "ssh-ed25519 AAAA",
    ),
)
def test_pubkey_rejected(content: str) -> None:
    assert not _key_ok(content)


# --- 3. agent address validation --------------------------------------------

IPV4_SAMPLES = (
    "192.0.2.10",
    "192.0.2.0",
    "192.0.2.255",
    "192.0.2.9",
    "192.0.2.199",
    "192.0.2.256",
    "192.0.2.300",
    "192.0.2",
    "192.0.2.1.5",
    "192.0.02.1",
    "1.2.3.-4",
)


@pytest.mark.parametrize("sample", IPV4_SAMPLES)
def test_addr_regex_agrees_with_ipaddress(sample: str) -> None:
    try:
        expected = ipaddress.ip_address(sample).version == 4
    except ValueError:
        expected = False
    assert (re.fullmatch(_vars()["ostack_agent_addr_regex"], sample) is not None) is expected


@pytest.mark.parametrize(
    "value",
    (
        "agent.example.com",
        "agent",
        "192.0.2.0/24",
        "192.0.2.*",
        "192.0.2.?",
        "192.0.2.10,192.0.2.11",
        '192.0.2.10"',
        "192.0.2.10 ",
        " 192.0.2.10",
        "192.0.2.10\n",
        "192.0.2.999",
        "",
        "2001:db8::1",
    ),
)
def test_addr_rejected(value: str) -> None:
    assert re.fullmatch(_vars()["ostack_agent_addr_regex"], value) is None


# --- 4. target group validation ---------------------------------------------


@pytest.mark.parametrize("value", ("Controller", "Compute", "overcloud", "compute_1", "edpm-0"))
def test_group_accepted(value: str) -> None:
    assert re.fullmatch(_vars()["ostack_group_regex"], value)


@pytest.mark.parametrize(
    "value",
    ("all", "ungrouped", "*", "Controller*", "a:b", "a,b", "!a", "a&b", "a b", "", "a\n"),
)
def test_group_rejected(value: str) -> None:
    assert re.fullmatch(_vars()["ostack_group_regex"], value) is None


# --- 5. install.yml structure ------------------------------------------------


def test_play_settings() -> None:
    plays = _plays()
    assert len(plays) == 2
    check = _check_play()
    assert check["hosts"] == "localhost"
    assert check["gather_facts"] is False
    assert check["become"] is False
    assert check["vars_files"] == ["install-vars.yml"]
    assert set(check) == {"name", "hosts", "gather_facts", "become", "vars_files", "tasks"}
    assert {_module(t) for t in check["tasks"]} == {"ansible.builtin.assert"}
    play = _node_play()
    assert play["hosts"] == "{{ ostack_target_group }}"
    assert play["serial"] == 1
    assert play["become"] is True
    assert play["vars_files"] == ["install-vars.yml"]
    assert "vars" not in play


def _is_validation(task: Dict[str, Any]) -> bool:
    return (
        _module(task) in VALIDATION_MODULES
        and task.get("run_once") is True
        and task.get("delegate_to") == "localhost"
        and task.get("become") is False
    )


def test_check_play_validates_group_and_opt_out() -> None:
    group, skip = _check_play()["tasks"]
    assert _body(group)["that"] == [
        "ostack_target_group is defined",
        "ostack_target_group is string",
        "ostack_target_group is match(ostack_group_regex)",
        "ostack_target_group in groups",
        "groups[ostack_target_group] | length > 0",
    ]
    assert _body(skip)["that"] == ["ostack_skip_ssh_verify is boolean"]
    for task in (group, skip):
        assert set(task) == {"name", "ansible.builtin.assert"}
        assert _body(task)["quiet"] is True
        assert "{{" not in _body(task)["fail_msg"]
    assert _vars()["ostack_skip_ssh_verify"] is False
    # The group is validated only here; the node play no longer repeats it.
    assert "ostack_group_regex" not in str(_tasks())


def test_validation_tasks_come_first() -> None:
    tasks = _tasks()
    flags = [_is_validation(t) for t in tasks]
    first_other = flags.index(False) if False in flags else len(tasks)
    # No validation task after a task that may change a node.
    assert not any(flags[first_other:])
    validation = tasks[:first_other]
    asserts = " ".join(str(t) for t in validation if _module(t) == "ansible.builtin.assert")
    asserts += " " + str(_check_play()["tasks"])
    for name in REQUIRED_INPUTS:
        assert f"{name} is defined" in asserts
    assert "ostack_agent_pubkey_file is defined" in asserts
    assert "ostack_agent_pubkey_file is file" in asserts
    assert "ostack_target_group in groups" in asserts
    assert "ostack_agent_pubkey_file is abs" in asserts
    for regex in ("ostack_pubkey_regex", "ostack_agent_addr_regex", "ostack_group_regex"):
        assert f"is match({regex})" in asserts
    read = [i for i, t in enumerate(validation) if _module(t) == "ansible.builtin.set_fact"]
    check = [i for i, t in enumerate(validation) if "ostack_pubkey_regex" in str(t)]
    assert len(read) == 1 and len(check) == 1 and read[0] < check[0]


def test_modules_are_builtin_and_no_shell() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8")
    for task in _all_tasks():
        module = _module(task)
        assert module.startswith("ansible.builtin.") or module == ACL_MODULE, module
        if module == SSHD_T_MODULE:
            # The exceptions: read-only "/usr/sbin/sshd -T", the ssh
            # "version" check and the log ACL getfacl/setfacl tasks, each with
            # a fixed argv.
            assert _is_sshd_t(task) or _is_ssh_version(task) or _is_acl_command(task), task
        else:
            assert module.rsplit(".", 1)[-1] not in FORBIDDEN_MODULES
    for name in FORBIDDEN_MODULES:
        if name == "command":
            continue
        # A module key sits at task level ("- name:" items are indented 4, keys
        # 6); "shell:" deeper down is the user module's login shell parameter.
        task_key = rf"^(?:\s*-\s*|\s{{0,6}})(?:ansible\.(?:builtin|legacy)\.)?{name}:"
        assert not re.search(task_key, text, re.MULTILINE), name
        assert not re.search(rf"ansible\.(?:builtin|legacy)\.{name}\b", text), name
    shells = re.findall(r"^\s*shell:.*$", text, re.MULTILINE)
    assert shells == ['        shell: "{{ ostack_ro_shell }}"']
    # Every "command" key anywhere is the FQCN task key of an sshd -T task,
    # of the one ssh version task or of the three log ACL command tasks.
    commands = re.findall(
        r"^.*(?<![\w.-])(?:ansible\.(?:builtin|legacy)\.)?command:.*$", text, re.MULTILINE
    )
    assert len(_sshd_t_tasks()) == 3
    assert len([t for t in _all_tasks() if _is_ssh_version(t)]) == 1
    assert len([t for t in _all_tasks() if _is_acl_command(t)]) == len(LOG_ACL_COMMANDS)
    expected = len(_sshd_t_tasks()) + 1 + len(LOG_ACL_COMMANDS)
    assert commands == ["      ansible.builtin.command:"] * expected
    for word in ("ansible.legacy.", "cmd:", "_raw_params", "free_form", "creates:", "removes:"):
        assert word not in text, word


def test_required_inputs_have_no_default() -> None:
    v = _vars()
    for name in REQUIRED_INPUTS:
        assert name not in v
        for play in _plays():
            assert name not in play.get("vars", {})
        assert f"{name} | default" not in PLAYBOOK.read_text(encoding="utf-8")
        assert f"{name}|default" not in PLAYBOOK.read_text(encoding="utf-8")


def test_pubkey_file_default_is_the_setup_script_copy() -> None:
    v = _vars()
    assert v["ostack_agent_pubkey_file"] == PUBKEY_FILE_DEFAULT
    setup = SETUP_RUNTIME_USER.read_text(encoding="utf-8")
    pub_dir = re.search(r"^readonly PUB_DIR=(\S+)$", setup, re.MULTILINE)
    pub_file = re.search(r'^readonly PUB_FILE="\$PUB_DIR(/\S+)"$', setup, re.MULTILINE)
    assert pub_dir is not None and pub_file is not None
    assert pub_dir.group(1) + pub_file.group(1) == PUBKEY_FILE_DEFAULT
    # Defined only in install-vars.yml (lowest precedence of the two: -e wins),
    # never as play vars or a "| default" in the playbook.
    text = PLAYBOOK.read_text(encoding="utf-8")
    for play in _plays():
        assert "ostack_agent_pubkey_file" not in play.get("vars", {})
    assert "ostack_agent_pubkey_file | default" not in text
    assert "ostack_agent_pubkey_file|default" not in text
    header = text.split("\n- name:", 1)[0]
    optional = header.split("# Optional inputs:", 1)[1]
    assert "-e ostack_agent_pubkey_file=" in optional
    assert PUBKEY_FILE_DEFAULT in optional
    required = header.split("# Required inputs (no defaults):", 1)[1].split("# Optional", 1)[0]
    assert "ostack_agent_pubkey_file" not in required


def _pubkey_play(tmp_path: Path) -> Path:
    """The pubkey validation tasks of the node play, run on localhost only."""
    tasks = [t for t in _tasks() if "ostack_agent_pubkey" in str(t) and _is_validation(t)]
    assert [t["name"] for t in tasks] == [
        "Validate ostack_agent_pubkey_file",
        "Read the agent public key",
        "Validate the agent public key",
    ]
    play = {
        "name": "pubkey",
        "hosts": "localhost",
        "gather_facts": False,
        "become": False,
        "vars_files": [str(VARS_FILE)],
        "tasks": tasks,
    }
    path = tmp_path / "pubkey.yml"
    path.write_text(yaml.safe_dump([play]), encoding="utf-8")
    return path


def test_pubkey_file_default_used_and_extra_var_wins(tmp_path: Path) -> None:
    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible-playbook not found")
    if Path(PUBKEY_FILE_DEFAULT).exists():
        pytest.skip("the default public key copy exists on this host")
    inv = tmp_path / "inventory"
    inv.write_text(INVENTORY_OK, encoding="utf-8")
    base = [str(shutil.which("ansible-playbook")), "-i", str(inv), str(_pubkey_play(tmp_path))]
    # Default: the (absent here) root-owned copy, so the file check fails.
    result = _run(base, _ansible_env(tmp_path))
    assert result.returncode != 0, result.stdout + result.stderr
    assert "ostack_agent_pubkey_file must be the absolute path" in result.stdout
    # -e wins over the install-vars.yml default.
    key = tmp_path / "agent.pub"
    key.write_text(_fake_key() + "\n", encoding="utf-8")
    result = _run([*base, "-e", f"ostack_agent_pubkey_file={key}"], _ansible_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"^localhost\s+: ok=3\s", result.stdout, re.MULTILINE), result.stdout


def test_key_is_read_without_logging_and_never_echoed() -> None:
    (read,) = [t for t in _tasks() if _module(t).endswith("set_fact") and _is_validation(t)]
    assert read["no_log"] is True
    assert "rstrip=false" in read["ansible.builtin.set_fact"]["ostack_agent_pubkey"]
    for task in _all_tasks():
        body = task[_module(task)]
        for key in ("fail_msg", "msg"):
            if isinstance(body, dict) and key in body:
                text = body[key]
                if task.get("name") == WILDCARD_NAME:
                    # The only template in a message: the count of the scan.
                    text = text.replace(WILDCARD_COUNT, "", 1)
                assert "{{" not in text
                assert "ostack_agent_pubkey }}" not in text


# --- 5b. install.yml part 2a: wrapper, user, key file, sudoers ---------------

NODE_MODULES = frozenset(
    (
        "ansible.builtin.copy",
        "ansible.builtin.file",
        "ansible.builtin.user",
        "ansible.builtin.stat",
        "ansible.builtin.assert",
        "ansible.builtin.find",
        "ansible.builtin.getent",
        ACL_MODULE,
        # Step 4 (sshd).
        "ansible.builtin.slurp",
        "ansible.builtin.blockinfile",
        "ansible.builtin.set_fact",
        "ansible.builtin.meta",
        "ansible.builtin.systemd",
        "ansible.builtin.fail",
        SSHD_T_MODULE,
        # Step 7 (ssh version check).
        "ansible.builtin.debug",
    )
)
WRAPPER_SRC = "{{ playbook_dir }}/{{ ostack_wrapper_src }}"
KEY_CONTENT = (
    "{{ ostack_key_options_template | replace('{addr}', ostack_agent_addr) }}"
    " {{ ostack_agent_pubkey }}\n"
)
SUDOERS_CONTENT = "{{ ostack_sudoers_rules | join('\n') }}\n"
CONTROLLER_WHEN = "inventory_hostname in groups.get(ostack_controller_group, [])"
NOT_CHECK_MODE = "not ansible_check_mode"
FORBIDDEN_LITERALS = (
    "/usr/local/bin/",
    "/etc/ssh/",
    "/etc/sudoers",
    "/var/lib/ostack-ro",
    "ostack-ro ALL=",
)


def _node_tasks() -> List[Dict[str, Any]]:
    tasks = _tasks()
    flags = [_is_validation(t) for t in tasks]
    return tasks[flags.index(False) :]


def _params(task: Dict[str, Any]) -> Dict[str, Any]:
    """Module parameters; {} for a free-form string (meta: flush_handlers)."""
    body = task[_module(task)]
    return body if isinstance(body, dict) else {}


def _body(task: Dict[str, Any]) -> Dict[str, Any]:
    body = task[_module(task)]
    assert isinstance(body, dict), task
    return body


def _one(module: str, key: str, value: str) -> Dict[str, Any]:
    found = [t for t in _node_tasks() if _module(t) == module and _body(t).get(key) == value]
    assert len(found) == 1, (module, key, value)
    return found[0]


def _ref(name: str) -> str:
    return "{{ " + name + " }}"


def _assert_owner_mode(body: Dict[str, Any], prefix: str) -> None:
    for attr in ("owner", "group", "mode"):
        assert body[attr] == _ref(f"{prefix}_{attr}"), (prefix, attr)


def _render_key(v: Dict[str, Any], addr: str, pubkey: str) -> str:
    # Python equivalent of KEY_CONTENT (Jinja "replace" is str.replace).
    return v["ostack_key_options_template"].replace("{addr}", addr) + " " + pubkey + "\n"


def _render_sudoers(v: Dict[str, Any]) -> str:
    # Python equivalent of SUDOERS_CONTENT.
    return "\n".join(v["ostack_sudoers_rules"]) + "\n"


def test_node_tasks_use_only_allowed_builtin_modules() -> None:
    tasks = _node_tasks()
    assert tasks
    modules = {_module(t) for t in tasks}
    assert modules <= NODE_MODULES, modules
    assert {"ansible.builtin.copy", "ansible.builtin.user", "ansible.builtin.file"} <= modules


def test_wrapper_is_copied_and_sha256_verified() -> None:
    tasks = _node_tasks()
    copy = _one("ansible.builtin.copy", "src", WRAPPER_SRC)
    body = _body(copy)
    assert body["dest"] == _ref("ostack_wrapper_path")
    _assert_owner_mode(body, "ostack_wrapper")
    local = _one("ansible.builtin.stat", "path", WRAPPER_SRC)
    node = _one("ansible.builtin.stat", "path", _ref("ostack_wrapper_path"))
    for stat in (local, node):
        assert _body(stat)["checksum_algorithm"] == "sha256"
        assert _body(stat)["get_checksum"] is True
        assert stat["when"] == NOT_CHECK_MODE
    assert local["delegate_to"] == "localhost"
    assert local["become"] is False
    assert local["run_once"] is True
    assert "delegate_to" not in node and "become" not in node
    checks = [
        t
        for t in tasks
        if _module(t) == "ansible.builtin.assert" and "checksum" in str(_body(t)["that"])
    ]
    assert len(checks) == 1
    (check,) = checks
    assert check["when"] == NOT_CHECK_MODE
    expected = f"{node['register']}.stat.checksum == {local['register']}.stat.checksum"
    assert expected in _body(check)["that"]
    assert "{{" not in _body(check)["fail_msg"]
    order = [tasks.index(t) for t in (copy, local, node, check)]
    assert order == sorted(order)


def test_user_is_system_user_without_password_or_groups() -> None:
    tasks = _node_tasks()
    (user,) = [t for t in tasks if _module(t) == "ansible.builtin.user"]
    body = _body(user)
    assert body == {
        "name": _ref("ostack_ro_user"),
        "comment": _ref("ostack_ro_comment"),
        "shell": _ref("ostack_ro_shell"),
        "home": _ref("ostack_ro_home"),
        "system": True,
        "create_home": True,
    }
    home = _one("ansible.builtin.file", "path", _ref("ostack_ro_home"))
    assert _body(home)["state"] == "directory"
    _assert_owner_mode(_body(home), "ostack_ro_home")
    assert tasks.index(user) < tasks.index(home)


def test_key_dir_and_key_file() -> None:
    tasks = _node_tasks()
    keys_dir = _one("ansible.builtin.file", "path", _ref("ostack_keys_dir"))
    assert _body(keys_dir)["state"] == "directory"
    _assert_owner_mode(_body(keys_dir), "ostack_keys_dir")
    key = _one("ansible.builtin.copy", "dest", _ref("ostack_key_file"))
    body = _body(key)
    assert body["content"] == KEY_CONTENT
    assert "src" not in body
    _assert_owner_mode(body, "ostack_key_file")
    assert tasks.index(keys_dir) < tasks.index(key)
    user = [t for t in tasks if _module(t) == "ansible.builtin.user"][0]
    assert tasks.index(user) < tasks.index(key)


def test_rendered_key_line_matches_install_doc() -> None:
    v = _vars()
    step3 = _doc_section("## 3. Install the SSH key", "## 4. ")
    (doc_line,) = _text_blocks(step3)
    _, _, doc_key = doc_line.rstrip("\n").partition(" ")
    assert _render_key(v, "192.0.2.10", doc_key) == doc_line
    rendered = _render_key(v, "192.0.2.10", _fake_key() + " ostack-agent")
    assert rendered.count("\n") == 1 and rendered.endswith("\n")
    options, _, rest = rendered.rstrip("\n").partition(" ")
    assert options == doc_line.partition(" ")[0]
    assert _key_ok(rest)


def test_sudoers_only_on_controllers_and_validated() -> None:
    v = _vars()
    assert v["ostack_controller_group"] == "Controller"
    assert re.fullmatch(v["ostack_group_regex"], v["ostack_controller_group"])
    sudoers = _one("ansible.builtin.copy", "dest", _ref("ostack_sudoers_file"))
    body = _body(sudoers)
    assert body["content"] == SUDOERS_CONTENT
    assert "src" not in body
    assert body["validate"] == "/usr/sbin/visudo -cf %s"
    _assert_owner_mode(body, "ostack_sudoers")
    assert sudoers["when"] == CONTROLLER_WHEN
    # Only this task mentions sudoers or the controller group.
    for task in _tasks():
        if task != sudoers:
            assert "sudoers" not in str(task[_module(task)])
            assert "ostack_controller_group" not in str(task)


@pytest.mark.parametrize(
    ("host", "groups", "expected"),
    (
        ("ctl-0", {"Controller": ["ctl-0", "ctl-1"], "Compute": ["cmp-0"]}, True),
        ("cmp-0", {"Controller": ["ctl-0"], "Compute": ["cmp-0"]}, False),
        ("edpm-0", {"edpm": ["edpm-0"]}, False),
        ("ctl-0", {"Controllers": ["ctl-0"]}, False),
    ),
)
def test_controller_condition(host: str, groups: Dict[str, List[str]], expected: bool) -> None:
    # Python equivalent of CONTROLLER_WHEN.
    group = _vars()["ostack_controller_group"]
    assert (host in groups.get(group, [])) is expected


def test_rendered_sudoers_matches_install_doc() -> None:
    step6 = _doc_section("## 6. Control plane status", "## 7. ")
    heredoc = re.search(r"<<'SUDOERS'\n(.*?\nSUDOERS\n)", step6, re.DOTALL)
    assert heredoc is not None
    assert _render_sudoers(_vars()) == heredoc.group(1)[: -len("SUDOERS\n")]


@pytest.mark.skipif(shutil.which("visudo") is None, reason="visudo not found")
def test_rendered_sudoers_passes_visudo(tmp_path: Path) -> None:
    path = tmp_path / "ostack-ro"
    path.write_text(_render_sudoers(_vars()), encoding="utf-8")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(shutil.which("visudo")), "-cf", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_playbook_has_no_duplicated_literals() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8")
    for literal in FORBIDDEN_LITERALS:
        assert literal not in text, literal


def test_idempotent_and_check_mode_structure() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8")
    # Log lookups (stat/find without checksum) are read-only and run in check
    # mode too, so the ACL tasks can report what they would change.
    # The log ACL command tasks (getfacl, setfacl) and the count report have
    # their own check mode rules (test_log_acl_*); updated deliberately for
    # R3-7b.
    acl_own = [_task_named(n) for n in LOG_ACL_COMMANDS + (LOG_REPORT_NAME,)]
    lookups = [
        t
        for t in _tasks()
        if str(t.get("register", "")).startswith("ostack_log_") and t not in acl_own
    ]
    assert len(lookups) == 3
    for task in lookups:
        module = _module(task)
        assert module in ("ansible.builtin.stat", "ansible.builtin.find", "ansible.builtin.getent")
        if module == "ansible.builtin.getent":
            assert _body(task) == USER_LOOKUP
        else:
            assert _body(task)["get_checksum"] is False
        # Never skipped in check mode, except (find) while the user does not
        # exist yet: the user gate, as on every content ACL task (R3-7b).
        when = task.get("when", [])
        assert [w for w in when if NOT_CHECK_MODE in w] in ([], [USER_GATE]), task
    # The sshd and ssh check tasks have their own check mode rules
    # (test_sshd_* and test_ssh_version_*).
    own = _sshd_precheck_tasks() + _sshd_tasks() + _verify_tasks() + acl_own
    registered = [
        t["register"] for t in _tasks() if "register" in t and t not in lookups and t not in own
    ]
    assert registered
    for task in _tasks():
        if task in acl_own:
            continue
        assert task.get("changed_when") is not True
        assert "changed_when" not in task or task["changed_when"] is False
        if _is_sshd_t(task) or _is_sshd_reread(task):
            # Read-only sshd -T and the second read of sshd_config run in
            # check mode too and never report a change.
            assert task["changed_when"] is False and task["check_mode"] is False
        elif _is_ssh_version(task) or task["name"] == WILDCARD_NAME:
            # The ssh check and the debug-only wildcard warning (R3-4b).
            assert task["changed_when"] is False and "check_mode" not in task
        else:
            assert "changed_when" not in task and "check_mode" not in task, task
        if task in own:
            continue
        # Every task reading another registered result is skipped in check mode.
        if any(name in str(task[_module(task)]) for name in registered):
            assert task.get("when") == NOT_CHECK_MODE, task
        if "register" in task and task not in lookups:
            assert task.get("when") == NOT_CHECK_MODE, task
    # The run_once key fact reaches every host only because serial is 1.
    assert _node_play()["serial"] == 1
    assert "once per batch" in text


# --- 5c. install.yml part 2b: log ACLs (INSTALL.md step 5) -------------------

LOG_DIR_PATH = "{{ ostack_log_root }}/{{ item.item }}"
STAT_RESULTS = "{{ ostack_log_dir_stat.results }}"
FOUND_FILES = (
    "ostack_log_find.results | selectattr('files', 'defined') "
    "| map(attribute='files') | flatten(levels=1)"
)
# In check mode the user task does not create the user and setfacl rejects
# an unknown user, so every acl task is skipped in check mode until it exists.
USER_LOOKUP = {"database": "passwd", "key": "{{ ostack_ro_user }}", "fail_key": False}
USER_GATE = (
    "not ansible_check_mode or "
    "ostack_log_user.ansible_facts.getent_passwd[ostack_ro_user] is not none"
)
EXISTING_DIR_WHEN = ["item.stat.exists", "item.stat.isdir", "not item.stat.islnk"]
ACL_TASK_MODULES = frozenset(
    (
        ACL_MODULE,
        "ansible.builtin.stat",
        "ansible.builtin.find",
        "ansible.builtin.getent",
        "ansible.builtin.command",
        "ansible.builtin.set_fact",
        "ansible.builtin.debug",
    )
)
# The current content below the service directories (M5.1 R3-7b): one find
# and one read-only getfacl per service directory, a pure filter, a count
# report and setfacl -m in batches, instead of two acl tasks per found file.
GETFACL_BIN = "/usr/bin/getfacl"
SETFACL_BIN = "/usr/bin/setfacl"
ACL_BATCH = 200
LOG_FIND_NAME = "Find the current content of the service log directories"
LOG_GETFACL_NAME = "Read the log ACLs of the current log files and subdirectories"
LOG_SELECT_NAME = "Select the paths without log ACL entries of the read-only user"
LOG_REPORT_NAME = "Report the log ACL entries of the read-only user to add"
LOG_SETFACL_NAME = "Grant read access on the current log files and subdirectories"
LOG_SETFACL_DEFAULT_NAME = "Grant default read access on the current log subdirectories"
LOG_ACL_COMMANDS = (LOG_GETFACL_NAME, LOG_SETFACL_NAME, LOG_SETFACL_DEFAULT_NAME)
LOG_GETFACL_ARGV = [
    GETFACL_BIN,
    "--absolute-names",
    "--physical",
    "--recursive",
    "--",
    LOG_DIR_PATH,
]
LOG_SETFACL_ARGV = {
    LOG_SETFACL_NAME: (
        "{{ ['/usr/bin/setfacl', '--physical', '-m', 'u:' ~ ostack_ro_user ~ ':rX', '--'] + item }}"
    ),
    LOG_SETFACL_DEFAULT_NAME: (
        "{{ ['/usr/bin/setfacl', '--physical', '-d', '-m', 'u:' ~ ostack_ro_user ~ ':rX',"
        " '--'] + item }}"
    ),
}
LOG_SELECT_EXPR = (
    "{{ ostack_log_getfacl.results | selectattr('stdout', 'defined')"
    " | map(attribute='stdout') | join('\n')"
    f" | ostack_acl_grant_paths({FOUND_FILES}, ostack_ro_user, ostack_log_root) }}}}"
)
LC_C = {"LC_ALL": "C"}


def _task_named(name: str) -> Dict[str, Any]:
    (task,) = [t for t in _tasks() if t.get("name") == name]
    return task


def _is_acl_command(task: Dict[str, Any]) -> bool:
    """Only the fixed getfacl argv or one of the two setfacl list expressions."""
    body = task.get(SSHD_T_MODULE)
    if not isinstance(body, dict) or set(body) != {"argv"}:
        return False
    name = task.get("name")
    if name == LOG_GETFACL_NAME:
        return body["argv"] == LOG_GETFACL_ARGV
    return name in LOG_SETFACL_ARGV and body["argv"] == LOG_SETFACL_ARGV[name]


def _norm(value: Any) -> Any:
    # Whitespace is collapsed; the line feed of the join is checked by a separate assertion.
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return [_norm(v) for v in value]
    return value


def _acl_failed_when(register: str) -> List[str]:
    return [
        f"{register}.rc != 0",
        f"{register}.rc != 1 or {register}.stderr_lines | length == 0"
        f" or {register}.stderr_lines | reject('match', ostack_acl_vanished_regex)"
        " | list | length > 0",
    ]


def _acl_vanished(tool: str) -> Dict[str, str]:
    return {"ostack_acl_vanished_regex": rf"\A{tool}: .*: No such file or directory\Z"}


def _log_tasks() -> List[Dict[str, Any]]:
    return [t for t in _node_tasks() if "ostack_log_" in str(t)]


def _acls() -> List[Dict[str, Any]]:
    return [t for t in _tasks() if _module(t) == ACL_MODULE]


def test_log_acl_tasks_are_contiguous_and_ordered() -> None:
    tasks = _node_tasks()
    log = _log_tasks()
    assert len(log) == 11
    # The user lookup comes first, so every acl task can read it.
    assert _module(log[0]) == "ansible.builtin.getent"
    assert _body(log[0]) == USER_LOOKUP
    assert log[0]["register"] == "ostack_log_user"
    first = tasks.index(log[0])
    assert tasks[first : first + len(log)] == log
    # The content tasks come last, in this order.
    assert [t["name"] for t in log[-6:]] == [
        LOG_FIND_NAME,
        LOG_GETFACL_NAME,
        LOG_SELECT_NAME,
        LOG_REPORT_NAME,
        LOG_SETFACL_NAME,
        LOG_SETFACL_DEFAULT_NAME,
    ]
    key = _one("ansible.builtin.copy", "dest", _ref("ostack_key_file"))
    sudoers = _one("ansible.builtin.copy", "dest", _ref("ostack_sudoers_file"))
    assert tasks.index(key) < first
    assert first + len(log) <= tasks.index(sudoers)
    # Independent of the sudoers task: no controller condition on ACL tasks.
    for task in log:
        assert "ostack_controller_group" not in str(task)


def test_log_acl_modules_only_posix_acl_and_builtin() -> None:
    log = _log_tasks()
    assert {_module(t) for t in log} <= ACL_TASK_MODULES
    # ansible.posix.acl is used by the log ACL tasks and nowhere else.
    acls = _acls()
    assert acls and all(t in log for t in acls)
    non_builtin = {_module(t) for t in _tasks() if not _module(t).startswith("ansible.builtin.")}
    assert non_builtin == {ACL_MODULE}
    text = PLAYBOOK.read_text(encoding="utf-8")
    for word in ("recursive:", "follow: true", "follow: yes"):
        assert word not in text, word
    # "recurse" only appears on the find task (listing, not acl recursion).
    recurse = [t for t in _tasks() if {"recurse", "recursive"} & set(_params(t))]
    assert [_module(t) for t in recurse] == ["ansible.builtin.find"]


def test_acl_tasks_never_recurse_or_follow() -> None:
    # Updated deliberately for R3-7b: getfacl and setfacl appear, but only in
    # the three ACL command tasks; "--recursive" only on the read-only
    # getfacl, never on setfacl; no acl task per found file.
    for task in _tasks():
        flat = str(task)
        if task["name"] not in LOG_ACL_COMMANDS:
            assert GETFACL_BIN not in flat and SETFACL_BIN not in flat, task["name"]
            assert "getfacl" not in str(task.get(SSHD_T_MODULE, "")), task["name"]
        if task["name"] != LOG_GETFACL_NAME:
            assert "--recursive" not in flat and "'-R'" not in flat, task["name"]
    code = "\n".join(
        line
        for line in PLAYBOOK.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    # Literal binaries, each exactly once, never a variable.
    assert code.count(GETFACL_BIN) == 1
    assert code.count(SETFACL_BIN) == 2
    for name, argv in LOG_SETFACL_ARGV.items():
        assert _task_named(name)[SSHD_T_MODULE]["argv"] == argv
        assert argv.startswith("{{ ['" + SETFACL_BIN + "', '--physical', ")
        assert argv.endswith(", '--'] + item }}")
        for flag in (
            "-R",
            "--recursive",
            "-L",
            "--logical",
            "-b",
            "--remove-all",
            "-k",
            "--remove-default",
            "--restore",
            "-M",
            "--modify-file",
            "-X",
            "--remove-file",
            "-x",
            "--remove",
            "-n",
            "--no-mask",
        ):
            assert f"'{flag}'" not in argv, (name, flag)
        assert "--set" not in argv
        assert "'-m'" in argv
    for task in _acls():
        assert "item.path" not in str(task)
        assert "ostack_log_find" not in str(task)
        assert task.get("loop") in (None, STAT_RESULTS)


def test_log_acl_entries() -> None:
    acls = _acls()
    assert len(acls) == 3
    for task in acls:
        body = _body(task)
        assert body["entity"] == _ref("ostack_ro_user")
        assert body["etype"] == "user"
        assert body["state"] == "present"
        assert body["follow"] is False
        for key in ("entry", "recursive", "recurse", "owner", "group", "mode"):
            assert key not in body, key
    (root,) = [t for t in acls if _body(t)["path"] == _ref("ostack_log_root")]
    assert _body(root)["permissions"] == "x"
    assert "default" not in _body(root)
    assert "loop" not in root
    assert root["when"] == [USER_GATE]
    for task in acls:
        # The check mode user gate is the first condition of every acl task.
        assert task["when"][0] == USER_GATE, task
        if task is not root:
            assert _body(task)["permissions"] == "rX"


def test_log_acl_touches_only_the_configured_dirs() -> None:
    (stat,) = [t for t in _log_tasks() if _module(t) == "ansible.builtin.stat"]
    assert stat["loop"] == _ref("ostack_log_dirs")
    assert _body(stat)["path"] == "{{ ostack_log_root }}/{{ item }}"
    assert _body(stat)["follow"] is False
    assert stat["register"] == "ostack_log_dir_stat"
    (find,) = [t for t in _log_tasks() if _module(t) == "ansible.builtin.find"]
    assert find["name"] == LOG_FIND_NAME
    assert _body(find) == {
        "paths": LOG_DIR_PATH,
        "recurse": True,
        "file_type": "any",
        "hidden": True,
        "follow": False,
        "get_checksum": False,
    }
    assert find["register"] == "ostack_log_find"
    assert find["loop"] == STAT_RESULTS
    assert find["loop_control"] == {"label": "{{ item.item }}"}
    assert find["when"] == [USER_GATE] + EXISTING_DIR_WHEN
    paths = {_body(t)["path"] for t in _acls()}
    assert paths == {_ref("ostack_log_root"), LOG_DIR_PATH}
    assert _task_named(LOG_GETFACL_NAME)[SSHD_T_MODULE]["argv"][-1] == LOG_DIR_PATH
    # The log root and its subdirectories appear nowhere else.
    for task in _tasks():
        if task not in _log_tasks():
            assert "ostack_log_" not in str(task)


def test_log_acl_service_dirs_access_and_default() -> None:
    dirs = [t for t in _acls() if _body(t)["path"] == LOG_DIR_PATH]
    assert len(dirs) == 2
    assert sorted(bool(_body(t).get("default")) for t in dirs) == [False, True]
    for task in dirs:
        assert task["loop"] == STAT_RESULTS
        assert task["when"] == [USER_GATE] + EXISTING_DIR_WHEN
        assert "default" not in _body(task) or _body(task)["default"] is True


def test_log_getfacl_task_is_read_only_and_gated() -> None:
    task = _task_named(LOG_GETFACL_NAME)
    assert set(task) == {
        "name",
        SSHD_T_MODULE,
        "environment",
        "loop",
        "loop_control",
        "register",
        "changed_when",
        "check_mode",
        "failed_when",
        "when",
        "vars",
    }
    # Fixed argv list with an absolute binary; never free-form or shell.
    assert task[SSHD_T_MODULE] == {"argv": LOG_GETFACL_ARGV}
    assert task["environment"] == LC_C
    assert task["check_mode"] is False
    assert task["changed_when"] is False
    assert task["loop"] == STAT_RESULTS
    assert task["loop_control"] == {"label": "{{ item.item }}"}
    assert task["register"] == "ostack_log_getfacl"
    assert task["when"] == [USER_GATE] + EXISTING_DIR_WHEN
    assert _norm(task["failed_when"]) == _acl_failed_when("ostack_log_getfacl")
    assert task["vars"] == _acl_vanished("getfacl")


def test_log_select_task_uses_the_pure_filter() -> None:
    task = _task_named(LOG_SELECT_NAME)
    assert set(task) == {"name", "ansible.builtin.set_fact"}
    body = task["ansible.builtin.set_fact"]
    assert list(body) == ["ostack_log_acl_paths"]
    value = body["ostack_log_acl_paths"]
    assert _norm(value) == _norm(LOG_SELECT_EXPR)
    # The outputs are joined with a real line feed (double-quoted YAML), never
    # with a backslash and an "n" (what a folded scalar would keep).
    assert "join('\n')" in value
    assert "\\n" not in value
    filters = NODE_WRAPPER / "filter_plugins" / "ostack_acl.py"
    assert "def ostack_acl_grant_paths(" in filters.read_text(encoding="utf-8")


def test_log_report_task_counts_only() -> None:
    task = _task_named(LOG_REPORT_NAME)
    assert set(task) == {"name", "ansible.builtin.debug", "vars", "changed_when", "when"}
    assert task["ansible.builtin.debug"] == {"var": "ostack_log_acl_count"}
    assert task["vars"] == {
        "ostack_log_acl_count": {
            "access": "{{ ostack_log_acl_paths.access | length }}",
            "default": "{{ ostack_log_acl_paths.default | length }}",
        }
    }
    assert task["changed_when"] == [
        "ansible_check_mode",
        "(ostack_log_acl_paths.access + ostack_log_acl_paths.default) | length > 0",
    ]
    assert task["when"] == [USER_GATE]


@pytest.mark.parametrize(
    ("name", "kind", "register"),
    (
        (LOG_SETFACL_NAME, "access", "ostack_log_setfacl"),
        (LOG_SETFACL_DEFAULT_NAME, "default", "ostack_log_setfacl_default"),
    ),
)
def test_log_setfacl_tasks_are_batched_and_never_in_check_mode(
    name: str, kind: str, register: str
) -> None:
    task = _task_named(name)
    assert set(task) == {
        "name",
        SSHD_T_MODULE,
        "environment",
        "loop",
        "loop_control",
        "register",
        "changed_when",
        "failed_when",
        "when",
        "vars",
    }
    # argv is one list expression: fixed binary and options, "--", then the
    # batch of paths (never a string that could be split or a shell).
    assert task[SSHD_T_MODULE] == {"argv": LOG_SETFACL_ARGV[name]}
    assert task["environment"] == LC_C
    assert task["loop"] == f"{{{{ ostack_log_acl_paths.{kind} | batch({ACL_BATCH}) | list }}}}"
    assert task["loop_control"] == {"label": "{{ item | length }} paths"}
    assert task["register"] == register
    assert task["changed_when"] is True
    assert "check_mode" not in task
    assert task["when"] == [USER_GATE, NOT_CHECK_MODE]
    assert _norm(task["failed_when"]) == _acl_failed_when(register)
    assert task["vars"] == _acl_vanished("setfacl")


@pytest.mark.parametrize(
    ("stat", "expected"),
    (
        ({"exists": True, "isdir": True, "islnk": False}, True),
        ({"exists": True, "isdir": False, "islnk": True}, False),
        ({"exists": True, "isdir": False, "islnk": False}, False),
        ({"exists": False}, False),
    ),
)
def test_existing_dir_condition(stat: Dict[str, Any], expected: bool) -> None:
    # Python equivalent of EXISTING_DIR_WHEN (Ansible evaluates the list in
    # order and stops at the first false item, like "and").
    result = stat["exists"] and stat["isdir"] and not stat["islnk"]
    assert bool(result) is expected


@functools.cache
def _have_posix_acl() -> bool:
    doc = shutil.which("ansible-doc")
    if doc is None:
        return False
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [doc, "-t", "module", "-j", ACL_MODULE],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return result.returncode == 0 and ACL_MODULE in result.stdout


def _require_posix_acl() -> None:
    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible-playbook not found")
    if not _have_posix_acl():
        pytest.skip("ansible.posix collection (ansible.posix.acl) not installed")


def _run(argv: List[str], env: Dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        argv, capture_output=True, text=True, timeout=300, check=False, env=env
    )


def _getfacl(*paths: Path) -> str:
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(shutil.which("getfacl")), "-R", "-P", "--absolute-names", *map(str, paths)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _entries(path: Path) -> List[str]:
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(shutil.which("getfacl")), "-P", "--omit-header", "--absolute-names", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [line.split()[0] for line in result.stdout.splitlines() if line.strip()]


def _owners_modes(*roots: Path) -> Dict[str, Any]:
    found = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(str(root)):
            for name in [""] + dirnames + filenames:
                path = os.path.join(dirpath, name) if name else dirpath
                st = os.lstat(path)
                found[path] = (st.st_uid, st.st_gid, st.st_mode)
    return found


def _changed(output: str) -> int:
    counts = re.findall(r"\schanged=(\d+)\s", output)
    assert counts, output
    return sum(int(c) for c in counts)


def _build_tree(tmp_path: Path, dirs: List[str]) -> Dict[str, Path]:
    """Log root with every service dir but one missing and one symlinked."""
    root = tmp_path / "containers"
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "target.log"
    target.write_text("outside\n", encoding="utf-8")
    outside_dir = outside / "dir"
    outside_dir.mkdir()
    (outside_dir / "x.log").write_text("x\n", encoding="utf-8")
    root.mkdir()
    real = dirs[0]
    missing = dirs[-1]
    linked = dirs[-2]
    for name in dirs:
        if name in (missing, linked):
            continue
        (root / name).mkdir()
        (root / name / f"{name}.log").write_text("log\n", encoding="utf-8")
    sub = root / real / "old"
    sub.mkdir()
    (sub / "rotated.log.1").write_text("old\n", encoding="utf-8")
    (root / real / ".hidden.log").write_text("hidden\n", encoding="utf-8")
    (root / real / "link.log").symlink_to(target)
    (root / linked).symlink_to(outside_dir, target_is_directory=True)
    other = root / "other"
    other.mkdir()
    (other / "other.log").write_text("other\n", encoding="utf-8")
    for path in (root, outside, outside_dir, sub, other, *root.iterdir()):
        if not path.is_symlink():
            path.chmod(0o755)
    for path in root.rglob("*.log*"):
        if not path.is_symlink():
            path.chmod(0o644)
    (sub / "rotated.log.1").chmod(0o640)
    return {
        "root": root,
        "outside": outside,
        "target": target,
        "outside_dir": outside_dir,
        "real": root / real,
        "sub": sub,
        "missing": root / missing,
        "linked": root / linked,
        "other": other,
    }


def _acl_playbook(tmp_path: Path) -> Path:
    play = {
        "name": "log acl",
        "hosts": "localhost",
        "gather_facts": False,
        "vars_files": [str(VARS_FILE)],
        "tasks": _log_tasks(),
    }
    path = tmp_path / "acl.yml"
    path.write_text(yaml.safe_dump([play]), encoding="utf-8")
    return path


def _acl_run_setup(tmp_path: Path, user: str) -> Any:
    """Skips without the tools; returns (tree, argv, env) for the ACL tasks."""
    _require_posix_acl()
    if shutil.which("setfacl") is None or shutil.which("getfacl") is None:
        pytest.skip("setfacl/getfacl not found")
    me = pwd.getpwuid(os.getuid()).pw_name
    probe = tmp_path / "probe"
    probe.write_text("", encoding="utf-8")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(shutil.which("setfacl")), "-m", f"u:{me}:r", str(probe)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip("filesystem of tmp_path does not support POSIX ACLs")
    probe.unlink()

    dirs = list(_vars()["ostack_log_dirs"])
    (tmp_path / "data").mkdir()
    t = _build_tree(tmp_path / "data", dirs)
    env = dict(os.environ)
    env.update(
        {
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "tmp"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "tmp"),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_FILTER_PLUGINS": str(NODE_WRAPPER / "filter_plugins"),
        }
    )
    extra = json.dumps({"ostack_log_root": str(t["root"]), "ostack_ro_user": user})
    argv = [
        str(shutil.which("ansible-playbook")),
        "-i",
        "localhost,",
        "-c",
        "local",
        "-e",
        extra,
        str(_acl_playbook(tmp_path)),
    ]
    return t, argv, env


def test_log_acl_check_mode_with_missing_user(tmp_path: Path) -> None:
    # Fresh node in --check: the user task did not create the user, so the
    # acl tasks must be skipped instead of failing in setfacl --test.
    missing = "ostack-ro-missing-test"
    try:
        pwd.getpwnam(missing)
    except KeyError:
        pass
    else:
        pytest.skip(f"user {missing} exists on this host")
    t, argv, env = _acl_run_setup(tmp_path, missing)
    trees = (t["root"], t["outside"])
    acl_before = _getfacl(*trees)
    check = _run(argv + ["--check"], env)
    assert check.returncode == 0, check.stdout + check.stderr
    assert _changed(check.stdout) == 0, check.stdout
    assert _getfacl(*trees) == acl_before
    assert not t["missing"].exists() and not t["missing"].is_symlink()
    # find, getfacl, the report and setfacl never run without the user.
    for name in (LOG_FIND_NAME,) + LOG_ACL_COMMANDS + (LOG_REPORT_NAME,):
        assert not _ran(_task_section(check.stdout, name)), (name, check.stdout)
    # Outside check mode a missing user is still an error (never skipped).
    real = _run(argv, env)
    assert real.returncode != 0
    assert _getfacl(*trees) == acl_before


def test_log_acl_tasks_run_on_a_tmp_tree(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    t, argv, env = _acl_run_setup(tmp_path, me)
    dirs = list(_vars()["ostack_log_dirs"])
    trees = (t["root"], t["outside"])
    acl_before = _getfacl(*trees)
    owners_before = _owners_modes(*trees)

    # Check mode on the fresh tree: no failure and no ACL change.
    check = _run(argv + ["--check"], env)
    assert check.returncode == 0, check.stdout + check.stderr
    assert _getfacl(*trees) == acl_before
    assert not t["missing"].exists()

    first = _run(argv, env)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _changed(first.stdout) > 0

    def access(path: Path) -> List[str]:
        return [e for e in _entries(path) if not e.startswith("default:")]

    def default(path: Path) -> List[str]:
        return [e for e in _entries(path) if e.startswith("default:")]

    named = f"user:{me}:"
    # Log root: access "x" only, no default ACL.
    assert [e for e in access(t["root"]) if e.startswith(named)] == [named + "--x"]
    assert default(t["root"]) == []
    # Existing real service dirs: access and default "rX" (r-x on dirs).
    for name in dirs:
        path = t["root"] / name
        if path in (t["missing"], t["linked"]):
            continue
        assert named + "r-x" in access(path), name
        assert "default:" + named + "r-x" in default(path), name
        assert named + "r--" in access(path / f"{name}.log"), name
        assert default(path / f"{name}.log") == []
    # Existing content: files "r", subdirectories access and default "rX".
    assert named + "r--" in access(t["real"] / ".hidden.log")
    assert named + "r-x" in access(t["sub"])
    assert "default:" + named + "r-x" in default(t["sub"])
    assert named + "r--" in access(t["sub"] / "rotated.log.1")
    # Missing dir not created; symlinks never followed; other dirs untouched.
    assert not t["missing"].exists() and not t["missing"].is_symlink()
    for path in (t["target"], t["outside"], t["outside_dir"], t["outside_dir"] / "x.log"):
        assert not any(e.startswith(named) for e in _entries(path)), path
        assert default(path) == []
    for path in (t["other"], t["other"] / "other.log"):
        assert not any(e.startswith(named) for e in _entries(path)), path
        assert default(path) == []
    # Owners and modes are unchanged (group bits already cover the mask).
    assert _owners_modes(*trees) == owners_before

    # Idempotent: second run and check mode on the converged tree change nothing.
    converged = _getfacl(*trees)
    second = _run(argv, env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _changed(second.stdout) == 0, second.stdout
    again = _run(argv + ["--check"], env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _changed(again.stdout) == 0, again.stdout
    assert _getfacl(*trees) == converged


def _task_section(stdout: str, name: str) -> str:
    """Output lines of one task of an ansible-playbook run."""
    after = stdout.split(f"TASK [{name}]", 1)[1]
    after = after.split("\n", 1)[1]
    return re.split(r"^(?:TASK \[|PLAY RECAP)", after, maxsplit=1, flags=re.MULTILINE)[0]


def _ran(section: str) -> bool:
    return re.search(r"^(?:ok|changed|failed|fatal):", section, re.MULTILINE) is not None


def _setfacl_test(*args: str) -> None:
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(shutil.which("setfacl")), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


ODD_NAMES = (
    "a b.log",
    "tab\tx.log",
    "nl\nx.log",
    "-start.log",
    "{{ 7*7 }}.log",
    "back\\slash.log",
    "lit\\040x.log",
    "\u00fc.log",
)


def _walk_real(root: Path) -> List[Path]:
    """Every path below root that is not a symlink (root excluded)."""
    found = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if not path.is_symlink():
                found.append(path)
    return found


def test_log_acl_content_in_batches_with_odd_names(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    t, argv, env = _acl_run_setup(tmp_path, me)
    many = t["real"] / "many"
    deep = many / "sub dir" / "-deep"
    deep.mkdir(parents=True)
    for index in range(260):
        (many / f"{index:03d}.log.gz").write_text("x\n", encoding="utf-8")
    (deep / "deep.log").write_text("x\n", encoding="utf-8")
    for name in ODD_NAMES:
        (t["real"] / name).write_text("x\n", encoding="utf-8")
    odd_dir = t["real"] / "{{ 7*7 }} dir\n"
    odd_dir.mkdir()
    (odd_dir / "in.log").write_text("x\n", encoding="utf-8")
    (many / "outside-dir-link").symlink_to(t["outside_dir"], target_is_directory=True)
    (many / "outside-file-link").symlink_to(t["target"])
    for path in _walk_real(t["real"]):
        path.chmod(0o755 if path.is_dir() else 0o644)
    trees = (t["root"], t["outside"])
    acl_before = _getfacl(*trees)
    owners_before = _owners_modes(*trees)
    outside_before = _getfacl(t["outside"])

    check = _run(argv + ["--check"], env)
    assert check.returncode == 0, check.stdout + check.stderr
    assert _getfacl(*trees) == acl_before
    report = _task_section(check.stdout, LOG_REPORT_NAME)
    # In check mode the service directories are not granted yet, but their
    # content still counts; only counts are printed, never paths.
    assert "changed: [localhost]" in report, report
    assert "many" not in report and ".log" not in report, report
    for name in (LOG_SETFACL_NAME, LOG_SETFACL_DEFAULT_NAME):
        assert not _ran(_task_section(check.stdout, name)), name

    first = _run(argv, env)
    assert first.returncode == 0, first.stdout + first.stderr
    access = _task_section(first.stdout, LOG_SETFACL_NAME)
    assert f"(item={ACL_BATCH} paths)" in access, access
    assert access.count("changed: [localhost]") == 2, access
    named = f"user:{me}:"
    real_dirs = [
        t["root"] / d
        for d in _vars()["ostack_log_dirs"]
        if (t["root"] / d).is_dir() and not (t["root"] / d).is_symlink()
    ]
    content = [p for d in real_dirs for p in _walk_real(d)]
    assert len(content) > 270
    for path in content:
        entries = _entries(path)
        if path.is_dir():
            assert named + "r-x" in entries, path
            assert "default:" + named + "r-x" in entries, path
        else:
            assert named + "r--" in entries, path
            assert not any(e.startswith("default:") for e in entries), path
    for name in ODD_NAMES:
        assert named + "r--" in _entries(t["real"] / name), name
    # Symlink targets outside the tree never change; nothing outside the
    # service directories gets an entry; owners and modes are unchanged.
    assert _getfacl(t["outside"]) == outside_before
    for path in (t["other"], t["other"] / "other.log"):
        assert not any(e.startswith(named) for e in _entries(path)), path
    assert _owners_modes(*trees) == owners_before

    # Idempotent: the second run selects 0 paths and runs no setfacl.
    converged = _getfacl(*trees)
    second = _run(argv, env)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _changed(second.stdout) == 0, second.stdout
    report = _task_section(second.stdout, LOG_REPORT_NAME)
    assert re.search(r'"access": "?0"?,', report) and re.search(r'"default": "?0"?\s', report), (
        report
    )
    for name in (LOG_SETFACL_NAME, LOG_SETFACL_DEFAULT_NAME):
        assert not _ran(_task_section(second.stdout, name)), name
    again = _run(argv + ["--check"], env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _changed(again.stdout) == 0, again.stdout
    assert _getfacl(*trees) == converged


def test_log_acl_restores_a_restrictive_mask(tmp_path: Path) -> None:
    # A file created with a mode that leaves no group bits gets the inherited
    # entry with a mask of "---" (effective nothing): it is selected again and
    # "setfacl -m" recalculates the mask, like the acl module did.
    me = pwd.getpwuid(os.getuid()).pw_name
    t, argv, env = _acl_run_setup(tmp_path, me)
    first = _run(argv, env)
    assert first.returncode == 0, first.stdout + first.stderr
    masked = t["real"] / "masked.log"
    masked.write_text("x\n", encoding="utf-8")
    _setfacl_test("-m", f"u:{me}:r--", str(masked))
    _setfacl_test("-n", "-m", "m::---", str(masked))
    assert "mask::---" in _entries(masked)
    again = _run(argv, env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert _changed(again.stdout) == 1, again.stdout
    # "rX" may add "x" here (the inherited group entry has "x"), exactly as
    # the acl module's "setfacl -m" did; "r" is what matters.
    entries = _entries(masked)
    (entry,) = [e for e in entries if e.startswith(f"user:{me}:")]
    (mask,) = [e for e in entries if e.startswith("mask::")]
    assert entry.split(":")[2].startswith("r") and mask.startswith("mask::r"), entries
    third = _run(argv, env)
    assert _changed(third.stdout) == 0, third.stdout


def _single_task_run(tmp_path: Path, name: str, extra: Dict[str, Any]) -> Any:
    me = pwd.getpwuid(os.getuid()).pw_name
    entry = ["x", "990", "990", "ro", "/nonexistent", "/bin/bash"]
    vars_ = {
        "ostack_ro_user": me,
        "ostack_log_user": {"ansible_facts": {"getent_passwd": {me: entry}}},
    }
    vars_.update(extra)
    return _sshd_run(tmp_path, [_task_named(name)], vars_)


def test_log_getfacl_tolerates_only_vanished_paths(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    t, _, _ = _acl_run_setup(tmp_path, me)
    stat = {"exists": True, "isdir": True, "islnk": False}
    gone = {"results": [{"item": "gone", "stat": stat}, {"item": t["real"].name, "stat": stat}]}
    run = _single_task_run(
        tmp_path, LOG_GETFACL_NAME, {"ostack_log_root": str(t["root"]), "ostack_log_dir_stat": gone}
    )
    for args in ((), ("--check",)):
        result = run(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert _changed(result.stdout) == 0, result.stdout
    if os.geteuid() == 0:
        return
    # Any other error (here an unreadable subdirectory) fails the play.
    locked = t["real"] / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        result = run()
        assert result.returncode != 0, result.stdout
        assert "Permission denied" in result.stdout, result.stdout
    finally:
        locked.chmod(0o755)


def test_log_setfacl_tolerates_vanished_paths_and_refuses_symlinks(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    t, _, _ = _acl_run_setup(tmp_path, me)
    kept = t["real"] / "kept.log"
    kept.write_text("x\n", encoding="utf-8")
    paths = {"access": [str(t["real"] / "gone.log"), str(kept)], "default": []}
    result = _single_task_run(tmp_path, LOG_SETFACL_NAME, {"ostack_log_acl_paths": paths})()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"user:{me}:r--" in _entries(kept)
    # A path that became a symlink since getfacl: setfacl --physical refuses
    # it, the target outside the tree is unchanged and the task fails.
    target_before = _getfacl(t["target"])
    link = t["real"] / "link.log"
    assert link.is_symlink()
    paths = {"access": [str(link)], "default": []}
    result = _single_task_run(tmp_path, LOG_SETFACL_NAME, {"ostack_log_acl_paths": paths})()
    assert result.returncode != 0, result.stdout
    assert _getfacl(t["target"]) == target_before
    # Check mode never runs setfacl.
    paths = {"access": [str(kept)], "default": [str(t["sub"])]}
    for name in (LOG_SETFACL_NAME, LOG_SETFACL_DEFAULT_NAME):
        before = _getfacl(t["root"])
        check = _single_task_run(tmp_path, name, {"ostack_log_acl_paths": paths})("--check")
        assert check.returncode == 0, check.stdout + check.stderr
        assert not _ran(_task_section(check.stdout, name)), check.stdout
        assert _getfacl(t["root"]) == before


def _render_playbook(tmp_path: Path) -> Path:
    key = _one("ansible.builtin.copy", "dest", _ref("ostack_key_file"))
    sudoers = _one("ansible.builtin.copy", "dest", _ref("ostack_sudoers_file"))
    play = {
        "name": "render",
        "hosts": "localhost",
        "gather_facts": False,
        "vars_files": [str(VARS_FILE)],
        "vars": {"ostack_agent_addr": "192.0.2.10", "ostack_agent_pubkey": _fake_key()},
        "tasks": [
            {
                "ansible.builtin.copy": {
                    "content": _body(task)["content"],
                    "dest": str(tmp_path / name),
                    "mode": "0600",
                }
            }
            for name, task in (("key", key), ("sudoers", sudoers))
        ],
    }
    path = tmp_path / "render.yml"
    path.write_text(yaml.safe_dump([play]), encoding="utf-8")
    return path


@pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not found")
def test_ansible_renders_key_and_sudoers_like_python(tmp_path: Path) -> None:
    # Renders the exact content expressions of install.yml with real Ansible,
    # writing only into tmp_path on localhost.
    env = dict(os.environ)
    env.update(
        {
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "tmp"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "tmp"),
            "ANSIBLE_NOCOLOR": "1",
        }
    )
    argv = [
        str(shutil.which("ansible-playbook")),
        "-i",
        "localhost,",
        "-c",
        "local",
        str(_render_playbook(tmp_path)),
    ]
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        argv, capture_output=True, text=True, timeout=180, check=False, env=env
    )
    assert result.returncode == 0, result.stdout + result.stderr
    v = _vars()
    key = (tmp_path / "key").read_text(encoding="utf-8")
    assert key == _render_key(v, "192.0.2.10", _fake_key())
    assert (tmp_path / "sudoers").read_text(encoding="utf-8") == _render_sudoers(v)


# --- 5d. install.yml part 3a: sshd Match block (INSTALL.md step 4) ----------

SSHD_CONFIG = _ref("ostack_sshd_config")
ROOT_SPEC = "user=root,host={{ ostack_sshd_check_host }},addr={{ ostack_agent_addr }}"
RO_SPEC = "user={{ ostack_ro_user }},host={{ ostack_sshd_check_host }},addr={{ ostack_agent_addr }}"
BLOCK = "{{ ostack_sshd_match_lines | join('\n') }}"
BACKUP_FILE = "{{ ostack_sshd_backup }}"
HAS_BACKUP = "ostack_sshd_backup | length > 0"
NO_BACKUP = "ostack_sshd_backup | length == 0"
RO_WHEN = "not ansible_check_mode or not ostack_sshd_changed | bool"
SCAN_ARGS = "ostack_sshd_scan(ostack_sshd_match_lines, ostack_sshd_marker, ostack_ro_user)"
ADOPT_ARGS = "ostack_sshd_adopt(ostack_sshd_match_lines, ostack_sshd_marker, ostack_ro_user)"
ADOPT_NAME = "Replace the unmarked Match block by the marked block"
REREAD_NAME = "Read sshd_config again before the adoption"
REREAD_STOP_NAME = "Stop when sshd_config changed since the start of the play (adoption)"
REREAD_MSG = (
    "sshd_config changed since the start of the play; it was not written and "
    "sshd was not reloaded. Run the playbook again."
)
BLOCK_NAME = "Add the Match block at the end of sshd_config"
UNADOPTABLE_NAME = "Refuse a Match block of the read-only user that cannot be adopted"
WILDCARD_NAME = "Warn about earlier Match blocks that may apply to the read-only user"
WILDCARD_COUNT = "{{ ostack_sshd_plan.wildcard | int }}"
WILDCARD_MSG = (
    "sshd_config has " + WILDCARD_COUNT + " earlier Match block(s) "
    '("Match all" or "Match User" with a wildcard pattern) that can also apply to '
    "the read-only user. The installer goes on; the sshd -T check of the read-only "
    "user after the reload decides whether its settings are right."
)
LAST_BLOCK_CHANGED_MSG = (
    "The Match block is not the last block of sshd_config (another line follows "
    "it, it is there twice, or another Match block names the read-only user). "
    "sshd_config was restored from the backup; sshd was not reloaded."
)
LAST_BLOCK_UNCHANGED_MSG = (
    "The Match block is not the last block of sshd_config (another line follows "
    "it, it is there twice, or another Match block names the read-only user). "
    "This run did not change sshd_config and did not reload sshd; move the block "
    "to the end of sshd_config by hand."
)
FILTER_PLUGINS = NODE_WRAPPER / "filter_plugins"
# (module, register or None, name fragment) of the read-only sshd_config
# checks that run right after the input validation, before any change.
SSHD_PRECHECK_SEQUENCE = (
    ("ansible.builtin.slurp", "ostack_sshd_config_before", "Read sshd_config"),
    ("ansible.builtin.assert", None, "Include"),
    ("ansible.builtin.set_fact", None, "Classify the Match blocks"),
    ("ansible.builtin.assert", None, "cannot be adopted"),
    ("ansible.builtin.debug", None, "Warn about earlier Match blocks"),
)
# (module, register or None, name fragment) of every step 4 task, in order.
SSHD_SEQUENCE = (
    (SSHD_T_MODULE, "ostack_sshd_root_before", "root before"),
    ("ansible.builtin.slurp", "ostack_sshd_config_adopt_check", "again before the adoption"),
    ("ansible.builtin.assert", None, "changed since the start of the play (adoption)"),
    ("ansible.builtin.copy", "ostack_sshd_adopt", "Replace the unmarked Match block"),
    ("ansible.builtin.blockinfile", "ostack_sshd_block", "Add the Match block"),
    ("ansible.builtin.set_fact", None, "Collect the result"),
    ("ansible.builtin.slurp", "ostack_sshd_config_after", "after the change"),
    ("ansible.builtin.set_fact", None, "last block"),
    ("ansible.builtin.copy", None, "not the last block"),
    ("ansible.builtin.assert", None, "last block of sshd_config (changed)"),
    ("ansible.builtin.assert", None, "last block of sshd_config (unchanged)"),
    ("ansible.builtin.meta", None, "Reload sshd"),
    (SSHD_T_MODULE, "ostack_sshd_root_after", "root after"),
    ("ansible.builtin.set_fact", None, "Compare"),
    ("ansible.builtin.copy", None, "global settings changed"),
    ("ansible.builtin.systemd", None, "after the restore"),
    ("ansible.builtin.fail", None, "global settings changed"),
    (SSHD_T_MODULE, "ostack_sshd_ro", "read-only user"),
    ("ansible.builtin.assert", None, "read-only user"),
)


def _is_sshd_t(task: Dict[str, Any]) -> bool:
    """Only "/usr/sbin/sshd -T -C <spec>" with argv, never free-form."""
    body = task.get(SSHD_T_MODULE)
    if not isinstance(body, dict) or set(body) != {"argv"}:
        return False
    argv = body["argv"]
    return (
        isinstance(argv, list)
        and len(argv) == 4
        and argv[:3] == [SSHD_BIN, "-T", "-C"]
        and argv[3] in (ROOT_SPEC, RO_SPEC)
        and task.get("changed_when") is False
        and task.get("check_mode") is False
    )


def _is_sshd_reread(task: Dict[str, Any]) -> bool:
    """The read-only second read of sshd_config right before a write from the first."""
    return (
        _module(task) == "ansible.builtin.slurp"
        and task.get("ansible.builtin.slurp") == {"src": SSHD_CONFIG}
        and str(task.get("register", "")).startswith("ostack_sshd_config_")
        and str(task.get("register", "")).endswith("_check")
        and task.get("changed_when") is False
        and task.get("check_mode") is False
    )


def _writes_from_first_read(tasks: List[Dict[str, Any]]) -> List[int]:
    """Indexes of the copy tasks that write sshd_config from the first slurp."""
    return [
        i
        for i, t in enumerate(tasks)
        if _module(t) == "ansible.builtin.copy"
        and t["ansible.builtin.copy"].get("dest") == SSHD_CONFIG
        and "ostack_sshd_config_before" in str(t["ansible.builtin.copy"])
    ]


def assert_reread_before_writes(tasks: List[Dict[str, Any]]) -> int:
    """Every copy of sshd_config from the first read follows a re-read and its check.

    Shared with test_uninstall_playbook.py. Returns the number of such writes.
    """
    assert "{{" not in REREAD_MSG and "INSTALL" not in REREAD_MSG
    writes = _writes_from_first_read(tasks)
    for index in writes:
        copy = tasks[index]
        assert index >= 2, copy
        reread, stop = tasks[index - 2], tasks[index - 1]
        assert _is_sshd_reread(reread), reread
        assert set(reread) == {
            "name",
            "ansible.builtin.slurp",
            "register",
            "changed_when",
            "check_mode",
            "when",
        }
        assert set(stop) == {"name", "ansible.builtin.assert", "when"}
        # Byte-for-byte: the base64 text of both reads, not decoded text.
        assert stop["ansible.builtin.assert"] == {
            "that": [f"{reread['register']}.content == ostack_sshd_config_before.content"],
            "fail_msg": REREAD_MSG,
            "quiet": True,
        }
        # Same condition as the write, so the check runs exactly when it does.
        assert reread["when"] == stop["when"] == copy["when"], copy
    return len(writes)


def _sshd_t_tasks() -> List[Dict[str, Any]]:
    return [t for t in _sshd_tasks() if _module(t) == SSHD_T_MODULE]


RO_CHECK_NAME = "Verify the forced command and key file of the read-only user"


def _sshd_precheck_tasks() -> List[Dict[str, Any]]:
    """Read-only sshd_config checks: the first tasks after the input validation."""
    tasks = _node_tasks()
    return tasks[: len(SSHD_PRECHECK_SEQUENCE)]


def _sshd_tasks() -> List[Dict[str, Any]]:
    """Step 4 tasks: after the sudoers task up to the ostack-ro sshd -T check."""
    tasks = _tasks()
    sudoers = _one("ansible.builtin.copy", "dest", _ref("ostack_sudoers_file"))
    (ro_check,) = [t for t in tasks if t["name"] == RO_CHECK_NAME]
    return tasks[tasks.index(sudoers) + 1 : tasks.index(ro_check) + 1]


def _verify_tasks() -> List[Dict[str, Any]]:
    """Step 7 tasks: everything after the ostack-ro sshd -T check."""
    tasks = _tasks()
    (ro_check,) = [t for t in tasks if t["name"] == RO_CHECK_NAME]
    return tasks[tasks.index(ro_check) + 1 :]


def _sshd_task(name: str) -> Dict[str, Any]:
    found = [t for t in _sshd_precheck_tasks() + _sshd_tasks() if t["name"] == name]
    assert len(found) == 1, name
    return found[0]


def _root_settings(lines: List[str], keys: List[str]) -> List[str]:
    # Python equivalent of select('match', '(?:' ~ keys | join('|') ~ ') ').
    regex = "(?:" + "|".join(keys) + ") "
    return [line for line in lines if re.match(regex, line)]


def _ro_expected(v: Dict[str, Any]) -> List[str]:
    # Python equivalent of ostack_sshd_ro_lines / ostack_sshd_ro_expected.
    regex = "(?i)(?:" + "|".join(v["ostack_sshd_ro_check_keys"]) + ") "
    lines = [line.strip() for line in v["ostack_sshd_match_lines"]]
    lines = [line for line in lines if re.match(regex, line)]
    return [line.split(" ", 1)[0].lower() + " " + line.split(" ", 1)[1] for line in lines]


def _marker(v: Dict[str, Any], mark: str) -> str:
    return v["ostack_sshd_marker"].replace("{mark}", mark)


def _rendered_block(v: Dict[str, Any]) -> str:
    lines = [_marker(v, "BEGIN"), *v["ostack_sshd_match_lines"], _marker(v, "END")]
    return "\n".join(lines) + "\n"


def test_sshd_vars_match_install_doc() -> None:
    v = _vars()
    step4 = _doc_section("## 4. Enforce it in sshd", "### Overcloud deploy")
    assert v["ostack_sshd_config"] == "/etc/ssh/sshd_config"
    assert f"`{v['ostack_sshd_config']}`" in step4
    assert v["ostack_sshd_service"] == "sshd"
    assert f"systemctl reload {v['ostack_sshd_service']}" in step4
    assert f"{SSHD_BIN.rsplit('/', 1)[-1]} -t && systemctl reload" in step4
    host, addr = v["ostack_sshd_check_host"], "192.0.2.10"
    assert host == "agent"
    # Root: the global settings grep plus the AcceptEnv check.
    root = re.search(
        rf"^sshd -T -C user=root,host={host},addr={addr} \| grep -Ei '([a-z0-9|]+)'$",
        step4,
        re.MULTILINE,
    )
    assert root is not None
    accept = f"sshd -T -C user={v['ostack_ro_user']},host={host},addr={addr} | grep -i acceptenv"
    assert accept in step4
    assert v["ostack_sshd_root_keys"] == root.group(1).split("|") + ["acceptenv"]
    assert v["ostack_sshd_root_keys"] == [
        "passwordauthentication",
        "permitrootlogin",
        "banner",
        "x11forwarding",
        "acceptenv",
    ]
    ro = re.search(
        rf"^sshd -T -C user={v['ostack_ro_user']},host={host},addr={addr} "
        r"\| grep -Ei '([a-z0-9|]+)'$",
        step4,
        re.MULTILINE,
    )
    assert ro is not None
    assert v["ostack_sshd_ro_check_keys"] == ro.group(1).split("|")


def test_sshd_ro_expected_lines_come_from_the_block() -> None:
    v = _vars()
    expected = _ro_expected(v)
    assert expected == [
        f"authorizedkeysfile {v['ostack_keys_dir']}/%u",
        f"forcecommand {v['ostack_wrapper_path']}",
    ]
    assert sorted(expected) == [
        "authorizedkeysfile /etc/ssh/authorized_keys/%u",
        "forcecommand /usr/local/bin/ostack-node-wrapper",
    ]
    assert len(expected) == len(v["ostack_sshd_ro_check_keys"])


@pytest.mark.parametrize(
    ("line", "included"),
    (
        ("Include /etc/ssh/sshd_config.d/*.conf", True),
        ("include /etc/ssh/sshd_config.d/*.conf", True),
        ("  INCLUDE /etc/ssh/extra", True),
        ("\tInclude x", True),
        ("# Include /etc/ssh/sshd_config.d/*.conf", False),
        ("IncludeX y", False),
        ("PermitRootLogin no", False),
    ),
)
def test_sshd_include_regex(line: str, included: bool) -> None:
    # Python equivalent of search(regex, multiline=True, ignorecase=True).
    regex = _vars()["ostack_sshd_include_regex"]
    text = "Port 22\n" + line + "\nUsePAM yes\n"
    assert (re.search(regex, text, re.MULTILINE | re.IGNORECASE) is not None) is included


@pytest.mark.parametrize(
    ("before", "after", "changed"),
    (
        (["port 22", "banner none"], ["port 22", "banner none"], False),
        (["port 22", "banner none"], ["port 2222", "banner none"], False),
        (["passwordauthentication no"], ["passwordauthentication yes"], True),
        (["acceptenv LANG", "acceptenv LC_ALL"], ["acceptenv LANG"], True),
        (["banner none"], ["banner /etc/issue"], True),
        (["x11forwarding no"], ["x11forwardingx no", "x11forwarding no"], False),
    ),
)
def test_sshd_root_comparison(before: List[str], after: List[str], changed: bool) -> None:
    keys = _vars()["ostack_sshd_root_keys"]
    assert (_root_settings(after, keys) != _root_settings(before, keys)) is changed


def test_sshd_tasks_sequence() -> None:
    pre = _sshd_precheck_tasks()
    assert [_module(t) for t in pre] == [m for m, _, _ in SSHD_PRECHECK_SEQUENCE]
    for task, (_, register, fragment) in zip(pre, SSHD_PRECHECK_SEQUENCE):
        assert task.get("register") == register, task
        assert fragment in task["name"], task
    # The checks come right after the input validation and before the first
    # task that can change the node (the wrapper copy).
    tasks = _tasks()
    first = tasks.index(pre[0])
    assert all(_is_validation(t) for t in tasks[:first])
    assert tasks[first + len(pre)] == _one("ansible.builtin.copy", "src", WRAPPER_SRC)
    sshd = _sshd_tasks()
    assert [_module(t) for t in sshd] == [m for m, _, _ in SSHD_SEQUENCE]
    for task, (_, register, fragment) in zip(sshd, SSHD_SEQUENCE):
        assert task.get("register") == register, task
        assert fragment in task["name"], task
    # Every sshd_config or sshd mention lives in the sshd tasks.
    for task in _all_tasks():
        if task not in sshd and task not in pre:
            assert "sshd" not in str(task), task
    # The first root sshd -T comes before any change.
    assert sshd.index(_sshd_task(ADOPT_NAME)) == 3
    assert sshd.index(_sshd_task(BLOCK_NAME)) == 4


def test_sshd_t_commands_use_a_fixed_argv() -> None:
    commands = _sshd_t_tasks()
    assert len(commands) == 3
    for task in commands:
        assert _is_sshd_t(task), task
        assert set(task) <= {
            "name",
            "register",
            "changed_when",
            "check_mode",
            "when",
            SSHD_T_MODULE,
        }
    before, after, ro = commands
    assert before[SSHD_T_MODULE]["argv"][3] == ROOT_SPEC
    assert after[SSHD_T_MODULE] == before[SSHD_T_MODULE]
    assert ro[SSHD_T_MODULE]["argv"][3] == RO_SPEC
    assert "when" not in before
    assert after["when"] == NOT_CHECK_MODE
    assert ro["when"] == RO_WHEN


@pytest.mark.parametrize(
    "task",
    (
        {SSHD_T_MODULE: "/usr/sbin/sshd -T", "changed_when": False, "check_mode": False},
        {SSHD_T_MODULE: {"cmd": "/usr/sbin/sshd -T"}, "changed_when": False, "check_mode": False},
        {SSHD_T_MODULE: {"argv": ["/usr/sbin/sshd", "-t"]}, "changed_when": False},
        {SSHD_T_MODULE: {"argv": [SSHD_BIN, "-T", "-C", ROOT_SPEC]}, "check_mode": False},
        {SSHD_T_MODULE: {"argv": [SSHD_BIN, "-T", "-C", ROOT_SPEC]}, "changed_when": False},
        {
            SSHD_T_MODULE: {"argv": ["/bin/sh", "-T", "-C", ROOT_SPEC]},
            "changed_when": False,
            "check_mode": False,
        },
        {
            SSHD_T_MODULE: {"argv": [SSHD_BIN, "-T", "-C", ROOT_SPEC, "-f", "sshd_config.test"]},
            "changed_when": False,
            "check_mode": False,
        },
        {
            SSHD_T_MODULE: {"argv": [SSHD_BIN, "-T", "-C", ROOT_SPEC], "chdir": "/"},
            "changed_when": False,
            "check_mode": False,
        },
    ),
)
def test_sshd_t_rule_rejects(task: Dict[str, Any]) -> None:
    assert not _is_sshd_t(task)


def test_sshd_include_and_last_block_checks() -> None:
    read = _sshd_task("Read sshd_config")
    assert set(read) == {"name", "ansible.builtin.slurp", "register"}
    assert _body(read) == {"src": SSHD_CONFIG}
    assert "when" not in read
    include = _sshd_task("Refuse an sshd_config with an Include line")
    (that,) = _body(include)["that"]
    assert " ".join(that.split()) == (
        "ostack_sshd_config_before.content | b64decode is not "
        "search(ostack_sshd_include_regex, multiline=True, ignorecase=True)"
    )
    assert "when" not in include
    after = _sshd_task("Read sshd_config after the change")
    assert _body(after) == {"src": SSHD_CONFIG}
    assert after["when"] == NOT_CHECK_MODE
    last = _sshd_task("Check that the Match block is the last block of sshd_config")
    expr = " ".join(_body(last)["ostack_sshd_block_last"].split())
    # Line lists, not strings: no escape sequence inside the expression.
    assert "\\" not in expr
    begin = "ostack_sshd_marker | replace('{mark}', 'BEGIN')"
    end = "ostack_sshd_marker | replace('{mark}', 'END')"
    assert expr == (
        "{{ (ostack_sshd_config_after.content | b64decode).rstrip().splitlines() "
        "[-(ostack_sshd_match_lines | length + 2):] "
        f"== [{begin}] + ostack_sshd_match_lines + [{end}] "
        "and (ostack_sshd_config_after.content | b64decode).splitlines() "
        f"| select('equalto', {begin}) | list | length == 1 "
        "and (ostack_sshd_config_after.content | b64decode "
        f"| {SCAN_ARGS}) .unmarked == 0 }}}}"
    )
    assert last["when"] == NOT_CHECK_MODE
    restore = _sshd_task("Restore sshd_config when the Match block is not the last block")
    assert restore["when"] == [NOT_CHECK_MODE, HAS_BACKUP, "not ostack_sshd_block_last | bool"]
    changed = _sshd_task("Verify that the Match block is the last block of sshd_config (changed)")
    same = _sshd_task("Verify that the Match block is the last block of sshd_config (unchanged)")
    for verify in (changed, same):
        assert _body(verify)["that"] == ["ostack_sshd_block_last | bool"]
        assert "{{" not in _body(verify)["fail_msg"]
    # "restored from the backup" only when blockinfile wrote a backup.
    assert changed["when"] == [NOT_CHECK_MODE, HAS_BACKUP]
    assert same["when"] == [NOT_CHECK_MODE, NO_BACKUP]
    assert "restored from the backup" in _body(changed)["fail_msg"]
    assert "restored" not in _body(same)["fail_msg"]
    assert "did not change sshd_config" in _body(same)["fail_msg"]


def test_sshd_scan_and_stop_before_any_change() -> None:
    classify = _sshd_task("Classify the Match blocks of the read-only user in sshd_config")
    assert set(classify) == {"name", "ansible.builtin.set_fact"}
    expr = " ".join(_body(classify)["ostack_sshd_plan"].split())
    assert expr == f"{{{{ ostack_sshd_config_before.content | b64decode | {SCAN_ARGS} }}}}"
    stop = _sshd_task(UNADOPTABLE_NAME)
    assert set(stop) == {"name", "ansible.builtin.assert"}
    assert _body(stop)["that"] == ["ostack_sshd_plan.action in ['blockinfile', 'adopt']"]
    assert _body(stop)["quiet"] is True
    msg = " ".join(_body(stop)["fail_msg"].split())
    assert "{{" not in msg
    assert "Match block of the read-only user without the installer markers" in msg
    assert "Nothing was changed on this node" in msg
    assert "INSTALL.md" in msg
    # The filter plugin sits next to the playbooks, where Ansible finds it.
    assert (FILTER_PLUGINS / "ostack_sshd.py").is_file()


def test_sshd_wildcard_warning_only_reports_the_count() -> None:
    pre = _sshd_precheck_tasks()
    warn = _sshd_task(WILDCARD_NAME)
    # Right after the stop on an unadoptable block, before any change.
    assert pre.index(warn) == pre.index(_sshd_task(UNADOPTABLE_NAME)) + 1
    assert set(warn) == {"name", "ansible.builtin.debug", "changed_when", "when"}
    assert warn["when"] == "ostack_sshd_plan.wildcard | int > 0"
    assert warn["changed_when"] is False
    assert _body(warn) == {"msg": WILDCARD_MSG}
    # No sshd_config text in the message, only the count.
    assert WILDCARD_MSG.count("{{") == 1
    assert "ostack_sshd_config" not in WILDCARD_MSG


def test_sshd_last_block_messages_are_unchanged_by_the_rewrap() -> None:
    changed = _sshd_task("Verify that the Match block is the last block of sshd_config (changed)")
    same = _sshd_task("Verify that the Match block is the last block of sshd_config (unchanged)")
    assert _body(changed)["fail_msg"] == LAST_BLOCK_CHANGED_MSG
    assert _body(same)["fail_msg"] == LAST_BLOCK_UNCHANGED_MSG


@pytest.mark.parametrize("name", ("install.yml", "uninstall.yml"))
def test_playbook_lines_are_at_most_100_characters(name: str) -> None:
    text = (NODE_WRAPPER / name).read_text(encoding="utf-8")
    long_lines = [i for i, line in enumerate(text.splitlines(), 1) if len(line) > 100]
    assert long_lines == [], (name, long_lines)


def test_sshd_adopt_copy() -> None:
    adopt = _sshd_task(ADOPT_NAME)
    content = " ".join(_body(adopt)["content"].split())
    assert content == f"{{{{ ostack_sshd_config_before.content | b64decode | {ADOPT_ARGS} }}}}"
    assert {k: v for k, v in _body(adopt).items() if k != "content"} == {
        "dest": SSHD_CONFIG,
        "backup": True,
        "validate": f"{SSHD_BIN} -t -f %s",
    }
    assert adopt["notify"] == "Reload sshd"
    assert adopt["when"] == "ostack_sshd_plan.action == 'adopt'"
    collect = _sshd_task("Collect the result of the sshd_config change")
    body = {k: " ".join(v.split()) for k, v in _body(collect).items()}
    assert body == {
        "ostack_sshd_changed": "{{ ostack_sshd_adopt is changed or ostack_sshd_block is changed }}",
        "ostack_sshd_backup": (
            "{{ ostack_sshd_adopt.backup_file "
            "| default(ostack_sshd_block.backup_file | default('')) }}"
        ),
    }
    assert "when" not in collect


def test_sshd_adopt_is_preceded_by_a_second_read() -> None:
    # M5.1 R3-4 follow-up a: the adoption writes the text of the first read,
    # so a second read right before it stops the play on any change.
    assert assert_reread_before_writes(_tasks()) == 1
    reread = _sshd_task(REREAD_NAME)
    assert reread["register"] == "ostack_sshd_config_adopt_check"
    assert reread["when"] == _sshd_task(ADOPT_NAME)["when"]
    assert _sshd_task(REREAD_STOP_NAME)["when"] == "ostack_sshd_plan.action == 'adopt'"
    assert "Run the playbook again" in REREAD_MSG


def test_sshd_blockinfile_and_handler() -> None:
    block = _sshd_task(BLOCK_NAME)
    assert _body(block) == {
        "path": SSHD_CONFIG,
        "block": BLOCK,
        "marker": _ref("ostack_sshd_marker"),
        "insertafter": "EOF",
        "backup": True,
        "validate": f"{SSHD_BIN} -t -f %s",
    }
    assert block["notify"] == "Reload sshd"
    assert block["when"] == "ostack_sshd_plan.action == 'blockinfile'"
    play = _node_play()
    assert play["handlers"] == [
        {
            "name": "Reload sshd",
            "ansible.builtin.systemd": {"name": _ref("ostack_sshd_service"), "state": "reloaded"},
        }
    ]
    notifying = [t for t in _tasks() if "notify" in t]
    assert notifying == [_sshd_task(ADOPT_NAME), block]
    flush = _sshd_task("Reload sshd now")
    assert flush == {"name": "Reload sshd now", "ansible.builtin.meta": "flush_handlers"}
    v = _vars()
    assert "{mark}" in v["ostack_sshd_marker"] and v["ostack_sshd_marker"].startswith("# ")


def test_sshd_restore_after_root_change() -> None:
    compare = _sshd_task("Compare the global sshd settings of root before and after")
    expr = " ".join(_body(compare)["ostack_sshd_root_changed"].split())
    select = "| select('match', '(?:' ~ ostack_sshd_root_keys | join('|') ~ ') ') | list)"
    assert expr == (
        f"{{{{ (ostack_sshd_root_after.stdout_lines {select} "
        f"!= (ostack_sshd_root_before.stdout_lines {select} }}}}"
    )
    assert compare["when"] == NOT_CHECK_MODE
    changed = "ostack_sshd_root_changed | bool"
    restore = _sshd_task("Restore sshd_config when the global settings changed")
    reload = _sshd_task("Reload sshd after the restore")
    stop = _sshd_task("Stop when the global settings changed")
    for task in (restore, reload):
        assert task["when"] == [NOT_CHECK_MODE, HAS_BACKUP, changed]
    assert stop["when"] == [NOT_CHECK_MODE, changed]
    assert _body(reload) == {"name": _ref("ostack_sshd_service"), "state": "reloaded"}
    for task in (
        restore,
        _sshd_task("Restore sshd_config when the Match block is not the last block"),
    ):
        # Same file back from the blockinfile backup; owner and mode untouched.
        assert _body(task) == {"src": BACKUP_FILE, "dest": SSHD_CONFIG, "remote_src": True}
    assert "{{" not in _body(stop)["msg"]


def test_sshd_ro_check() -> None:
    verify = _sshd_task("Verify the forced command and key file of the read-only user")
    assert _body(verify)["that"] == [
        "ostack_sshd_ro_expected | length == ostack_sshd_ro_check_keys | length",
        "ostack_sshd_ro_expected is subset(ostack_sshd_ro.stdout_lines)",
    ]
    assert verify["when"] == RO_WHEN
    assert set(verify["vars"]) == {"ostack_sshd_ro_lines", "ostack_sshd_ro_expected"}
    assert "ostack_sshd_match_lines" in verify["vars"]["ostack_sshd_ro_lines"]


def test_sshd_rendered_block_matches_install_doc() -> None:
    v = _vars()
    step4 = _doc_section("## 4. Enforce it in sshd", "## 5. ")
    (doc_block,) = [b for b in _text_blocks(step4) if b.startswith("Match ")]
    rendered = _rendered_block(v)
    assert rendered.split("\n")[1:-2] == doc_block.rstrip("\n").split("\n")
    assert "\\n" not in rendered


def _sshd_env(tmp_path: Path) -> Dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "tmp"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "tmp"),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_FILTER_PLUGINS": str(FILTER_PLUGINS),
        }
    )
    return env


def _sshd_run(tmp_path: Path, tasks: List[Dict[str, Any]], extra: Dict[str, Any]) -> Any:
    """Runs the given step 4 tasks on localhost against files in tmp_path."""
    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible-playbook not found")
    play = {
        "name": "sshd",
        "hosts": "localhost",
        "gather_facts": False,
        "vars_files": [str(VARS_FILE)],
        "tasks": tasks,
    }
    path = tmp_path / "sshd.yml"
    path.write_text(yaml.safe_dump([play]), encoding="utf-8")
    argv = [
        str(shutil.which("ansible-playbook")),
        "-i",
        "localhost,",
        "-c",
        "local",
        "-e",
        json.dumps(extra),
        str(path),
    ]

    def run(*more: str) -> subprocess.CompletedProcess:
        return _run(argv + list(more), _sshd_env(tmp_path))

    return run


def _block_tasks() -> List[Dict[str, Any]]:
    """sshd_config checks, adopt/blockinfile and the last-block check, without sshd."""
    tasks = []
    for task in _sshd_precheck_tasks() + _sshd_tasks():
        if _module(task) in (SSHD_T_MODULE, "ansible.builtin.meta"):
            continue
        if task["name"] == "Compare the global sshd settings of root before and after":
            break
        task = dict(task)
        if task["name"] in (ADOPT_NAME, BLOCK_NAME):
            # No sshd -t validation and no reload handler on the test host.
            body = dict(_body(task))
            del body["validate"]
            task[_module(task)] = body
            del task["notify"]
        tasks.append(task)
    assert len(tasks) == 15
    return tasks


SSHD_CONFIG_SAMPLE = "# sample\nPort 22\nPasswordAuthentication no\nUsePAM yes\n"


def test_sshd_block_is_appended_once_at_the_end(tmp_path: Path) -> None:
    config = tmp_path / "sshd_config"
    config.write_text(SSHD_CONFIG_SAMPLE, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    check = run("--check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert config.read_text(encoding="utf-8") == SSHD_CONFIG_SAMPLE
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert _changed(first.stdout) == 1, first.stdout
    content = config.read_text(encoding="utf-8")
    assert content == SSHD_CONFIG_SAMPLE + _rendered_block(_vars())
    assert "\\n" not in content
    backups = [p for p in tmp_path.iterdir() if p.name.startswith("sshd_config.")]
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == SSHD_CONFIG_SAMPLE
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    assert _changed(second.stdout) == 0, second.stdout
    again = run("--check")
    assert again.returncode == 0, again.stdout + again.stderr
    assert _changed(again.stdout) == 0, again.stdout
    assert config.read_text(encoding="utf-8") == content


@pytest.mark.parametrize("line", ("Include /etc/ssh/sshd_config.d/*.conf", "  include extra"))
def test_sshd_include_stops_before_any_change(tmp_path: Path, line: str) -> None:
    config = tmp_path / "sshd_config"
    original = SSHD_CONFIG_SAMPLE + line + "\n"
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    for args in (("--check",), ()):
        result = run(*args)
        assert result.returncode != 0
        assert "has an Include line" in result.stdout, result.stdout
        assert "Add the Match block" not in result.stdout
        assert config.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("sshd_config")) == [
        "sshd_config"
    ]


def test_sshd_block_not_last_is_restored(tmp_path: Path) -> None:
    v = _vars()
    config = tmp_path / "sshd_config"
    # An older block in the middle, followed by a global setting.
    old = "\n".join([_marker(v, "BEGIN"), "Match User ostack-ro", _marker(v, "END")])
    original = SSHD_CONFIG_SAMPLE + old + "\nBanner none\n"
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    result = run()
    assert result.returncode != 0
    assert "is not the last block" in result.stdout, result.stdout
    assert "restored from the backup" in result.stdout, result.stdout
    assert config.read_text(encoding="utf-8") == original


def test_sshd_block_not_last_and_unchanged_is_not_called_restored(tmp_path: Path) -> None:
    # The current block is already there but a line follows it: blockinfile
    # changes nothing and writes no backup, so nothing was restored.
    v = _vars()
    config = tmp_path / "sshd_config"
    original = SSHD_CONFIG_SAMPLE + _rendered_block(v) + "Banner none\n"
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    result = run()
    assert result.returncode != 0
    assert "is not the last block" in result.stdout, result.stdout
    assert "did not change sshd_config" in result.stdout, result.stdout
    assert "restored" not in result.stdout, result.stdout
    assert _changed(result.stdout) == 0, result.stdout
    assert config.read_text(encoding="utf-8") == original
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("sshd_config")) == [
        "sshd_config"
    ]


def _manual_block(v: Dict[str, Any]) -> str:
    """The block of INSTALL.md step 4 as appended by hand, without markers."""
    return "\n".join(v["ostack_sshd_match_lines"]) + "\n"


def _sshd_files(tmp_path: Path) -> List[str]:
    return sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("sshd_config"))


@pytest.mark.parametrize("tail", ("", "\n\n"))
def test_sshd_manual_block_is_adopted(tmp_path: Path, tail: str) -> None:
    v = _vars()
    config = tmp_path / "sshd_config"
    original = SSHD_CONFIG_SAMPLE + "\n" + _manual_block(v) + tail
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    # --check --diff shows the adoption, changes nothing, and no task fails.
    check = run("--check", "--diff")
    assert check.returncode == 0, check.stdout + check.stderr
    assert _changed(check.stdout) == 1, check.stdout
    assert "+" + _marker(v, "BEGIN") in check.stdout, check.stdout
    assert "+" + _marker(v, "END") in check.stdout, check.stdout
    assert config.read_text(encoding="utf-8") == original
    assert _sshd_files(tmp_path) == ["sshd_config"]
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert _changed(first.stdout) == 1, first.stdout
    adopted = SSHD_CONFIG_SAMPLE + "\n" + _rendered_block(v)
    assert config.read_text(encoding="utf-8") == adopted
    assert adopted.count("Match User ostack-ro") == 1
    backups = [p for p in tmp_path.iterdir() if p.name.startswith("sshd_config.")]
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == original
    # Idempotent: the marked block is now kept by blockinfile.
    for args in ((), ("--check", "--diff")):
        again = run(*args)
        assert again.returncode == 0, again.stdout + again.stderr
        assert _changed(again.stdout) == 0, again.stdout
    assert config.read_text(encoding="utf-8") == adopted
    assert len(_sshd_files(tmp_path)) == 2


def test_sshd_manual_block_with_old_comment_is_adopted(tmp_path: Path) -> None:
    # M5.1 R3-5: the old comment line right above the manual block goes too.
    v = _vars()
    config = tmp_path / "sshd_config"
    comment = "# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)\n"
    original = SSHD_CONFIG_SAMPLE + "\n" + comment + _manual_block(v)
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    check = run("--check", "--diff")
    assert check.returncode == 0, check.stdout + check.stderr
    assert "-" + comment.rstrip("\n") in check.stdout, check.stdout
    assert config.read_text(encoding="utf-8") == original
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert _changed(first.stdout) == 1, first.stdout
    adopted = SSHD_CONFIG_SAMPLE + "\n" + _rendered_block(v)
    assert config.read_text(encoding="utf-8") == adopted
    again = run()
    assert again.returncode == 0, again.stdout + again.stderr
    assert _changed(again.stdout) == 0, again.stdout
    assert config.read_text(encoding="utf-8") == adopted


def test_sshd_wildcard_match_block_only_warns(tmp_path: Path) -> None:
    # M5.1 R3-4b: an earlier "Match all" block may apply to the read-only
    # user; the play warns with the count only and goes on.
    v = _vars()
    config = tmp_path / "sshd_config"
    body_line = "Banner /etc/issue.sample"
    original = SSHD_CONFIG_SAMPLE + "Match all\n    " + body_line + "\n"
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    # The debug output shows the message as a JSON string.
    expected = json.dumps(WILDCARD_MSG.replace(WILDCARD_COUNT, "1"))
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert _ran(_task_section(first.stdout, WILDCARD_NAME)), first.stdout
    assert expected in first.stdout, first.stdout
    assert body_line not in _task_section(first.stdout, WILDCARD_NAME)
    assert _changed(first.stdout) == 1, first.stdout
    assert config.read_text(encoding="utf-8") == original + _rendered_block(v)
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    assert expected in second.stdout, second.stdout
    assert _changed(second.stdout) == 0, second.stdout
    # Without such a block the warning is skipped.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "sshd_config").write_text(SSHD_CONFIG_SAMPLE, encoding="utf-8")
    result = _sshd_run(plain, _block_tasks(), {"ostack_sshd_config": str(plain / "sshd_config")})()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not _ran(_task_section(result.stdout, WILDCARD_NAME)), result.stdout


CHANGED_LINE = "# changed during the play"


def changing_task(config_var: str = "ostack_sshd_config") -> Dict[str, Any]:
    """Test-only task: another writer appends one line to sshd_config.

    Shared with test_uninstall_playbook.py; it never runs in a playbook.
    """
    return {
        "name": "Test only - another writer changes sshd_config",
        "ansible.builtin.lineinfile": {
            "path": "{{ " + config_var + " }}",
            "line": CHANGED_LINE,
            "insertafter": "EOF",
        },
    }


def with_task_before(
    tasks: List[Dict[str, Any]], name: str, extra: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """The given tasks with extra inserted right before the task with that name."""
    (index,) = [i for i, t in enumerate(tasks) if t["name"] == name]
    return tasks[:index] + [extra] + tasks[index:]


def test_sshd_adopt_stops_when_sshd_config_changed_during_the_play(tmp_path: Path) -> None:
    v = _vars()
    config = tmp_path / "sshd_config"
    original = SSHD_CONFIG_SAMPLE + "\n" + _manual_block(v)
    config.write_text(original, encoding="utf-8")
    tasks = with_task_before(_block_tasks(), REREAD_NAME, changing_task())
    result = _sshd_run(tmp_path, tasks, {"ostack_sshd_config": str(config)})()
    assert result.returncode != 0, result.stdout
    assert REREAD_MSG in " ".join(result.stdout.split()), result.stdout
    # The change of the other writer stays; no adoption, no backup.
    assert config.read_text(encoding="utf-8") == original + CHANGED_LINE + "\n"
    assert _sshd_files(tmp_path) == ["sshd_config"]
    assert f"TASK [{ADOPT_NAME}]" not in result.stdout
    assert f"TASK [{BLOCK_NAME}]" not in result.stdout


@pytest.mark.parametrize(
    "comment", ("", "# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)\n")
)
def test_sshd_adopt_keeps_jinja_like_text(tmp_path: Path, comment: str) -> None:
    # Jinja syntax in sshd_config is plain text: never rendered (no "49").
    v = _vars()
    config = tmp_path / "sshd_config"
    jinja = "# note {{ 7*7 }} {% raw %} {#\n"
    original = SSHD_CONFIG_SAMPLE + jinja + "\n" + comment + _manual_block(v)
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    check = run("--check", "--diff")
    assert check.returncode == 0, check.stdout + check.stderr
    assert _changed(check.stdout) == 1, check.stdout
    assert config.read_text(encoding="utf-8") == original
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert _changed(first.stdout) == 1, first.stdout
    adopted = config.read_text(encoding="utf-8")
    assert adopted == SSHD_CONFIG_SAMPLE + jinja + "\n" + _rendered_block(v)
    assert "49" not in adopted
    again = run()
    assert again.returncode == 0, again.stdout + again.stderr
    assert _changed(again.stdout) == 0, again.stdout
    assert config.read_text(encoding="utf-8") == adopted


def _unadoptable_samples() -> List[str]:
    v = _vars()
    manual = _manual_block(v)
    marked = _rendered_block(v)
    return [
        # Different lines.
        SSHD_CONFIG_SAMPLE + manual.replace("    PermitUserRC no\n", ""),
        SSHD_CONFIG_SAMPLE + manual + "    Banner none\n",
        # Not the last block.
        SSHD_CONFIG_SAMPLE + manual + "Match User backup\n    X11Forwarding no\n",
        manual + SSHD_CONFIG_SAMPLE,
        # Twice.
        SSHD_CONFIG_SAMPLE + manual + manual,
        # Marked and unmarked.
        SSHD_CONFIG_SAMPLE + marked + manual,
        SSHD_CONFIG_SAMPLE + manual.replace("Match", "Match User backup\nMatch", 1) + marked,
    ]


@pytest.mark.parametrize("index", range(len(_unadoptable_samples())))
def test_sshd_unadoptable_block_stops_before_any_change(tmp_path: Path, index: int) -> None:
    config = tmp_path / "sshd_config"
    original = _unadoptable_samples()[index]
    config.write_text(original, encoding="utf-8")
    run = _sshd_run(tmp_path, _block_tasks(), {"ostack_sshd_config": str(config)})
    for args in (("--check", "--diff"), ()):
        result = run(*args)
        assert result.returncode != 0
        assert "that the installer cannot adopt" in result.stdout, result.stdout
        assert "Nothing was changed on this node" in result.stdout, result.stdout
        assert ADOPT_NAME not in result.stdout
        assert BLOCK_NAME not in result.stdout
        assert _changed(result.stdout) == 0, result.stdout
        assert config.read_text(encoding="utf-8") == original
    assert _sshd_files(tmp_path) == ["sshd_config"]


def test_sshd_last_block_check_counts_unmarked_blocks(tmp_path: Path) -> None:
    # Defence in depth: the check after the change also refuses an unmarked
    # block that would have slipped through (here injected after the plan).
    v = _vars()
    config = tmp_path / "sshd_config"
    original = SSHD_CONFIG_SAMPLE + _manual_block(v) + _rendered_block(v)
    config.write_text(original, encoding="utf-8")
    tasks = [
        t
        for t in _block_tasks()
        if t["name"] not in (UNADOPTABLE_NAME, ADOPT_NAME, BLOCK_NAME)
        and "Classify" not in t["name"]
    ]
    extra = {
        "ostack_sshd_config": str(config),
        "ostack_sshd_plan": {"action": "blockinfile", "wildcard": 0},
        "ostack_sshd_adopt": {"changed": False, "skipped": True},
        "ostack_sshd_block": {"changed": False},
    }
    result = _sshd_run(tmp_path, tasks, extra)()
    assert result.returncode != 0
    assert "another Match block names the read-only user" in result.stdout, result.stdout
    assert config.read_text(encoding="utf-8") == original


def _compare_tasks() -> List[Dict[str, Any]]:
    """Comparison and restore tasks; the systemd reload becomes a debug task."""
    names = (
        "Compare the global sshd settings of root before and after",
        "Restore sshd_config when the global settings changed",
        "Reload sshd after the restore",
        "Stop when the global settings changed",
    )
    tasks = []
    for name in names:
        task = dict(_sshd_task(name))
        if _module(task) == "ansible.builtin.systemd":
            del task["ansible.builtin.systemd"]
            task["ansible.builtin.debug"] = {"msg": "fake sshd reload"}
        tasks.append(task)
    return tasks


@pytest.mark.parametrize(
    ("before", "after", "backup", "restored", "fails"),
    (
        (["port 22", "banner none"], ["port 22", "banner none"], True, False, False),
        (["port 22", "banner none"], ["port 2222", "banner none"], True, False, False),
        (["passwordauthentication no"], ["passwordauthentication yes"], True, True, True),
        (["acceptenv LANG LC_*"], ["acceptenv LANG LC_* BASH_ENV"], True, True, True),
        (["passwordauthentication no"], ["passwordauthentication yes"], False, False, True),
        (["banner none"], ["banner none"], False, False, False),
    ),
)
def test_sshd_root_comparison_with_ansible(
    tmp_path: Path, before: List[str], after: List[str], backup: bool, restored: bool, fails: bool
) -> None:
    config = tmp_path / "sshd_config"
    config.write_text("new\n", encoding="utf-8")
    saved = tmp_path / "sshd_config.backup"
    saved.write_text("old\n", encoding="utf-8")
    extra = {
        "ostack_sshd_config": str(config),
        "ostack_sshd_root_before": {"stdout_lines": before},
        "ostack_sshd_root_after": {"stdout_lines": after},
        "ostack_sshd_backup": str(saved) if backup else "",
    }
    result = _sshd_run(tmp_path, _compare_tasks(), extra)()
    assert (result.returncode != 0) is fails, result.stdout + result.stderr
    assert config.read_text(encoding="utf-8") == ("old\n" if restored else "new\n")
    assert ("fake sshd reload" in result.stdout) is restored
    if fails:
        assert "global sshd settings of other users changed" in result.stdout
        assert "passwordauthentication" not in result.stdout.split("Stop when")[-1]


@pytest.mark.parametrize(
    ("lines", "ok"),
    (
        (
            [
                "port 22",
                "authorizedkeysfile /etc/ssh/authorized_keys/%u",
                "forcecommand /usr/local/bin/ostack-node-wrapper",
            ],
            True,
        ),
        (["authorizedkeysfile /etc/ssh/authorized_keys/%u"], False),
        (
            [
                "authorizedkeysfile .ssh/authorized_keys",
                "forcecommand /usr/local/bin/ostack-node-wrapper",
            ],
            False,
        ),
        ([], False),
    ),
)
def test_sshd_ro_check_with_ansible(tmp_path: Path, lines: List[str], ok: bool) -> None:
    task = _sshd_task(RO_CHECK_NAME)
    extra = {"ostack_sshd_ro": {"stdout_lines": lines}, "ostack_sshd_changed": False}
    result = _sshd_run(tmp_path, [task], extra)()
    assert (result.returncode == 0) is ok, result.stdout + result.stderr


# --- 5e. install.yml part 3b: ssh version check, input play -----------------

RUNUSER_BIN = "/usr/sbin/runuser"
ENV_BIN = "/usr/bin/env"
AGENT_PATH = "PATH=/usr/bin:/bin"
# The folded (">-") argv of install.yml, joined with single spaces.
SSH_ARGV = (
    "{{ ['/usr/sbin/runuser', '-u', ostack_agent_user, '--', '/usr/bin/env', '-i',"
    " 'HOME=' ~ ostack_agent_home, 'PATH=/usr/bin:/bin', '/usr/bin/ssh'] + ostack_ssh_options"
    " + ['-l', ostack_ro_user, '--', ostack_node_addr, 'version'] }}"
)
SETUP_RUNTIME_USER = ROOT / "runtime" / "setup-runtime-user.sh"
NODE_ADDR = "{{ ansible_host | default(inventory_hostname) }}"
VERIFY_WHEN = [NOT_CHECK_MODE, "not ostack_skip_ssh_verify"]
SSH_TASK_KEYS = frozenset(
    (
        "name",
        "register",
        "delegate_to",
        "become",
        "become_user",
        "changed_when",
        "failed_when",
        "when",
        SSHD_T_MODULE,
    )
)
GROUP_MSG = "must be one existing, non-empty inventory group name"
SKIP_MSG = "ostack_skip_ssh_verify must be a real boolean"
ADDR_MSG = "of this node must be one host name or"
VERSION_MSG = "did not print the expected wrapper version"
REMINDER = "ssh ostack-ro@<node> version"


def _is_ssh_version(task: Dict[str, Any]) -> bool:
    """Only "runuser -u <agent> -- env -i HOME PATH /usr/bin/ssh ... <node> version" as root."""
    body = task.get(SSHD_T_MODULE)
    return (
        isinstance(body, dict)
        and set(body) == {"argv"}
        and body["argv"] == SSH_ARGV
        and set(task) <= SSH_TASK_KEYS
        and task.get("register") == "ostack_wrapper_version"
        and task.get("delegate_to") == "localhost"
        and task.get("become") is True
        and task.get("become_user") == "root"
        and task.get("changed_when") is False
        and task.get("failed_when") is False
        and task.get("when") == VERIFY_WHEN
    )


def _ssh_task(**changes: Any) -> Dict[str, Any]:
    task: Dict[str, Any] = {
        "name": "ssh",
        SSHD_T_MODULE: {"argv": SSH_ARGV},
        "register": "ostack_wrapper_version",
        "delegate_to": "localhost",
        "become": True,
        "become_user": "root",
        "changed_when": False,
        "failed_when": False,
        "when": list(VERIFY_WHEN),
    }
    for key, value in changes.items():
        if value is None:
            task.pop(key, None)
        else:
            task[key] = value
    return task


def _expected_argv(v: Dict[str, Any], addr: str) -> List[str]:
    # Python equivalent of SSH_ARGV; the part from ssh on is built like rhosp.ssh_argv.
    return [
        RUNUSER_BIN,
        "-u",
        v["ostack_agent_user"],
        "--",
        ENV_BIN,
        "-i",
        "HOME=" + v["ostack_agent_home"],
        AGENT_PATH,
        SSH_BIN,
        *v["ostack_ssh_options"],
        "-l",
        v["ostack_ro_user"],
        "--",
        addr,
        "version",
    ]


def test_ssh_check_vars() -> None:
    v = _vars()
    assert v["ostack_agent_user"] == "ostack-agent"
    # The home is the one setup-runtime-user.sh creates for the agent user.
    setup = SETUP_RUNTIME_USER.read_text(encoding="utf-8")
    user = re.search(r"^readonly AGENT_USER=(\S+)$", setup, re.MULTILINE)
    home = re.search(r"^readonly AGENT_HOME=(\S+)$", setup, re.MULTILINE)
    assert user is not None and user.group(1) == v["ostack_agent_user"]
    assert home is not None and home.group(1) == v["ostack_agent_home"]
    assert v["ostack_agent_home"] == "/home/ostack-agent"
    assert v["ostack_ssh_options"] == list(rhosp.SSH_OPTIONS)
    assert v["ostack_skip_ssh_verify"] is False
    wrapper = WRAPPER.read_text(encoding="utf-8")
    version = re.search(r"^readonly VERSION=(\d+)$", wrapper, re.MULTILINE)
    assert version is not None and version.group(1) == "2"
    echo = re.search(r'^\s*echo "(ostack-node-wrapper) \$VERSION"$', wrapper, re.MULTILINE)
    assert echo is not None
    assert v["ostack_wrapper_version_output"] == f"{echo.group(1)} {version.group(1)}"
    assert v["ostack_wrapper_version_output"] == "ostack-node-wrapper 2"
    # Same argv shape as the agent itself (rhosp.ssh_argv) between "ssh" and
    # the request (the agent never sends "version"; "cp pacemaker" is one).
    node = rhosp.Node(name="node-0", address="192.0.2.21")
    agent = rhosp.ssh_argv(node, v["ostack_ro_user"], "cp pacemaker")
    assert agent[-1] == "cp pacemaker"
    expected = _expected_argv(v, "192.0.2.21")
    assert expected[: expected.index(SSH_BIN)] == [
        RUNUSER_BIN,
        "-u",
        "ostack-agent",
        "--",
        ENV_BIN,
        "-i",
        "HOME=/home/ostack-agent",
        AGENT_PATH,
    ]
    assert expected[expected.index(SSH_BIN) + 1 : -1] == agent[1:-1]


@pytest.mark.parametrize(
    "value",
    (
        "192.0.2.21",
        "node-0.example.com",
        "overcloud-controller-0",
        "Compute-1",
        "a",
        "a" * 63 + ".example.com",
    ),
)
def test_node_addr_accepted(value: str) -> None:
    assert re.fullmatch(_vars()["ostack_node_addr_regex"], value)


@pytest.mark.parametrize(
    "value",
    (
        "-oProxyCommand=x",
        "-node",
        "node 0",
        " node-0",
        "node-0 ",
        "ostack-ro@node-0",
        "node-0:22",
        "2001:db8::1",
        "[192.0.2.21]",
        "node-.example.com",
        "node..example.com",
        ".node",
        "node.",
        "node_0",
        "node/0",
        "node;id",
        "node-0\n",
        "",
        "a" * 64,
        ".".join(["a" * 63] * 4) + ".a",
    ),
)
def test_node_addr_rejected(value: str) -> None:
    assert re.fullmatch(_vars()["ostack_node_addr_regex"], value) is None


def test_ssh_verify_tasks_sequence() -> None:
    tasks = _verify_tasks()
    assert [_module(t) for t in tasks] == [
        "ansible.builtin.set_fact",
        "ansible.builtin.assert",
        SSHD_T_MODULE,
        "ansible.builtin.assert",
        "ansible.builtin.debug",
    ]
    addr, check, ssh, result, reminder = tasks
    # The address is set without delegation (the exact expression), then
    # checked, before the ssh task uses it.
    assert addr == {
        "name": "Set the node address for the ssh check",
        "ansible.builtin.set_fact": {"ostack_node_addr": NODE_ADDR},
        "when": VERIFY_WHEN,
    }
    assert _body(check)["that"] == [
        "ostack_node_addr is string",
        "ostack_node_addr is match(ostack_node_addr_regex)",
    ]
    assert check["when"] == VERIFY_WHEN
    assert set(check) == {"name", "ansible.builtin.assert", "when"}
    assert _is_ssh_version(ssh), ssh
    assert _body(result)["that"] == [
        "ostack_wrapper_version.rc == 0",
        "ostack_wrapper_version.stdout == ostack_wrapper_version_output",
    ]
    assert result["when"] == VERIFY_WHEN
    for task in (check, result):
        assert _body(task)["quiet"] is True
        assert "{{" not in _body(task)["fail_msg"]
        assert "stdout" not in _body(task)["fail_msg"]
        assert "stderr" not in _body(task)["fail_msg"]
        assert "delegate_to" not in task and "become" not in task
    assert reminder["when"] == "ostack_skip_ssh_verify"
    msg = _body(reminder)["msg"]
    assert "{{" not in msg
    assert REMINDER in msg and "ostack-agent" in msg
    assert _vars()["ostack_wrapper_version_output"] in msg
    # Last tasks of the play: after the reload and the ostack-ro sshd -T check.
    all_tasks = _tasks()
    assert all_tasks[-len(tasks) :] == tasks
    flush = _sshd_task("Reload sshd now")
    ro = _sshd_task(RO_CHECK_NAME)
    assert all_tasks.index(flush) < all_tasks.index(ro) < all_tasks.index(ssh)


def test_ssh_version_is_the_only_ssh_command_and_uses_no_key_file() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8")
    ssh = [
        t
        for t in _all_tasks()
        if _module(t) == SSHD_T_MODULE and not _is_sshd_t(t) and not _is_acl_command(t)
    ]
    assert len(ssh) == 1 and _is_ssh_version(ssh[0])
    # /usr/bin/ssh is a literal in the playbook, never a variable.
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert code.count(SSH_BIN) == 1
    assert code.count(RUNUSER_BIN) == 1 and code.count(ENV_BIN) == 1
    assert SSH_ARGV.startswith("{{ ['" + RUNUSER_BIN + "', '-u', ostack_agent_user, '--', ")
    assert "'" + SSH_BIN + "'] + ostack_ssh_options" in SSH_ARGV
    assert "ssh_bin" not in text
    # No sudo to the agent user (R3-3): become goes to root only.
    for word in ("sudo -u", "sudo -iu", "sudo -n -u"):
        assert word not in text, word
    # The only "-i" is the one of "env -i" (no ssh identity file).
    env_i = "'" + ENV_BIN + "', '-i'"
    assert text.count(env_i) == 1
    no_env_i = text.replace(env_i, "")
    for word in ("IdentityFile", "id_ed25519", "id_rsa", "'-i'", '"-i"', "private", ".ssh/"):
        assert word not in no_env_i, word
    for task in _all_tasks():
        assert task.get("become_user") in (None, "root"), task
    v = _vars()
    assert "-i" not in v["ostack_ssh_options"]
    assert not any("identity" in o.lower() for o in v["ostack_ssh_options"])


@pytest.mark.parametrize(
    "task",
    (
        _ssh_task(**{SSHD_T_MODULE: "/usr/bin/ssh -l ostack-ro node version"}),
        _ssh_task(**{SSHD_T_MODULE: {"cmd": "/usr/bin/ssh node version"}}),
        _ssh_task(**{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("'/usr/bin/ssh'", "ssh_bin")}}),
        _ssh_task(**{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("'version']", "'version', 'x']")}}),
        _ssh_task(**{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("['-l'", "['-i', 'k', '-l'")}}),
        _ssh_task(**{SSHD_T_MODULE: {"argv": SSH_ARGV, "chdir": "/"}}),
        _ssh_task(delegate_to=None),
        _ssh_task(become=None),
        _ssh_task(become=False),
        _ssh_task(become_user=None),
        _ssh_task(become_user="{{ ostack_agent_user }}"),
        _ssh_task(become_user="ostack-agent"),
        _ssh_task(
            **{
                SSHD_T_MODULE: {
                    "argv": SSH_ARGV.replace("ostack_agent_user, '--', ", "ostack_agent_user, ")
                }
            }
        ),
        _ssh_task(
            **{
                SSHD_T_MODULE: {
                    "argv": SSH_ARGV.replace("['/usr/sbin/runuser', '-u'", "['/usr/bin/sudo', '-u'")
                }
            }
        ),
        _ssh_task(**{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("'/usr/bin/env', '-i', ", "")}}),
        _ssh_task(
            **{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("'/usr/bin/env', '-i'", "'/usr/bin/env'")}}
        ),
        _ssh_task(
            **{
                SSHD_T_MODULE: {
                    "argv": SSH_ARGV.replace("'HOME=' ~ ostack_agent_home", "'HOME=/root'")
                }
            }
        ),
        _ssh_task(
            **{
                SSHD_T_MODULE: {
                    "argv": SSH_ARGV.replace("'PATH=/usr/bin:/bin'", "'PATH=/tmp:/usr/bin'")
                }
            }
        ),
        _ssh_task(
            **{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("'/usr/sbin/runuser'", "'runuser'")}}
        ),
        _ssh_task(**{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("'/usr/bin/ssh'", "'ssh'")}}),
        _ssh_task(**{SSHD_T_MODULE: {"argv": SSH_ARGV.replace("'/usr/bin/env'", "'env'")}}),
        _ssh_task(
            **{
                SSHD_T_MODULE: {
                    "argv": SSH_ARGV.replace("['/usr/sbin/runuser'", "['/usr/sbin/runuser', '-l'")
                }
            }
        ),
        _ssh_task(changed_when=None),
        _ssh_task(when=NOT_CHECK_MODE),
        _ssh_task(when=None),
        _ssh_task(check_mode=False),
        _ssh_task(no_log=False),
        _ssh_task(register="other"),
    ),
)
def test_ssh_version_rule_rejects(task: Dict[str, Any]) -> None:
    assert not _is_ssh_version(task)
    assert not _is_sshd_t(task)


def test_ssh_version_rule_accepts_the_reference_task() -> None:
    assert _is_ssh_version(_ssh_task())


def test_ssh_check_doc_uses_root_runuser() -> None:
    """INSTALL.md: the ssh check runs as root through runuser (R3-3)."""
    doc = INSTALL.read_text(encoding="utf-8")
    flat = " ".join(doc.split())
    assert "runuser -u ostack-agent" in doc
    assert (
        "/usr/sbin/runuser -u ostack-agent -- /usr/bin/env -i"
        " HOME=/home/ostack-agent PATH=/usr/bin:/bin /usr/bin/ssh" in flat
    )
    assert "`(root) NOPASSWD: ALL`, is enough" in flat
    for word in ("become_user: ostack-agent", "non-root user", "pipelining", "`acl` package"):
        assert word not in flat, word


def test_install_doc_explains_wildcard_warning_and_crlf() -> None:
    """INSTALL.md: wildcard Match blocks only warn; CRLF files get an LF block (R3-4b)."""
    flat = " ".join(INSTALL.read_text(encoding="utf-8").split())
    assert (
        "When an earlier `Match all` block or a `Match User` block with a wildcard "
        "pattern (for example `Match User ostack-*`) can also apply to `ostack-ro`, "
        '`install.yml` only warns with their number (task "' + WILDCARD_NAME + '") '
        "and does not stop; the `sshd -T` check of `ostack-ro` after the reload decides."
    ) in flat
    assert (
        "A `sshd_config` with CRLF line endings is adopted with the marked block "
        "written with LF line endings, as blockinfile writes it"
    ) in flat


def _ansible_env(tmp_path: Path) -> Dict[str, str]:
    env = _sshd_env(tmp_path)
    env["ANSIBLE_RETRY_FILES_ENABLED"] = "0"
    return env


def _verify_render_tasks(tmp_path: Path) -> List[Dict[str, Any]]:
    """Step 7 tasks of install.yml; the ssh task writes its rendered argv."""
    tasks = []
    for task in _verify_tasks():
        task = dict(task)
        if _is_ssh_version(task):
            argv = _body(task)["argv"]
            assert argv.startswith("{{ ") and argv.endswith(" }}")
            for key in (SSHD_T_MODULE, "register", "become", "become_user", "failed_when"):
                del task[key]
            # No ssh: the same argv expression is rendered into a file.
            task["ansible.builtin.copy"] = {
                "content": "{{ (" + argv[3:-3] + ") | to_json }}",
                "dest": str(tmp_path / "argv-") + "{{ inventory_hostname }}",
                "mode": "0600",
            }
            del task["changed_when"]
        elif _module(task) == "ansible.builtin.assert" and "ostack_wrapper_version" in str(task):
            continue
        tasks.append(task)
    assert len(tasks) == 4
    return tasks


# Inventory names and addresses; None = no ansible_host (inventory name used).
GOOD_NODES = {"node-0.example.com": "192.0.2.21", "node-1.example.com": None}
BAD_NODES = {
    "bad-dash": "-oProxyCommand=touch_x",
    "bad-space": "node 0.example.com",
    "bad-at": "ostack-ro@node-0.example.com",
    "bad-colon": "node-0.example.com:22",
    "bad-empty": "",
}


def _verify_run(tmp_path: Path, nodes: Dict[str, Any], *more: str) -> subprocess.CompletedProcess:
    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible-playbook not found")
    hosts: Dict[str, Any] = {}
    for name, addr in nodes.items():
        hosts[name] = {"ansible_connection": "local"}
        if addr is not None:
            hosts[name]["ansible_host"] = addr
    inventory = tmp_path / "inventory.yml"
    inventory.write_text(yaml.safe_dump({"all": {"hosts": hosts}}), encoding="utf-8")
    play = {
        "name": "verify",
        "hosts": "all",
        "gather_facts": False,
        "vars_files": [str(VARS_FILE)],
        "tasks": _verify_render_tasks(tmp_path),
    }
    path = tmp_path / "verify.yml"
    path.write_text(yaml.safe_dump([play]), encoding="utf-8")
    argv = [str(shutil.which("ansible-playbook")), "-i", str(inventory), str(path), *more]
    return _run(argv, _ansible_env(tmp_path))


def _argv_files(tmp_path: Path) -> Dict[str, List[str]]:
    return {
        p.name[len("argv-") :]: json.loads(p.read_text(encoding="utf-8"))
        for p in tmp_path.iterdir()
        if p.name.startswith("argv-")
    }


def test_ssh_argv_rendered_by_ansible(tmp_path: Path) -> None:
    result = _verify_run(tmp_path, GOOD_NODES)
    assert result.returncode == 0, result.stdout + result.stderr
    v = _vars()
    # ansible_host when set, else the inventory name (never localhost's).
    assert _argv_files(tmp_path) == {
        "node-0.example.com": _expected_argv(v, "192.0.2.21"),
        "node-1.example.com": _expected_argv(v, "node-1.example.com"),
    }
    assert REMINDER not in result.stdout


def test_bad_node_addresses_are_rejected_before_ssh(tmp_path: Path) -> None:
    result = _verify_run(tmp_path, {**GOOD_NODES, **BAD_NODES})
    assert result.returncode != 0
    failed = re.findall(r"^fatal: \[([\w.-]+)\]: FAILED!.*$", result.stdout, re.MULTILINE)
    assert sorted(failed) == sorted(BAD_NODES), result.stdout
    for line in re.findall(r"^fatal: .*$", result.stdout, re.MULTILINE):
        assert ADDR_MSG in line, line
    # Only the good nodes reached the ssh task.
    assert sorted(_argv_files(tmp_path)) == sorted(GOOD_NODES)
    assert not (tmp_path / "touch_x").exists()


def test_ssh_check_opt_out(tmp_path: Path) -> None:
    nodes = {**GOOD_NODES, **BAD_NODES}
    result = _verify_run(tmp_path, nodes, "-e", json.dumps({"ostack_skip_ssh_verify": True}))
    assert result.returncode == 0, result.stdout + result.stderr
    assert _argv_files(tmp_path) == {}
    assert ADDR_MSG not in result.stdout
    assert result.stdout.count(REMINDER) == len(nodes)


def test_ssh_check_skipped_in_check_mode(tmp_path: Path) -> None:
    result = _verify_run(tmp_path, GOOD_NODES, "--check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _changed(result.stdout) == 0
    assert _argv_files(tmp_path) == {}
    # Every step 7 task is skipped (the reminder too: no opt-out).
    recap = re.findall(r"^\S+\s+: ok=0 .*\sskipped=4\s", result.stdout, re.MULTILINE)
    assert len(recap) == len(GOOD_NODES), result.stdout


@pytest.mark.parametrize(
    ("rc", "stdout", "ok"),
    (
        (0, "ostack-node-wrapper 2", True),
        (0, "ostack-node-wrapper 1", False),
        (0, "ostack-node-wrapper 2\nSECRET-MARK", False),
        (0, "", False),
        (255, "SECRET-MARK", False),
        (1, "ostack-node-wrapper 2", False),
    ),
)
def test_ssh_version_result_check(tmp_path: Path, rc: int, stdout: str, ok: bool) -> None:
    check = [
        t
        for t in _verify_tasks()
        if _module(t) == "ansible.builtin.assert" and "ostack_wrapper_version" in str(_body(t))
    ]
    assert len(check) == 1
    extra = {
        "ostack_wrapper_version": {"rc": rc, "stdout": stdout, "stderr": "SECRET-ERR"},
    }
    result = _sshd_run(tmp_path, check, extra)()
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
    if not ok:
        assert VERSION_MSG in result.stdout, result.stdout
    # The message is static: never the ssh output.
    assert "SECRET-MARK" not in result.stdout + result.stderr
    assert "SECRET-ERR" not in result.stdout + result.stderr


def _inputs_play(tmp_path: Path) -> Path:
    play = dict(_check_play())
    play["vars_files"] = [str(VARS_FILE)]
    path = tmp_path / "inputs.yml"
    path.write_text(yaml.safe_dump([play]), encoding="utf-8")
    return path


INVENTORY_OK = "[lab]\nnode-0.example.com ansible_host=192.0.2.21\n"


@pytest.mark.parametrize(
    ("inventory", "extra", "message"),
    (
        ("[other]\nnode-0.example.com ansible_host=192.0.2.21\n", [], GROUP_MSG),
        ("[lab]\n\n[other]\nnode-0.example.com ansible_host=192.0.2.21\n", [], GROUP_MSG),
        (INVENTORY_OK, None, GROUP_MSG),
        (INVENTORY_OK, ["-e", "ostack_target_group=all"], GROUP_MSG),
        (INVENTORY_OK, ["-e", "ostack_skip_ssh_verify=true"], SKIP_MSG),
        (INVENTORY_OK, ["-e", "ostack_skip_ssh_verify=false"], SKIP_MSG),
        (INVENTORY_OK, ["-e", '{"ostack_skip_ssh_verify": "yes"}'], SKIP_MSG),
        (INVENTORY_OK, ["-e", '{"ostack_skip_ssh_verify": 1}'], SKIP_MSG),
    ),
)
def test_install_playbook_stops_on_bad_inputs(
    tmp_path: Path, inventory: str, extra: Any, message: str
) -> None:
    # The real install.yml: play 1 fails, so no node task ever runs (the
    # nodes are never contacted).
    _require_posix_acl()
    inv = tmp_path / "inventory"
    inv.write_text(inventory, encoding="utf-8")
    args = _ansible_args(tmp_path)
    if extra is None:
        args = args[2:]  # without ostack_target_group
    else:
        args = args + extra
    argv = [str(shutil.which("ansible-playbook")), "-i", str(inv), str(PLAYBOOK), *args]
    result = _run(argv, _ansible_env(tmp_path))
    assert result.returncode != 0, result.stdout + result.stderr
    assert message in result.stdout, result.stdout + result.stderr
    assert "no hosts matched" not in result.stdout + result.stderr
    assert "PLAY [Install ostack-node-wrapper" not in result.stdout
    assert "node-0.example.com" not in result.stdout
    assert "Install the wrapper" not in result.stdout


@pytest.mark.parametrize(
    "extra",
    (
        [],
        ["-e", '{"ostack_skip_ssh_verify": true}'],
        ["-e", '{"ostack_skip_ssh_verify": false}'],
    ),
)
def test_input_play_accepts_good_inputs(tmp_path: Path, extra: List[str]) -> None:
    if shutil.which("ansible-playbook") is None:
        pytest.skip("ansible-playbook not found")
    inv = tmp_path / "inventory"
    inv.write_text(INVENTORY_OK, encoding="utf-8")
    argv = [
        str(shutil.which("ansible-playbook")),
        "-i",
        str(inv),
        str(_inputs_play(tmp_path)),
        "-e",
        "ostack_target_group=lab",
        *extra,
    ]
    result = _run(argv, _ansible_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"^localhost\s+: ok=2\s", result.stdout, re.MULTILINE), result.stdout


# --- 6. ansible syntax check / lint when available --------------------------


def _ansible_args(tmp_path: Path) -> List[str]:
    key = tmp_path / "agent.pub"
    key.write_text(_fake_key() + "\n", encoding="utf-8")
    return [
        "-e",
        "ostack_target_group=lab",
        "-e",
        "ostack_agent_addr=192.0.2.10",
        "-e",
        f"ostack_agent_pubkey_file={key}",
    ]


def test_ansible_syntax_check(tmp_path: Path) -> None:
    _require_posix_acl()
    inventory = tmp_path / "inventory"
    inventory.write_text("[lab]\nnode-0.example.com\n", encoding="utf-8")
    argv = [
        str(shutil.which("ansible-playbook")),
        "--syntax-check",
        "-i",
        str(inventory),
        str(PLAYBOOK),
    ]
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        argv + _ansible_args(tmp_path), capture_output=True, text=True, timeout=120, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("ansible-lint") is None, reason="ansible-lint not found")
def test_ansible_lint() -> None:
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(shutil.which("ansible-lint")), str(PLAYBOOK)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        cwd=str(NODE_WRAPPER),
    )
    assert result.returncode == 0, result.stdout + result.stderr


# --- 7. the agent never runs ansible ----------------------------------------


def _agent_files() -> List[Path]:
    files = sorted((ROOT / "src" / "ostack_agent").rglob("*.py"))
    files += sorted(p for p in (ROOT / ".claude" / "skills").rglob("*") if p.is_file())
    return files


def test_agent_code_and_skills_never_call_ansible() -> None:
    files = _agent_files()
    assert files
    for path in files:
        text = path.read_text(encoding="utf-8")
        assert not ANSIBLE_CMD_RE.search(text), path


def test_ansible_cmd_re_ignores_kolla_ansible() -> None:
    assert not ANSIBLE_CMD_RE.search("upstream kolla-ansible deployments")
    assert ANSIBLE_CMD_RE.search("run ansible-playbook install.yml")
    assert ANSIBLE_CMD_RE.search("ansible all -m ping")


# --- 8. fixtures: documentation addresses only ------------------------------


def test_installer_files_use_documentation_addresses_only() -> None:
    doc_net = ipaddress.ip_network("192.0.2.0/24")
    for path in (VARS_FILE, PLAYBOOK, Path(__file__)):
        text = path.read_text(encoding="utf-8")
        for match in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
            try:
                addr = ipaddress.ip_address(match)
            except ValueError:
                continue
            assert addr in doc_net, (path, match)
