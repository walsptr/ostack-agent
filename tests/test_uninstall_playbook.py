"""Checks for the node wrapper Ansible uninstaller (M4.6 part 4a).

``node-wrapper/uninstall.yml`` reuses ``install-vars.yml``, validates its two
inputs in a first play on localhost, then on every node of the target group
removes the sshd Match block of ``install.yml`` (backup, ``sshd -t``, root
settings compared before and after with restore), checks that the read-only
user no longer gets the forced command, and removes the key file, the sudoers
file and the wrapper. The read-only user and the log ACLs stay (part 4b). The
only command tasks run the read-only ``/usr/sbin/sshd -T`` with a fixed argv.
"""

import ipaddress
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
import yaml

from tests import test_install_playbook as inst

PLAYBOOK = inst.NODE_WRAPPER / "uninstall.yml"
SSHD_T = inst.SSHD_T_MODULE
NOT_CHECK_MODE = inst.NOT_CHECK_MODE
HAS_BACKUP = inst.HAS_BACKUP
RO_WHEN = inst.RO_WHEN
RO_CHECK_NAME = "Verify that the read-only user no longer gets the forced command"
RO_THAT = "('forcecommand ' ~ ostack_wrapper_path) not in ostack_sshd_ro.stdout_lines"
GROUP_MSG = inst.GROUP_MSG
ADDR_MSG = "ostack_agent_addr must be one IPv4 address of the agent host"
# (module, register or None, name) of every node task, in order.
SEQUENCE = (
    ("ansible.builtin.file", None, "Remove the agent key file"),
    (SSHD_T, "ostack_sshd_root_before", "Read the global sshd settings of root before the change"),
    ("ansible.builtin.blockinfile", "ostack_sshd_block", "Remove the Match block from sshd_config"),
    ("ansible.builtin.meta", None, "Reload sshd now"),
    (SSHD_T, "ostack_sshd_root_after", "Read the global sshd settings of root after the change"),
    ("ansible.builtin.set_fact", None, "Compare the global sshd settings of root before and after"),
    ("ansible.builtin.copy", None, "Restore sshd_config when the global settings changed"),
    ("ansible.builtin.systemd", None, "Reload sshd after the restore"),
    ("ansible.builtin.fail", None, "Stop when the global settings changed"),
    (SSHD_T, "ostack_sshd_ro", "Read the effective sshd settings of the read-only user"),
    ("ansible.builtin.assert", None, RO_CHECK_NAME),
    ("ansible.builtin.file", None, "Remove the sudoers rules"),
    ("ansible.builtin.file", None, "Remove the wrapper"),
)
# Tasks that must be identical to their install.yml counterparts.
SAME_AS_INSTALL = (
    "Read the global sshd settings of root before the change",
    "Reload sshd now",
    "Read the global sshd settings of root after the change",
    "Compare the global sshd settings of root before and after",
    "Restore sshd_config when the global settings changed",
    "Reload sshd after the restore",
    "Read the effective sshd settings of the read-only user",
)
# Values of install-vars.yml that must never be written again as literals.
NO_LITERALS = (
    "ostack_wrapper_path",
    "ostack_ro_user",
    "ostack_keys_dir",
    "ostack_key_file",
    "ostack_sshd_config",
    "ostack_sshd_marker",
    "ostack_sudoers_file",
    "ostack_log_root",
    "ostack_controller_group",
)


def _plays() -> List[Dict[str, Any]]:
    data = yaml.safe_load(PLAYBOOK.read_text(encoding="utf-8"))
    assert isinstance(data, list)
    return data


def _check_play() -> Dict[str, Any]:
    return _plays()[0]


def _node_play() -> Dict[str, Any]:
    return _plays()[1]


def _tasks() -> List[Dict[str, Any]]:
    return _node_play()["tasks"]


def _all_tasks() -> List[Dict[str, Any]]:
    return [task for play in _plays() for task in play["tasks"]]


def _task(name: str) -> Dict[str, Any]:
    found = [t for t in _tasks() if t["name"] == name]
    assert len(found) == 1, name
    return found[0]


def _install_task(name: str) -> Dict[str, Any]:
    found = [t for t in inst._tasks() if t["name"] == name]
    assert len(found) == 1, name
    return found[0]


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _comment_header() -> str:
    lines = PLAYBOOK.read_text(encoding="utf-8").splitlines()
    header = []
    for line in lines[1:]:
        if not line.startswith("#"):
            break
        header.append(line.lstrip("# "))
    return " ".join(header)


# --- 1. plays and inputs -----------------------------------------------------


def test_play_settings() -> None:
    plays = _plays()
    assert len(plays) == 2
    check = _check_play()
    assert check["hosts"] == "localhost"
    assert check["gather_facts"] is False
    assert check["become"] is False
    assert check["vars_files"] == ["install-vars.yml"]
    assert set(check) == {"name", "hosts", "gather_facts", "become", "vars_files", "tasks"}
    play = _node_play()
    assert play["hosts"] == "{{ ostack_target_group }}"
    assert play["serial"] == 1
    assert play["become"] is True
    assert play["gather_facts"] is False
    assert play["any_errors_fatal"] is True
    assert play["vars_files"] == ["install-vars.yml"]
    assert set(play) == {
        "name",
        "hosts",
        "serial",
        "become",
        "gather_facts",
        "any_errors_fatal",
        "vars_files",
        "tasks",
        "handlers",
    }


def test_input_play_matches_install() -> None:
    group, addr = _check_play()["tasks"]
    # Group check exactly as in install.yml.
    assert group == inst._check_play()["tasks"][0]
    # Address check: same assert as install.yml, run on localhost here.
    install_addr = dict(_install_task("Validate ostack_agent_addr"))
    for key in ("run_once", "delegate_to", "become"):
        del install_addr[key]
    assert addr == install_addr
    for task in (group, addr):
        assert set(task) == {"name", "ansible.builtin.assert"}
        assert task["ansible.builtin.assert"]["quiet"] is True
        assert "{{" not in task["ansible.builtin.assert"]["fail_msg"]
    assert "ostack_agent_addr is match(ostack_agent_addr_regex)" in str(addr)
    # Inputs are validated only in play 1.
    assert "ostack_group_regex" not in str(_tasks())
    assert "ostack_agent_addr_regex" not in str(_tasks())


def test_pubkey_is_not_required_and_inputs_have_no_default() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8")
    for task in _all_tasks():
        assert "pubkey" not in str(task)
    for name in ("ostack_target_group", "ostack_agent_addr"):
        assert name not in inst._vars()
        assert f"{name} | default" not in text
        assert f"{name}|default" not in text
        for play in _plays():
            assert name not in play.get("vars", {})


def test_no_duplicated_literals() -> None:
    v = inst._vars()
    found = list(_strings(_plays()))
    assert found
    for name in NO_LITERALS:
        value = v[name]
        for text in found:
            assert value not in text, (name, text)
    for text in found:
        # The only literal binary is /usr/sbin/sshd.
        assert not re.search(r"/(?:usr|etc|var|bin|sbin)/", text.replace(inst.SSHD_BIN, "")), text


def test_header_comment() -> None:
    header = _comment_header()
    assert 'TripleO "stack" user' in header
    assert "never by the agent" in header
    assert "Required inputs" in header
    assert "-e ostack_target_group=" in header
    assert "-e ostack_agent_addr=" in header
    assert "agent public key is not needed" in header
    assert "not yet removed" in header


# --- 2. node tasks -----------------------------------------------------------


def test_node_tasks_sequence() -> None:
    tasks = _tasks()
    assert [inst._module(t) for t in tasks] == [m for m, _, _ in SEQUENCE]
    for task, (_, register, name) in zip(tasks, SEQUENCE):
        assert task.get("register") == register, task
        assert task["name"] == name, task


def test_shared_tasks_are_the_same_as_install() -> None:
    for name in SAME_AS_INSTALL:
        assert _task(name) == _install_task(name), name


def test_blockinfile_and_handler() -> None:
    block = _task("Remove the Match block from sshd_config")
    assert block["ansible.builtin.blockinfile"] == {
        "path": inst.SSHD_CONFIG,
        "marker": inst._ref("ostack_sshd_marker"),
        "state": "absent",
        "backup": True,
        "validate": f"{inst.SSHD_BIN} -t -f %s",
    }
    assert block["notify"] == "Reload sshd"
    assert "when" not in block
    assert _node_play()["handlers"] == inst._node_play()["handlers"]
    assert [t for t in _tasks() if "notify" in t] == [block]


def test_root_change_stops_with_a_static_message() -> None:
    stop = _task("Stop when the global settings changed")
    assert stop["when"] == [NOT_CHECK_MODE, "ostack_sshd_root_changed | bool"]
    assert "{{" not in stop["ansible.builtin.fail"]["msg"]
    assert "restored from the backup" in stop["ansible.builtin.fail"]["msg"]
    restore = _task("Restore sshd_config when the global settings changed")
    assert restore["when"] == [NOT_CHECK_MODE, HAS_BACKUP, "ostack_sshd_root_changed | bool"]


def test_ro_check() -> None:
    verify = _task(RO_CHECK_NAME)
    body = verify["ansible.builtin.assert"]
    assert body["that"] == [RO_THAT]
    assert body["quiet"] is True
    assert "{{" not in body["fail_msg"]
    assert verify["when"] == RO_WHEN
    read = _task("Read the effective sshd settings of the read-only user")
    assert read[SSHD_T]["argv"][3] == inst.RO_SPEC
    assert read["when"] == RO_WHEN


def test_files_are_removed_on_every_host() -> None:
    files = [t for t in _tasks() if inst._module(t) == "ansible.builtin.file"]
    assert [t["ansible.builtin.file"] for t in files] == [
        {"path": inst._ref("ostack_key_file"), "state": "absent"},
        {"path": inst._ref("ostack_sudoers_file"), "state": "absent"},
        {"path": inst._ref("ostack_wrapper_path"), "state": "absent"},
    ]
    for task in files:
        assert set(task) == {"name", "ansible.builtin.file"}
    # The key file goes first, before the sshd block; sudoers and the
    # wrapper go last, after the sshd checks.
    assert _tasks()[0] == files[0]
    assert _tasks()[-2:] == files[1:]
    # Neither the key directory nor the controller group is used.
    text = str(_plays())
    assert "ostack_keys_dir" not in text
    assert "ostack_controller_group" not in text
    # User and log ACLs are left for part 4b.
    for word in ("ostack_log", "ansible.builtin.user", "ansible.posix", "acl"):
        assert word not in text, word


def test_key_file_is_removed_before_the_match_block() -> None:
    # Without its key the read-only user can never log in, so lifting the
    # forced command (Match block) afterwards opens no unrestricted login,
    # not even when a later task fails.
    tasks = _tasks()
    key = [
        i
        for i, t in enumerate(tasks)
        if t.get("ansible.builtin.file", {}).get("path") == inst._ref("ostack_key_file")
    ]
    block = [i for i, t in enumerate(tasks) if "ansible.builtin.blockinfile" in t]
    sshd_t = [i for i, t in enumerate(tasks) if SSHD_T in t]
    assert len(key) == 1 and len(block) == 1
    assert key[0] < min(sshd_t) < block[0]
    assert "when" not in tasks[key[0]]


# --- 3. module rules (same as install.yml) ----------------------------------


def test_modules_are_builtin_and_no_shell() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8")
    for play in _plays():
        for task in play["tasks"] + play.get("handlers", []):
            module = inst._module(task)
            assert module.startswith("ansible.builtin."), module
            if module == SSHD_T:
                assert inst._is_sshd_t(task), task
            else:
                assert module.rsplit(".", 1)[-1] not in inst.FORBIDDEN_MODULES
    sshd_t = [t for t in _tasks() if inst._module(t) == SSHD_T]
    assert len(sshd_t) == 3
    for task in sshd_t:
        assert set(task) <= {"name", "register", "changed_when", "check_mode", "when", SSHD_T}
    for name in inst.FORBIDDEN_MODULES:
        if name == "command":
            continue
        assert not re.search(rf"^\s*(?:-\s*)?(?:ansible\.\w+\.)?{name}:", text, re.MULTILINE)
        assert not re.search(rf"ansible\.(?:builtin|legacy)\.{name}\b", text), name
    commands = re.findall(
        r"^.*(?<![\w.-])(?:ansible\.(?:builtin|legacy)\.)?command:.*$", text, re.MULTILINE
    )
    assert commands == ["      ansible.builtin.command:"] * len(sshd_t)
    for word in ("ansible.legacy.", "cmd:", "_raw_params", "free_form", "creates:", "removes:"):
        assert word not in text, word


def test_messages_are_static() -> None:
    for task in _all_tasks():
        body = task[inst._module(task)]
        if isinstance(body, dict):
            for key in ("fail_msg", "msg"):
                if key in body:
                    assert "{{" not in body[key], task


def test_uninstaller_uses_documentation_addresses_only() -> None:
    doc_net = ipaddress.ip_network("192.0.2.0/24")
    for path in (PLAYBOOK, Path(__file__)):
        text = path.read_text(encoding="utf-8")
        for match in re.findall(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text):
            try:
                addr = ipaddress.ip_address(match)
            except ValueError:
                continue
            assert addr in doc_net, (path, match)


# --- 4. dynamic runs on localhost (skipped without ansible) ------------------


def _require_ansible() -> str:
    path = shutil.which("ansible-playbook")
    if path is None:
        pytest.skip("ansible-playbook not found")
    return str(path)


def _removal_task() -> Dict[str, Any]:
    """blockinfile without sshd -t validation and without the reload handler."""
    task = dict(_task("Remove the Match block from sshd_config"))
    body = dict(task["ansible.builtin.blockinfile"])
    del body["validate"]
    task["ansible.builtin.blockinfile"] = body
    del task["notify"]
    return task


SAMPLE_HEAD = "# sample\nPort 22\nPasswordAuthentication no\n"
SAMPLE_TAIL = "UsePAM yes\nMatch User backup\n    X11Forwarding no\n"


def _backups(tmp_path: Path) -> List[Path]:
    return sorted(p for p in tmp_path.iterdir() if p.name.startswith("sshd_config."))


@pytest.mark.parametrize("at_end", (True, False))
def test_block_is_removed_exactly(tmp_path: Path, at_end: bool) -> None:
    _require_ansible()
    v = inst._vars()
    if at_end:
        before, after = SAMPLE_HEAD + SAMPLE_TAIL, ""
    else:
        before, after = SAMPLE_HEAD, SAMPLE_TAIL
    original = before + inst._rendered_block(v) + after
    config = tmp_path / "sshd_config"
    config.write_text(original, encoding="utf-8")
    run = inst._sshd_run(tmp_path, [_removal_task()], {"ostack_sshd_config": str(config)})
    check = run("--check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert config.read_text(encoding="utf-8") == original
    assert _backups(tmp_path) == []
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert inst._changed(first.stdout) == 1, first.stdout
    # Every line outside the markers is unchanged.
    assert config.read_text(encoding="utf-8") == before + after
    (backup,) = _backups(tmp_path)
    assert backup.read_text(encoding="utf-8") == original
    for args in ((), ("--check",)):
        again = run(*args)
        assert again.returncode == 0, again.stdout + again.stderr
        assert inst._changed(again.stdout) == 0, again.stdout
    assert config.read_text(encoding="utf-8") == before + after
    assert len(_backups(tmp_path)) == 1


def test_file_without_block_is_unchanged(tmp_path: Path) -> None:
    _require_ansible()
    config = tmp_path / "sshd_config"
    original = SAMPLE_HEAD + "Match User ostack-ro\n    ForceCommand /bin/true\n"
    config.write_text(original, encoding="utf-8")
    run = inst._sshd_run(tmp_path, [_removal_task()], {"ostack_sshd_config": str(config)})
    for args in (("--check",), ()):
        result = run(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert inst._changed(result.stdout) == 0, result.stdout
    assert config.read_text(encoding="utf-8") == original
    assert _backups(tmp_path) == []


def _compare_tasks() -> List[Dict[str, Any]]:
    """Comparison and restore tasks; the systemd reload becomes a debug task."""
    tasks = []
    for name in (
        "Compare the global sshd settings of root before and after",
        "Restore sshd_config when the global settings changed",
        "Reload sshd after the restore",
        "Stop when the global settings changed",
    ):
        task = dict(_task(name))
        if "ansible.builtin.systemd" in task:
            del task["ansible.builtin.systemd"]
            task["ansible.builtin.debug"] = {"msg": "fake sshd reload"}
        tasks.append(task)
    return tasks


@pytest.mark.parametrize(
    ("before", "after", "backup", "restored", "fails"),
    (
        (["port 22", "banner none"], ["port 22", "banner none"], True, False, False),
        (["port 22", "banner none"], ["port 2222", "banner none"], True, False, False),
        (["permitrootlogin no"], ["permitrootlogin yes"], True, True, True),
        (["x11forwarding no"], ["x11forwarding yes"], True, True, True),
        (["passwordauthentication no"], ["passwordauthentication yes"], False, False, True),
    ),
)
def test_root_comparison_with_ansible(
    tmp_path: Path, before: List[str], after: List[str], backup: bool, restored: bool, fails: bool
) -> None:
    _require_ansible()
    config = tmp_path / "sshd_config"
    config.write_text("new\n", encoding="utf-8")
    saved = tmp_path / "sshd_config.backup"
    saved.write_text("old\n", encoding="utf-8")
    block: Dict[str, Any] = {"changed": backup}
    if backup:
        block["backup_file"] = str(saved)
    extra = {
        "ostack_sshd_config": str(config),
        "ostack_sshd_root_before": {"stdout_lines": before},
        "ostack_sshd_root_after": {"stdout_lines": after},
        "ostack_sshd_block": block,
    }
    result = inst._sshd_run(tmp_path, _compare_tasks(), extra)()
    assert (result.returncode != 0) is fails, result.stdout + result.stderr
    assert config.read_text(encoding="utf-8") == ("old\n" if restored else "new\n")
    assert ("fake sshd reload" in result.stdout) is restored
    if fails:
        assert "global sshd settings of other users changed" in result.stdout


@pytest.mark.parametrize(
    ("lines", "changed", "check", "ok"),
    (
        (["port 22", "authorizedkeysfile .ssh/authorized_keys"], False, False, True),
        ([], False, False, True),
        (["forcecommand /usr/local/bin/ostack-node-wrapper"], False, False, False),
        (["port 22", "forcecommand /usr/local/bin/ostack-node-wrapper"], True, False, False),
        # In check mode with the block still present the check is skipped.
        (["forcecommand /usr/local/bin/ostack-node-wrapper"], True, True, True),
    ),
)
def test_ro_check_with_ansible(
    tmp_path: Path, lines: List[str], changed: bool, check: bool, ok: bool
) -> None:
    _require_ansible()
    extra = {"ostack_sshd_ro": {"stdout_lines": lines}, "ostack_sshd_block": {"changed": changed}}
    run = inst._sshd_run(tmp_path, [_task(RO_CHECK_NAME)], extra)
    result = run("--check") if check else run()
    assert (result.returncode == 0) is ok, result.stdout + result.stderr
    if not ok:
        assert "still shows the forced command" in result.stdout


def test_files_are_removed_with_ansible(tmp_path: Path) -> None:
    _require_ansible()
    keys_dir = tmp_path / "authorized_keys"
    keys_dir.mkdir()
    other = keys_dir / "someone-else"
    other.write_text("key\n", encoding="utf-8")
    paths = {
        "ostack_key_file": keys_dir / "ro",
        "ostack_sudoers_file": tmp_path / "sudoers-ro",
        "ostack_wrapper_path": tmp_path / "wrapper",
    }
    for path in paths.values():
        path.write_text("x\n", encoding="utf-8")
    extra = {name: str(path) for name, path in paths.items()}
    tasks = [t for t in _tasks() if "ansible.builtin.file" in t]
    run = inst._sshd_run(tmp_path, tasks, extra)
    check = run("--check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert inst._changed(check.stdout) == 3, check.stdout
    assert all(path.exists() for path in paths.values())
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert inst._changed(first.stdout) == 3, first.stdout
    assert not any(path.exists() for path in paths.values())
    # The key directory and other files in it stay.
    assert keys_dir.is_dir() and other.read_text(encoding="utf-8") == "key\n"
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    assert inst._changed(second.stdout) == 0, second.stdout


def _inputs(group: Any, addr: Any) -> List[str]:
    args: List[str] = []
    if group is not None:
        args += ["-e", json.dumps({"ostack_target_group": group})]
    if addr is not None:
        args += ["-e", json.dumps({"ostack_agent_addr": addr})]
    return args


ADDR = "192.0.2.10"


@pytest.mark.parametrize(
    ("inventory", "group", "addr", "message"),
    (
        ("[other]\nnode-0.example.com ansible_host=192.0.2.21\n", "lab", ADDR, GROUP_MSG),
        ("[lab]\n\n[other]\nnode-0.example.com\n", "lab", ADDR, GROUP_MSG),
        (inst.INVENTORY_OK, None, ADDR, GROUP_MSG),
        (inst.INVENTORY_OK, "", ADDR, GROUP_MSG),
        (inst.INVENTORY_OK, "all", ADDR, GROUP_MSG),
        (inst.INVENTORY_OK, "lab", None, ADDR_MSG),
        (inst.INVENTORY_OK, "lab", "192.0.2.0/24", ADDR_MSG),
        (inst.INVENTORY_OK, "lab", "agent.example.com", ADDR_MSG),
        (inst.INVENTORY_OK, "lab", "192.0.2.10,192.0.2.11", ADDR_MSG),
    ),
)
def test_uninstall_playbook_stops_on_bad_inputs(
    tmp_path: Path, inventory: str, group: Any, addr: Any, message: str
) -> None:
    # The real uninstall.yml: play 1 fails, so no node is ever contacted.
    ansible = _require_ansible()
    inv = tmp_path / "inventory"
    inv.write_text(inventory, encoding="utf-8")
    argv = [ansible, "-i", str(inv), str(PLAYBOOK), *_inputs(group, addr)]
    result = inst._run(argv, inst._ansible_env(tmp_path))
    assert result.returncode != 0, result.stdout + result.stderr
    assert message in result.stdout, result.stdout + result.stderr
    assert "no hosts matched" not in result.stdout + result.stderr
    assert "PLAY [Uninstall" not in result.stdout
    assert "node-0.example.com" not in result.stdout


def test_input_play_accepts_good_inputs(tmp_path: Path) -> None:
    ansible = _require_ansible()
    inv = tmp_path / "inventory"
    inv.write_text(inst.INVENTORY_OK, encoding="utf-8")
    play = dict(_check_play())
    play["vars_files"] = [str(inst.VARS_FILE)]
    path = tmp_path / "inputs.yml"
    path.write_text(yaml.safe_dump([play]), encoding="utf-8")
    argv = [ansible, "-i", str(inv), str(path), *_inputs("lab", ADDR)]
    result = inst._run(argv, inst._ansible_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert re.search(r"^localhost\s+: ok=2\s", result.stdout, re.MULTILINE), result.stdout


def test_ansible_syntax_check(tmp_path: Path) -> None:
    ansible = _require_ansible()
    inv = tmp_path / "inventory"
    inv.write_text("[lab]\nnode-0.example.com\n", encoding="utf-8")
    argv = [ansible, "--syntax-check", "-i", str(inv), str(PLAYBOOK), *_inputs("lab", ADDR)]
    result = inst._run(argv, inst._ansible_env(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("ansible-lint") is None, reason="ansible-lint not found")
def test_ansible_lint() -> None:
    result = inst._run(
        [str(shutil.which("ansible-lint")), str(PLAYBOOK)],
        dict(os.environ),
    )
    assert result.returncode == 0, result.stdout + result.stderr
