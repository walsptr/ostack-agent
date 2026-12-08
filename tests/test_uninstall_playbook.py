"""Checks for the node wrapper Ansible uninstaller (M4.6 parts 4a and 4b).

``node-wrapper/uninstall.yml`` reuses ``install-vars.yml``, validates its two
inputs in a first play on localhost, then on every node of the target group
removes the sshd Match block of ``install.yml`` (backup, ``sshd -t``, root
settings compared before and after with restore), checks that the read-only
user no longer gets the forced command, and removes the key file, the sudoers
file and the wrapper (part 4a). Then, gated by a getent lookup of the user,
it removes the log ACL entries of the user on the paths of ``install.yml``
step 5, the user's home (only when the passwd home is exactly
``ostack_ro_home`` and a real directory) and the user (part 4b). The
command tasks use a fixed argv: the read-only ``/usr/sbin/sshd -T`` and
``/usr/bin/getfacl``, and ``/usr/bin/setfacl --physical -x`` on batches of
the paths that have an entry of the user (M5.1 R3-7a, never in check mode).
"""

import grp
import ipaddress
import json
import os
import pwd
import re
import shutil
import subprocess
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
ACL = inst.ACL_MODULE
USER_EXISTS = "ostack_log_user.ansible_facts.getent_passwd[ostack_ro_user] is not none"
USER_MISSING = "ostack_log_user.ansible_facts.getent_passwd[ostack_ro_user] is none"
REMIND_NAME = "Remind to remove numeric ACL entries left by a removed user"
HOME_WHEN = [
    USER_EXISTS,
    "ostack_ro_home is match(ostack_ro_home_regex)",
    "ostack_log_user.ansible_facts.getent_passwd[ostack_ro_user][4] == ostack_ro_home",
    "ostack_ro_home_stat.stat.exists",
    "ostack_ro_home_stat.stat.isdir",
    "not ostack_ro_home_stat.stat.islnk",
]
# (module, register or None, name) of every node task, in order.
UNMARKED_NAME = "Refuse a Match block of the read-only user without the installer markers"
COMMENT_NAME = "Remove the old manual comment line above the Match block"
REREAD_NAME = "Read sshd_config again before the comment removal"
REREAD_STOP_NAME = "Stop when sshd_config changed since the start of the play (comment removal)"
STRIP_EXPR = (
    "ostack_sshd_config_before.content | b64decode"
    " | ostack_sshd_strip_legacy_comment(ostack_sshd_marker)"
)
LEGACY_COMMENT = "# ostack-agent read-only wrapper (node-wrapper/INSTALL.md)"
GETFACL_NAME = "Read the log ACLs of the current log files and subdirectories"
SELECT_NAME = "Select the paths with log ACL entries of the read-only user"
REPORT_NAME = "Report the log ACL entries of the read-only user to remove"
SETFACL_NAME = "Remove read access on the current log files and subdirectories"
SETFACL_DEFAULT_NAME = "Remove default read access on the current log subdirectories"
GETFACL_BIN = "/usr/bin/getfacl"
SETFACL_BIN = "/usr/bin/setfacl"
ACL_BATCH = 200
SEQUENCE = (
    ("ansible.builtin.slurp", "ostack_sshd_config_before", "Read sshd_config"),
    ("ansible.builtin.assert", None, UNMARKED_NAME),
    ("ansible.builtin.file", None, "Remove the agent key file"),
    (SSHD_T, "ostack_sshd_root_before", "Read the global sshd settings of root before the change"),
    ("ansible.builtin.slurp", "ostack_sshd_config_comment_check", REREAD_NAME),
    ("ansible.builtin.assert", None, REREAD_STOP_NAME),
    ("ansible.builtin.copy", "ostack_sshd_comment", COMMENT_NAME),
    ("ansible.builtin.blockinfile", "ostack_sshd_block", "Remove the Match block from sshd_config"),
    ("ansible.builtin.set_fact", None, "Collect the result of the sshd_config change"),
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
    ("ansible.builtin.getent", "ostack_log_user", "Look up the read-only user"),
    (ACL, None, "Remove the traverse access of the read-only user on the log root"),
    ("ansible.builtin.stat", "ostack_log_dir_stat", "Look up the service log directories"),
    (ACL, None, "Remove read access on the service log directories"),
    (ACL, None, "Remove default read access on the service log directories"),
    ("ansible.builtin.command", "ostack_log_getfacl", GETFACL_NAME),
    ("ansible.builtin.set_fact", None, SELECT_NAME),
    ("ansible.builtin.debug", None, REPORT_NAME),
    ("ansible.builtin.command", "ostack_log_setfacl", SETFACL_NAME),
    ("ansible.builtin.command", "ostack_log_setfacl_default", SETFACL_DEFAULT_NAME),
    ("ansible.builtin.stat", "ostack_ro_home_stat", "Look up the home of the read-only user"),
    ("ansible.builtin.file", None, "Remove the home of the read-only user"),
    ("ansible.builtin.user", None, "Remove the read-only user"),
    ("ansible.builtin.debug", None, REMIND_NAME),
)
# Tasks that must be identical to their install.yml counterparts.
SAME_AS_INSTALL = (
    "Read sshd_config",
    "Read the global sshd settings of root before the change",
    "Reload sshd now",
    "Read the global sshd settings of root after the change",
    "Compare the global sshd settings of root before and after",
    "Restore sshd_config when the global settings changed",
    "Reload sshd after the restore",
    "Read the effective sshd settings of the read-only user",
    "Look up the read-only user",
    "Look up the service log directories",
)
# Values of install-vars.yml that must never be written again as literals.
NO_LITERALS = (
    "ostack_wrapper_path",
    "ostack_ro_user",
    "ostack_ro_home",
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
        # The only literal binaries are sshd, getfacl and setfacl.
        for binary in (inst.SSHD_BIN, GETFACL_BIN, SETFACL_BIN):
            text = text.replace(binary, "")
        assert not re.search(r"/(?:usr|etc|var|bin|sbin)/", text), text


def test_header_comment() -> None:
    header = _comment_header()
    assert 'TripleO "stack" user' in header
    assert "never by the agent" in header
    assert "Required inputs" in header
    assert "-e ostack_target_group=" in header
    assert "-e ostack_agent_addr=" in header
    assert "agent public key is not needed" in header
    assert "not yet removed" not in header
    assert "read-only getent lookup" in header
    assert "log ACL entries are removed first" in header
    assert "exactly ostack_ro_home" in header
    assert 'without "remove" or "force"' in header
    assert "running processes" in header
    assert "numeric uid" in header
    assert "ansible.posix.acl" in header
    assert "getfacl" in header
    assert "setfacl -x in batches of 200 paths" in header
    assert "without recursion" in header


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
    assert [t for t in _tasks() if "notify" in t] == [_task(COMMENT_NAME), block]


def test_legacy_comment_task() -> None:
    task = _task(COMMENT_NAME)
    assert set(task) == {"name", "ansible.builtin.copy", "register", "notify", "when"}
    body = dict(task["ansible.builtin.copy"])
    assert " ".join(body.pop("content").split()) == "{{ " + STRIP_EXPR + " }}"
    assert body == {
        "dest": inst.SSHD_CONFIG,
        "backup": True,
        "validate": f"{inst.SSHD_BIN} -t -f %s",
    }
    assert task["register"] == "ostack_sshd_comment"
    assert task["notify"] == "Reload sshd"
    # Written only when the filter changes the text.
    when = " ".join(task["when"].replace("( ", "(").replace(" )", ")").split())
    assert when == f"({STRIP_EXPR}) != (ostack_sshd_config_before.content | b64decode)"
    # After the refusal of unmarked blocks, the key file removal and the root
    # settings read; right before the block removal (same backup and checks).
    names = [t["name"] for t in _tasks()]
    index = names.index(COMMENT_NAME)
    assert names.index(UNMARKED_NAME) < names.index("Remove the agent key file") < index
    assert names.index("Read the global sshd settings of root before the change") < index
    assert names[index + 1] == "Remove the Match block from sshd_config"
    assert names[index + 2] == "Collect the result of the sshd_config change"


def test_comment_removal_is_preceded_by_a_second_read() -> None:
    # M5.1 R3-4 follow-up a: the comment removal writes the text of the first
    # read, so a second read right before it stops the play on any change.
    assert inst.assert_reread_before_writes(_tasks()) == 1
    assert _task(REREAD_NAME)["when"] == _task(COMMENT_NAME)["when"]
    # Same check and message as the adoption in install.yml.
    stop = _task(REREAD_STOP_NAME)["ansible.builtin.assert"]
    assert stop["fail_msg"] == inst.REREAD_MSG
    assert _install_task(inst.REREAD_STOP_NAME)["ansible.builtin.assert"]["fail_msg"] == (
        inst.REREAD_MSG
    )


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


def _part_4a() -> List[Dict[str, Any]]:
    tasks = _tasks()
    return tasks[: tasks.index(_task("Look up the read-only user"))]


def _part_4b() -> List[Dict[str, Any]]:
    tasks = _tasks()
    return tasks[tasks.index(_task("Look up the read-only user")) :]


def test_files_are_removed_on_every_host() -> None:
    files = [t for t in _part_4a() if inst._module(t) == "ansible.builtin.file"]
    assert [t["ansible.builtin.file"] for t in files] == [
        {"path": inst._ref("ostack_key_file"), "state": "absent"},
        {"path": inst._ref("ostack_sudoers_file"), "state": "absent"},
        {"path": inst._ref("ostack_wrapper_path"), "state": "absent"},
    ]
    for task in files:
        assert set(task) == {"name", "ansible.builtin.file"}
    # The key file goes first (after the read-only sshd_config check), before
    # the sshd block; sudoers and the wrapper go last in part 4a, after the
    # sshd checks, before the user.
    assert _tasks()[2] == files[0]
    assert _part_4a()[-2:] == files[1:]
    # Neither the key directory nor the controller group is used.
    text = str(_plays())
    assert "ostack_keys_dir" not in text
    assert "ostack_controller_group" not in text
    # Part 4a never touches the user or the log ACLs.
    for word in ("ostack_log", "ostack_ro_home", "ansible.builtin.user", "ansible.posix", "acl"):
        assert word not in str(_part_4a()), word


def test_unmarked_block_check_comes_first() -> None:
    read, refuse = _tasks()[:2]
    assert read == _install_task("Read sshd_config")
    assert refuse["name"] == UNMARKED_NAME
    assert set(refuse) == {"name", "ansible.builtin.assert", "vars"}
    body = refuse["ansible.builtin.assert"]
    assert body["that"] == ["ostack_sshd_plan.markers_ok", "ostack_sshd_plan.unmarked == 0"]
    assert body["quiet"] is True
    msg = " ".join(body["fail_msg"].split())
    assert "{{" not in msg
    assert "Match block of the read-only user without the installer markers" in msg
    assert "Nothing was changed on this node" in msg
    assert "INSTALL.md" in msg
    plan = " ".join(refuse["vars"]["ostack_sshd_plan"].split())
    assert plan == f"{{{{ ostack_sshd_config_before.content | b64decode | {inst.SCAN_ARGS} }}}}"
    collect = _task("Collect the result of the sshd_config change")
    assert collect["ansible.builtin.set_fact"] == {
        "ostack_sshd_changed": (
            "{{ ostack_sshd_comment is changed or ostack_sshd_block is changed }}"
        ),
        "ostack_sshd_backup": (
            "{{ ostack_sshd_comment.backup_file"
            " | default(ostack_sshd_block.backup_file | default('')) }}"
        ),
    }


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
            assert module.startswith("ansible.builtin.") or module == ACL, module
            if module == SSHD_T:
                assert inst._is_sshd_t(task) or task["name"] in ACL_COMMANDS, task
            else:
                assert module.rsplit(".", 1)[-1] not in inst.FORBIDDEN_MODULES
    commands = [t for t in _tasks() if inst._module(t) == SSHD_T]
    sshd_t = [t for t in commands if inst._is_sshd_t(t)]
    assert len(sshd_t) == 3
    assert [t["name"] for t in commands if t not in sshd_t] == list(ACL_COMMANDS)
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
    assert commands == ["      ansible.builtin.command:"] * (len(sshd_t) + len(ACL_COMMANDS))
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


def _precheck_and_key_tasks() -> List[Dict[str, Any]]:
    return _tasks()[:3]


@pytest.mark.parametrize(
    "tail",
    (
        "Match User ostack-ro\n    ForceCommand /bin/true\n",
        "\n".join(inst._vars()["ostack_sshd_match_lines"]) + "\n",
        "match user ostack-ro\n",
        # Marked and unmarked together; broken markers.
        inst._rendered_block(inst._vars()) + "Match User ostack-ro\n",
        inst._rendered_block(inst._vars()) * 2,
    ),
)
def test_unmarked_block_stops_before_any_change(tmp_path: Path, tail: str) -> None:
    _require_ansible()
    config = tmp_path / "sshd_config"
    original = SAMPLE_HEAD + tail
    config.write_text(original, encoding="utf-8")
    key = tmp_path / "ro-key"
    key.write_text("x\n", encoding="utf-8")
    extra = {"ostack_sshd_config": str(config), "ostack_key_file": str(key)}
    run = inst._sshd_run(tmp_path, _precheck_and_key_tasks(), extra)
    for args in (("--check",), ()):
        result = run(*args)
        assert result.returncode != 0
        assert "Nothing was changed on this node" in result.stdout, result.stdout
        assert "Remove the agent key file" not in result.stdout
        assert key.read_text(encoding="utf-8") == "x\n"
        assert config.read_text(encoding="utf-8") == original
    assert _backups(tmp_path) == []


@pytest.mark.parametrize("marked", (True, False))
def test_marked_or_no_block_passes_the_check(tmp_path: Path, marked: bool) -> None:
    _require_ansible()
    config = tmp_path / "sshd_config"
    original = SAMPLE_HEAD + (inst._rendered_block(inst._vars()) if marked else "") + SAMPLE_TAIL
    config.write_text(original, encoding="utf-8")
    key = tmp_path / "ro-key"
    key.write_text("x\n", encoding="utf-8")
    extra = {"ostack_sshd_config": str(config), "ostack_key_file": str(key)}
    result = inst._sshd_run(tmp_path, _precheck_and_key_tasks(), extra)()
    assert result.returncode == 0, result.stdout + result.stderr
    assert not key.exists()
    assert config.read_text(encoding="utf-8") == original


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


def _comment_and_removal_tasks() -> List[Dict[str, Any]]:
    """Comment and block removal, without sshd -t validation and the reload handler."""
    comment = dict(_task(COMMENT_NAME))
    body = dict(comment["ansible.builtin.copy"])
    del body["validate"]
    comment["ansible.builtin.copy"] = body
    del comment["notify"]
    return [
        _task("Read sshd_config"),
        _task(REREAD_NAME),
        _task(REREAD_STOP_NAME),
        comment,
        _removal_task(),
    ]


@pytest.mark.parametrize(
    ("above", "removed"),
    (
        (LEGACY_COMMENT + "\n", True),
        (LEGACY_COMMENT + "  \n", True),
        ("", False),
        (LEGACY_COMMENT + "\n\n", False),
        ("# ostack-agent read-only wrapper\n", False),
        ("#" + LEGACY_COMMENT + "\n", False),
    ),
)
def test_legacy_comment_is_removed_with_the_block(
    tmp_path: Path, above: str, removed: bool
) -> None:
    _require_ansible()
    original = SAMPLE_HEAD + above + inst._rendered_block(inst._vars())
    expected = SAMPLE_HEAD + ("" if removed else above)
    config = tmp_path / "sshd_config"
    config.write_text(original, encoding="utf-8")
    run = inst._sshd_run(
        tmp_path, _comment_and_removal_tasks(), {"ostack_sshd_config": str(config)}
    )
    check = run("--check", "--diff")
    assert check.returncode == 0, check.stdout + check.stderr
    assert inst._changed(check.stdout) == (2 if removed else 1), check.stdout
    if removed:
        assert "-" + LEGACY_COMMENT in check.stdout, check.stdout
    assert config.read_text(encoding="utf-8") == original
    assert _backups(tmp_path) == []
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert config.read_text(encoding="utf-8") == expected
    # The oldest backup is the original file (the one a restore would use).
    backups = _backups(tmp_path)
    assert len(backups) == (2 if removed else 1)
    assert original in [b.read_text(encoding="utf-8") for b in backups]
    for args in ((), ("--check", "--diff")):
        again = run(*args)
        assert again.returncode == 0, again.stdout + again.stderr
        assert inst._changed(again.stdout) == 0, again.stdout
    assert config.read_text(encoding="utf-8") == expected


def test_comment_removal_stops_when_sshd_config_changed_during_the_play(
    tmp_path: Path,
) -> None:
    _require_ansible()
    original = SAMPLE_HEAD + LEGACY_COMMENT + "\n" + inst._rendered_block(inst._vars())
    config = tmp_path / "sshd_config"
    config.write_text(original, encoding="utf-8")
    tasks = inst.with_task_before(_comment_and_removal_tasks(), REREAD_NAME, inst.changing_task())
    result = inst._sshd_run(tmp_path, tasks, {"ostack_sshd_config": str(config)})()
    assert result.returncode != 0, result.stdout
    assert inst.REREAD_MSG in " ".join(result.stdout.split()), result.stdout
    # The change of the other writer stays; no write, no backup.
    assert config.read_text(encoding="utf-8") == original + inst.CHANGED_LINE + "\n"
    assert _backups(tmp_path) == []
    assert f"TASK [{COMMENT_NAME}]" not in result.stdout
    assert "TASK [Remove the Match block from sshd_config]" not in result.stdout


def test_comment_removal_keeps_jinja_like_text(tmp_path: Path) -> None:
    # Jinja syntax in sshd_config is plain text: never rendered (no "49").
    _require_ansible()
    jinja = "# note {{ 7*7 }} {% raw %} {#\n"
    head = SAMPLE_HEAD + jinja
    original = head + LEGACY_COMMENT + "\n" + inst._rendered_block(inst._vars())
    config = tmp_path / "sshd_config"
    config.write_text(original, encoding="utf-8")
    run = inst._sshd_run(
        tmp_path, _comment_and_removal_tasks(), {"ostack_sshd_config": str(config)}
    )
    check = run("--check", "--diff")
    assert check.returncode == 0, check.stdout + check.stderr
    assert inst._changed(check.stdout) == 2, check.stdout
    assert config.read_text(encoding="utf-8") == original
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert config.read_text(encoding="utf-8") == head
    assert "49" not in config.read_text(encoding="utf-8")
    again = run()
    assert again.returncode == 0, again.stdout + again.stderr
    assert inst._changed(again.stdout) == 0, again.stdout
    assert config.read_text(encoding="utf-8") == head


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
    extra = {
        "ostack_sshd_config": str(config),
        "ostack_sshd_root_before": {"stdout_lines": before},
        "ostack_sshd_root_after": {"stdout_lines": after},
        "ostack_sshd_backup": str(saved) if backup else "",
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
    extra = {"ostack_sshd_ro": {"stdout_lines": lines}, "ostack_sshd_changed": changed}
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
    tasks = [t for t in _part_4a() if "ansible.builtin.file" in t]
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
    # install.yml has its own syntax check in tests/test_install_playbook.py.
    ansible = _require_ansible()
    inst._require_posix_acl()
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


# --- 5. part 4b: log ACLs, home and user --------------------------------------

ACL_PAIRS = (
    (
        "Remove the traverse access of the read-only user on the log root",
        "Allow the read-only user to traverse the log root",
    ),
    (
        "Remove read access on the service log directories",
        "Grant read access on the service log directories",
    ),
    (
        "Remove default read access on the service log directories",
        "Grant default read access on the service log directories",
    ),
)
# The current content below the service directories: getfacl + setfacl in
# batches (M5.1 R3-7a) instead of one acl task per found file.
ACL_COMMANDS = (GETFACL_NAME, SETFACL_NAME, SETFACL_DEFAULT_NAME)
HOME_STAT_NAME = "Look up the home of the read-only user"
HOME_NAME = "Remove the home of the read-only user"
USER_NAME = "Remove the read-only user"
# Read-only tasks of part 4b that are not gated (identical to install.yml).
UNGATED = (
    "Look up the read-only user",
    "Look up the service log directories",
    SELECT_NAME,
)


def _acls() -> List[Dict[str, Any]]:
    return [t for t in _tasks() if inst._module(t) == ACL]


def test_acl_tasks_mirror_install_step_5() -> None:
    assert [t["name"] for t in _acls()] == [u for u, _ in ACL_PAIRS]
    for un_name, in_name in ACL_PAIRS:
        un, ins = _task(un_name), _install_task(in_name)
        assert set(un) == set(ins), un_name
        expected = dict(ins[ACL])
        del expected["permissions"]
        expected["state"] = "absent"
        assert un[ACL] == expected, un_name
        for key in ("loop", "loop_control"):
            assert un.get(key) == ins.get(key), (un_name, key)
        # Same conditions, but the check mode gate of install.yml becomes
        # "the user exists" (in every mode).
        assert ins["when"][0] == inst.USER_GATE
        assert un["when"] == [USER_EXISTS] + ins["when"][1:], un_name
    # Same set of (path, default) as install.yml; the content below the
    # service directories is handled by getfacl + setfacl in both playbooks
    # (R3-7a here, R3-7b in install.yml).
    paths = {(t[ACL]["path"], bool(t[ACL].get("default"))) for t in _acls()}
    install = {(t[ACL]["path"], bool(t[ACL].get("default"))) for t in inst._acls()}
    assert paths == install
    assert "{{ item.path }}" not in {p for p, _ in install}


def test_acl_tasks_never_recurse_or_follow() -> None:
    # Updated deliberately for R3-7a: getfacl and setfacl now appear, but only
    # in the three ACL command tasks; "--recursive" only on the read-only
    # getfacl, never on setfacl; no find task and no acl task per file.
    for task in _acls():
        body = task[ACL]
        assert body["follow"] is False
        assert body["etype"] == "user"
        assert body["entity"] == inst._ref("ostack_ro_user")
        assert body["state"] == "absent"
        for key in ("recursive", "recurse", "permissions", "entry", "owner", "group", "mode"):
            assert key not in body, key
        assert "loop" not in task or task["loop"] == "{{ ostack_log_dir_stat.results }}"
        assert "item.path" not in str(task)
    text = PLAYBOOK.read_text(encoding="utf-8")
    for word in ("recursive:", "recurse:", "follow: true", "follow: yes", "ansible.builtin.find"):
        assert word not in text, word
    recurse = [t for t in _tasks() if {"recurse", "recursive"} & set(inst._params(t))]
    assert recurse == []
    for task in _tasks():
        flat = str(task)
        if task["name"] not in ACL_COMMANDS:
            assert GETFACL_BIN not in flat and SETFACL_BIN not in flat, task["name"]
        if task["name"] != GETFACL_NAME:
            assert "--recursive" not in flat and "'-R'" not in flat, task["name"]
    for name in (SETFACL_NAME, SETFACL_DEFAULT_NAME):
        argv = _task(name)[SSHD_T]["argv"]
        assert "--physical" in argv
        for flag in ("-R", "--recursive", "-L", "--logical", "-b", "-k", "--restore", "-M", "-X"):
            assert f"'{flag}'" not in argv, (name, flag)
        assert "--set" not in argv and "'-m'" not in argv


GETFACL_ARGV = [
    GETFACL_BIN,
    "--absolute-names",
    "--physical",
    "--recursive",
    "--skip-base",
    "--",
    "{{ ostack_log_root }}/{{ item.item }}",
]
SETFACL_ARGV = "{{ ['/usr/bin/setfacl', '--physical', '-x', '%s' ~ ostack_ro_user, '--'] + item }}"
SELECT_EXPR = (
    "{{ ostack_log_getfacl.results | selectattr('stdout', 'defined')"
    " | map(attribute='stdout') | join('\n')"
    " | ostack_acl_entry_paths(ostack_ro_user, ostack_log_root) }}"
)
LC_C = {"LC_ALL": "C"}


def _failed_when(register: str) -> List[str]:
    return [
        f"{register}.rc != 0",
        f"{register}.rc != 1 or {register}.stderr_lines | length == 0"
        f" or {register}.stderr_lines | reject('match', ostack_acl_vanished_regex)"
        " | list | length > 0",
    ]


def _vanished(tool: str) -> Dict[str, str]:
    return {"ostack_acl_vanished_regex": rf"\A{tool}: .*: No such file or directory\Z"}


def _norm(value: Any) -> Any:
    # Whitespace is collapsed; the line feed of the join is checked by a separate assertion.
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, list):
        return [_norm(v) for v in value]
    return value


def test_getfacl_task_is_read_only_and_gated() -> None:
    task = _task(GETFACL_NAME)
    assert set(task) == {
        "name",
        SSHD_T,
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
    assert task[SSHD_T] == {"argv": GETFACL_ARGV}
    assert task["environment"] == LC_C
    assert task["check_mode"] is False
    assert task["changed_when"] is False
    assert task["loop"] == "{{ ostack_log_dir_stat.results }}"
    assert task["loop_control"] == {"label": "{{ item.item }}"}
    assert task["register"] == "ostack_log_getfacl"
    assert task["when"] == [USER_EXISTS] + inst.EXISTING_DIR_WHEN
    assert _norm(task["failed_when"]) == _failed_when("ostack_log_getfacl")
    assert task["vars"] == _vanished("getfacl")


def test_select_task_uses_the_pure_filter() -> None:
    task = _task(SELECT_NAME)
    assert set(task) == {"name", "ansible.builtin.set_fact"}
    body = task["ansible.builtin.set_fact"]
    assert list(body) == ["ostack_log_acl_paths"]
    value = body["ostack_log_acl_paths"]
    assert _norm(value) == _norm(SELECT_EXPR)
    # The getfacl outputs are joined with a real line feed (double-quoted
    # YAML), never with a backslash and an "n" (what a folded scalar keeps).
    assert "join('\n')" in value
    assert "\\n" not in value
    filters = inst.FILTER_PLUGINS / "ostack_acl.py"
    assert filters.is_file()
    assert "def ostack_acl_entry_paths(" in filters.read_text(encoding="utf-8")


RAW_JOIN_NL = "join('\\n')"


def _scalars(node: yaml.Node) -> Iterator[yaml.ScalarNode]:
    if isinstance(node, yaml.ScalarNode):
        yield node
    elif isinstance(node, yaml.SequenceNode):
        for item in node.value:
            yield from _scalars(item)
    elif isinstance(node, yaml.MappingNode):
        for key, item in node.value:
            yield from _scalars(key)
            yield from _scalars(item)


@pytest.mark.parametrize("playbook", [inst.PLAYBOOK, PLAYBOOK], ids=["install", "uninstall"])
def test_join_newline_only_in_double_quoted_scalars(playbook: Path) -> None:
    text = playbook.read_text(encoding="utf-8")
    raw = text.count(RAW_JOIN_NL)
    assert raw > 0
    found = 0
    for node in _scalars(yaml.compose(text)):
        if "join('\n')" in node.value:
            # Only a double-quoted scalar turns the escape into a real newline.
            assert node.style == '"', node.start_mark
            found += node.value.count("join('\n')")
        # A folded/literal/plain scalar would keep a backslash and an "n".
        assert RAW_JOIN_NL not in node.value, node.start_mark
    # Every join('\n') written in the file is one of the scalars above.
    assert found == raw


def test_report_task_counts_only() -> None:
    task = _task(REPORT_NAME)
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
    assert task["when"] == [USER_EXISTS]


@pytest.mark.parametrize(
    ("name", "entry", "kind", "register"),
    (
        (SETFACL_NAME, "u:", "access", "ostack_log_setfacl"),
        (SETFACL_DEFAULT_NAME, "d:u:", "default", "ostack_log_setfacl_default"),
    ),
)
def test_setfacl_tasks_are_batched_and_never_in_check_mode(
    name: str, entry: str, kind: str, register: str
) -> None:
    task = _task(name)
    assert set(task) == {
        "name",
        SSHD_T,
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
    assert task[SSHD_T] == {"argv": SETFACL_ARGV % entry}
    assert task["environment"] == LC_C
    assert task["loop"] == f"{{{{ ostack_log_acl_paths.{kind} | batch({ACL_BATCH}) | list }}}}"
    assert task["loop_control"] == {"label": "{{ item | length }} paths"}
    assert task["register"] == register
    assert task["changed_when"] is True
    assert "check_mode" not in task
    assert task["when"] == [USER_EXISTS, NOT_CHECK_MODE]
    assert _norm(task["failed_when"]) == _failed_when(register)
    assert task["vars"] == _vanished("setfacl")


def test_no_acl_task_loops_over_found_files() -> None:
    for task in _tasks():
        if inst._module(task) == ACL:
            assert "ostack_log_find" not in str(task)
            assert task.get("loop") in (None, "{{ ostack_log_dir_stat.results }}")
    assert "ostack_log_find" not in PLAYBOOK.read_text(encoding="utf-8")


def test_part_4b_is_gated_by_the_user_lookup() -> None:
    lookup = _task("Look up the read-only user")
    assert lookup["ansible.builtin.getent"] == inst.USER_LOOKUP
    # Runs in check mode too (no check_mode override, no condition).
    assert set(lookup) == {"name", "ansible.builtin.getent", "register"}
    # It comes right after the wrapper removal (ssh access already revoked).
    tasks = _tasks()
    assert tasks[tasks.index(lookup) - 1] == _task("Remove the wrapper")
    for task in _part_4b():
        if task["name"] in UNGATED:
            assert inst._module(task) in (
                "ansible.builtin.getent",
                "ansible.builtin.stat",
                "ansible.builtin.set_fact",
            )
            continue
        if task["name"] == REMIND_NAME:
            assert task["when"] == [USER_MISSING]
        else:
            assert task["when"][0] == USER_EXISTS, task["name"]


def test_acls_go_before_the_home_and_the_user() -> None:
    tasks = _tasks()
    acl = [tasks.index(t) for t in _acls()] + [tasks.index(_task(n)) for n in ACL_COMMANDS]
    home_stat = tasks.index(_task(HOME_STAT_NAME))
    home = tasks.index(_task(HOME_NAME))
    user = tasks.index(_task(USER_NAME))
    assert tasks.index(_task("Look up the read-only user")) < min(acl)
    assert max(acl) < home_stat < home < user
    assert [inst._module(t) for t in tasks].count("ansible.builtin.user") == 1


def test_home_is_removed_only_when_it_matches() -> None:
    stat = _task(HOME_STAT_NAME)
    assert stat["ansible.builtin.stat"] == {
        "path": inst._ref("ostack_ro_home"),
        "follow": False,
        "get_checksum": False,
    }
    assert stat["register"] == "ostack_ro_home_stat"
    assert stat["when"] == [USER_EXISTS]
    home = _task(HOME_NAME)
    assert home["ansible.builtin.file"] == {"path": inst._ref("ostack_ro_home"), "state": "absent"}
    assert home["when"] == HOME_WHEN
    assert set(home) == {"name", "ansible.builtin.file", "when"}


def test_user_is_removed_without_remove_or_force() -> None:
    user = _task(USER_NAME)
    assert user["ansible.builtin.user"] == {
        "name": inst._ref("ostack_ro_user"),
        "state": "absent",
        "remove": False,
    }
    assert user["when"] == [USER_EXISTS]
    assert set(user) == {"name", "ansible.builtin.user", "when"}
    text = PLAYBOOK.read_text(encoding="utf-8")
    assert not re.search(r"^\s*force:", text, re.MULTILINE)
    assert re.findall(r"^.*\bremove:.*$", text, re.MULTILINE) == ["        remove: false"]
    for word in ("userdel", "groupdel"):
        assert word not in text


def test_reminder_is_static() -> None:
    remind = _task(REMIND_NAME)
    msg = remind["ansible.builtin.debug"]["msg"]
    assert "{{" not in msg
    assert "numeric uid" in msg
    assert "by hand" in msg
    assert _tasks()[-1] == remind


@pytest.mark.parametrize(
    ("value", "ok"),
    (
        ("/var/lib/ostack-ro", True),
        ("/srv/ostack-ro", True),
        ("/", False),
        ("/etc", False),
        ("/var", False),
        ("", False),
        ("var/lib/ostack-ro", False),
        ("/var/lib/", False),
        ("//var/lib", False),
        ("/var/../etc", False),
        ("/var/./lib", False),
        ("/var/lib/.ssh", False),
        ("/var/lib/ostack ro", False),
        ("/var/lib/ostack-ro\n", False),
    ),
)
def test_home_regex(value: str, ok: bool) -> None:
    regex = inst._vars()["ostack_ro_home_regex"]
    assert bool(re.fullmatch(regex.replace(r"\A", "").replace(r"\Z", ""), value)) is ok
    assert bool(re.search(regex, value)) is ok
    assert re.search(regex, inst._vars()["ostack_ro_home"])


# --- 5b. part 4b dynamic runs on localhost -----------------------------------


def _passwd(home: str) -> List[str]:
    return ["x", "990", "990", "ostack-agent read-only", home, "/bin/bash"]


def _lookup(user: str, entry: Any) -> Dict[str, Any]:
    return {"ansible_facts": {"getent_passwd": {user: entry}}}


def _home_tasks() -> List[Dict[str, Any]]:
    """Home lookup and removal, the user task as a debug marker, the reminder."""
    tasks = []
    for name in (HOME_STAT_NAME, HOME_NAME, USER_NAME, REMIND_NAME):
        task = dict(_task(name))
        if "ansible.builtin.user" in task:
            del task["ansible.builtin.user"]
            task["ansible.builtin.debug"] = {"msg": "fake user removal"}
        tasks.append(task)
    return tasks


TEST_USER = "ostack-ro-test"


@pytest.mark.parametrize(
    ("kind", "passwd_home", "removed", "user_removed"),
    (
        ("dir", "same", True, True),
        ("dir", "/var/lib/ostack-ro", False, True),
        ("dir", "same/", False, True),
        ("symlink", "same", False, True),
        ("file", "same", False, True),
        ("missing", "same", False, True),
        ("dir", None, False, False),
    ),
)
def test_home_and_user_conditions_with_ansible(
    tmp_path: Path, kind: str, passwd_home: Any, removed: bool, user_removed: bool
) -> None:
    _require_ansible()
    home = tmp_path / "data" / "ostack-ro"
    (tmp_path / "data").mkdir()
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("keep\n", encoding="utf-8")
    if kind == "dir":
        home.mkdir()
        (home / ".bashrc").write_text("# skel\n", encoding="utf-8")
    elif kind == "symlink":
        home.symlink_to(target, target_is_directory=True)
    elif kind == "file":
        home.write_text("file\n", encoding="utf-8")
    if passwd_home is None:
        entry = None
    else:
        entry = _passwd(passwd_home.replace("same", str(home)))
    extra = {
        "ostack_ro_user": TEST_USER,
        "ostack_ro_home": str(home),
        "ostack_log_user": _lookup(TEST_USER, entry),
    }
    run = inst._sshd_run(tmp_path, _home_tasks(), extra)
    present = home.exists() or home.is_symlink()
    check = run("--check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert (home.exists() or home.is_symlink()) is present
    assert inst._changed(check.stdout) == int(removed), check.stdout
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert inst._changed(first.stdout) == int(removed), first.stdout
    assert ("fake user removal" in first.stdout) is user_removed
    assert ("numeric uid" in first.stdout) is (entry is None)
    if removed:
        assert not home.exists() and not home.is_symlink()
    else:
        assert (home.exists() or home.is_symlink()) is present
    # A symlinked home is never followed.
    assert (target / "keep").read_text(encoding="utf-8") == "keep\n"
    second = run()
    assert second.returncode == 0, second.stdout + second.stderr
    assert inst._changed(second.stdout) == 0, second.stdout


def _task_output(stdout: str, name: str) -> str:
    """Output lines of one task of an ansible-playbook run."""
    after = stdout.split(f"TASK [{name}]", 1)[1]
    after = after.split("\n", 1)[1]
    return re.split(r"^(?:TASK \[|PLAY RECAP)", after, maxsplit=1, flags=re.MULTILINE)[0]


@pytest.mark.parametrize(
    ("home", "passwd_home"),
    (
        ("/etc", "/var/lib/ostack-ro"),
        # Even when the passwd home matches, a top-level path is refused.
        ("/etc", "/etc"),
        ("/", "/"),
        ("/var/lib/../../etc", "/var/lib/../../etc"),
    ),
)
def test_home_override_removes_nothing(tmp_path: Path, home: str, passwd_home: str) -> None:
    # "-e ostack_ro_home=/etc": the removal task is skipped in both modes.
    _require_ansible()
    extra = {
        "ostack_ro_user": TEST_USER,
        "ostack_ro_home": home,
        "ostack_log_user": _lookup(TEST_USER, _passwd(passwd_home)),
    }
    run = inst._sshd_run(tmp_path, _home_tasks()[:2], extra)
    for args in (("--check",), ()):
        result = run(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert inst._changed(result.stdout) == 0, result.stdout
        section = _task_output(result.stdout, HOME_NAME)
        assert section.strip().startswith("skipping: [localhost]"), result.stdout
    assert Path("/etc").is_dir()


def _setfacl(*args: str) -> None:
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [str(shutil.which("setfacl")), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _acl_slice() -> List[Dict[str, Any]]:
    """Part 4b from the lookup to the last ACL task (no home, no user)."""
    part = _part_4b()
    last = part.index(_task(SETFACL_DEFAULT_NAME))
    assert last > max(part.index(t) for t in _acls())
    return part[: last + 1]


def test_acl_removal_on_a_tmp_tree(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    group = grp.getgrgid(os.getgid()).gr_name
    t, install_argv, env = inst._acl_run_setup(tmp_path, me)
    trees = (t["root"], t["outside"])
    granted = inst._run(install_argv, env)
    assert granted.returncode == 0, granted.stdout + granted.stderr
    # Entries of another entity (a group) must stay.
    _setfacl("-m", f"g:{group}:r-x", str(t["root"]))
    _setfacl("-m", f"g:{group}:r-x,d:g:{group}:r-x", str(t["real"]))
    _setfacl("-m", f"g:{group}:r--", str(t["sub"] / "rotated.log.1"))
    named = f"user:{me}:"
    assert any(e.startswith(named) for e in inst._entries(t["real"]))
    assert any(e.startswith("default:" + named) for e in inst._entries(t["sub"]))
    acl_before = inst._getfacl(*trees)
    owners_before = inst._owners_modes(*trees)
    outside_before = inst._getfacl(t["outside"])

    run = inst._sshd_run(
        tmp_path, _acl_slice(), {"ostack_log_root": str(t["root"]), "ostack_ro_user": me}
    )
    check = run("--check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert inst._changed(check.stdout) > 0, check.stdout
    assert inst._getfacl(*trees) == acl_before

    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert inst._changed(first.stdout) > 0, first.stdout
    for dirpath, dirnames, filenames in os.walk(str(t["root"])):
        for name in [""] + dirnames + filenames:
            path = Path(dirpath) / name if name else Path(dirpath)
            if path.is_symlink():
                continue
            entries = inst._entries(path)
            assert not any(e.startswith((named, "default:" + named)) for e in entries), path
    # Other entities keep their entries; symlink targets were never touched.
    assert f"group:{group}:r-x" in inst._entries(t["root"])
    assert f"group:{group}:r-x" in inst._entries(t["real"])
    assert f"default:group:{group}:r-x" in inst._entries(t["real"])
    assert f"group:{group}:r--" in inst._entries(t["sub"] / "rotated.log.1")
    assert inst._getfacl(t["outside"]) == outside_before
    assert not t["missing"].exists() and not t["missing"].is_symlink()
    assert inst._owners_modes(*trees) == owners_before

    converged = inst._getfacl(*trees)
    for args in ((), ("--check",)):
        again = run(*args)
        assert again.returncode == 0, again.stdout + again.stderr
        assert inst._changed(again.stdout) == 0, again.stdout
    assert inst._getfacl(*trees) == converged


def test_missing_user_skips_part_4b(tmp_path: Path) -> None:
    missing = "ostack-ro-missing-test"
    try:
        pwd.getpwnam(missing)
    except KeyError:
        pass
    else:
        pytest.skip(f"user {missing} exists on this host")
    me = pwd.getpwuid(os.getuid()).pw_name
    t, install_argv, env = inst._acl_run_setup(tmp_path, me)
    granted = inst._run(install_argv, env)
    assert granted.returncode == 0, granted.stdout + granted.stderr
    home = tmp_path / "home"
    home.mkdir()
    trees = (t["root"], t["outside"])
    acl_before = inst._getfacl(*trees)
    extra = {
        "ostack_log_root": str(t["root"]),
        "ostack_ro_user": missing,
        "ostack_ro_home": str(home),
    }
    run = inst._sshd_run(tmp_path, _part_4b(), extra)
    for args in (("--check",), ()):
        result = run(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert inst._changed(result.stdout) == 0, result.stdout
        assert "numeric uid" in result.stdout
        assert inst._getfacl(*trees) == acl_before
        assert home.is_dir()
        # getfacl and setfacl never run without the user; the report too.
        for name in (GETFACL_NAME, REPORT_NAME, SETFACL_NAME, SETFACL_DEFAULT_NAME):
            section = _task_output(result.stdout, name)
            assert re.search(r"^(?:ok|changed|failed|fatal):", section, re.MULTILINE) is None, (
                name,
                section,
            )


ODD_NAMES = ("a b.log", "back\\slash.log", "nl\nx.log", "lit\\040x.log", "ü.log", "-x.log")


def test_acl_removal_of_more_than_one_batch(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    t, _, _ = inst._acl_run_setup(tmp_path, me)
    many = t["real"] / "many"
    many.mkdir()
    for index in range(260):
        (many / f"{index:03d}.log.gz").write_text("x\n", encoding="utf-8")
    for name in ODD_NAMES:
        (t["real"] / name).write_text("x\n", encoding="utf-8")
    # Grant like install.yml step 5 (setfacl directly: faster than one acl
    # task per file), only on real directories of the tree.
    for path in (t["root"] / d for d in inst._vars()["ostack_log_dirs"]):
        if path.is_dir() and not path.is_symlink():
            _setfacl("-R", "-P", "-m", f"u:{me}:rX", str(path))
            _setfacl("-R", "-P", "-d", "-m", f"u:{me}:rX", str(path))
    _setfacl("-m", f"u:{me}:x", str(t["root"]))
    named = f"user:{me}:"
    assert named + "r--" in inst._entries(many / "259.log.gz")
    trees = (t["root"], t["outside"])
    acl_before = inst._getfacl(*trees)
    outside_before = inst._getfacl(t["outside"])

    run = inst._sshd_run(
        tmp_path, _acl_slice(), {"ostack_log_root": str(t["root"]), "ostack_ro_user": me}
    )
    check = run("--check")
    assert check.returncode == 0, check.stdout + check.stderr
    assert inst._changed(check.stdout) > 0, check.stdout
    assert inst._getfacl(*trees) == acl_before
    # Only counts are printed, never paths.
    report = _task_output(check.stdout, REPORT_NAME)
    assert "changed: [localhost]" in report, report
    assert "many" not in report and ".log" not in report, report

    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    access = _task_output(first.stdout, SETFACL_NAME)
    assert f"(item={ACL_BATCH} paths)" in access, access
    assert access.count("changed: [localhost]") == 2, access
    for dirpath, dirnames, filenames in os.walk(str(t["root"])):
        for name in [""] + dirnames + filenames:
            path = Path(dirpath) / name if name else Path(dirpath)
            if path.is_symlink():
                continue
            entries = inst._entries(path)
            if path == t["root"]:
                continue
            assert not any(e.startswith((named, "default:" + named)) for e in entries), path
    assert inst._getfacl(t["outside"]) == outside_before

    converged = inst._getfacl(*trees)
    for args in ((), ("--check",)):
        again = run(*args)
        assert again.returncode == 0, again.stdout + again.stderr
        assert inst._changed(again.stdout) == 0, again.stdout
    assert inst._getfacl(*trees) == converged


def _getfacl_files(path: Path) -> List[Path]:
    """Paths in the order of the playbook's getfacl run on one directory."""
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [
            str(shutil.which("getfacl")),
            "--absolute-names",
            "--physical",
            "--recursive",
            "--skip-base",
            "--",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    assert result.returncode == 0, result.stderr
    prefix = "# file: "
    return [
        Path(line[len(prefix) :]) for line in result.stdout.splitlines() if line.startswith(prefix)
    ]


def test_acl_removal_across_service_directories(tmp_path: Path) -> None:
    """The getfacl outputs of several directories are never glued together."""
    me = pwd.getpwuid(os.getuid()).pw_name
    t, _, _ = inst._acl_run_setup(tmp_path, me)
    dirs = [
        t["root"] / d
        for d in inst._vars()["ostack_log_dirs"]
        if (t["root"] / d).is_dir() and not (t["root"] / d).is_symlink()
    ]
    assert len(dirs) >= 2
    for path in dirs:
        for index in range(3):
            (path / f"svc-{index}.log").write_text("x\n", encoding="utf-8")
        _setfacl("-R", "-P", "-m", f"u:{me}:rX", str(path))
        _setfacl("-R", "-P", "-d", "-m", f"u:{me}:rX", str(path))
    first_dir, second_dir = dirs[0], dirs[1]
    # The last record of the first output and the first record of the second
    # one meet at the join: both must still be parsed as separate records.
    last_of_first = _getfacl_files(first_dir)[-1]
    first_of_second = _getfacl_files(second_dir)[0]
    named = f"user:{me}:"
    paths = dirs + [p for d in dirs for p in d.rglob("*") if not p.is_symlink()]
    assert last_of_first in paths and first_of_second in paths
    assert last_of_first.is_relative_to(first_dir) and first_of_second.is_relative_to(second_dir)
    for path in paths:
        assert named + ("r--" if path.is_file() else "r-x") in inst._entries(path), path

    run = inst._sshd_run(
        tmp_path, _acl_slice(), {"ostack_log_root": str(t["root"]), "ostack_ro_user": me}
    )
    first = run()
    assert first.returncode == 0, first.stdout + first.stderr
    assert inst._changed(first.stdout) > 0, first.stdout
    for path in [last_of_first, first_of_second] + paths:
        entries = inst._entries(path)
        assert not any(e.startswith((named, "default:" + named)) for e in entries), path

    again = run()
    assert again.returncode == 0, again.stdout + again.stderr
    assert inst._changed(again.stdout) == 0, again.stdout
    report = _task_output(again.stdout, REPORT_NAME)
    assert re.search(r'"access": "?0"?,', report), report
    assert re.search(r'"default": "?0"?\s', report), report


def _one_task_run(tmp_path: Path, name: str, extra: Dict[str, Any]) -> Any:
    me = pwd.getpwuid(os.getuid()).pw_name
    vars_ = {"ostack_ro_user": me, "ostack_log_user": _lookup(me, _passwd("/nonexistent"))}
    vars_.update(extra)
    return inst._sshd_run(tmp_path, [_task(name)], vars_)


def test_getfacl_tolerates_only_vanished_paths(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    t, _, _ = inst._acl_run_setup(tmp_path, me)
    stat = {"exists": True, "isdir": True, "islnk": False}
    gone = {"results": [{"item": "gone", "stat": stat}, {"item": t["real"].name, "stat": stat}]}
    run = _one_task_run(
        tmp_path, GETFACL_NAME, {"ostack_log_root": str(t["root"]), "ostack_log_dir_stat": gone}
    )
    for args in ((), ("--check",)):
        result = run(*args)
        assert result.returncode == 0, result.stdout + result.stderr
        assert inst._changed(result.stdout) == 0, result.stdout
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


def test_setfacl_tolerates_vanished_paths_and_skips_symlinks(tmp_path: Path) -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    t, _, _ = inst._acl_run_setup(tmp_path, me)
    kept = t["real"] / "kept.log"
    kept.write_text("x\n", encoding="utf-8")
    _setfacl("-m", f"u:{me}:r", str(kept), str(t["target"]))
    paths = {"access": [str(t["real"] / "gone.log"), str(kept)], "default": []}
    result = _one_task_run(tmp_path, SETFACL_NAME, {"ostack_log_acl_paths": paths})()
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"user:{me}:r--" not in inst._entries(kept)
    # A path that became a symlink since getfacl: setfacl --physical refuses
    # it, the target outside the tree keeps its entry and the task fails.
    target_before = inst._getfacl(t["target"])
    link = t["real"] / "link.log"
    assert link.is_symlink()
    paths = {"access": [str(link)], "default": []}
    result = _one_task_run(tmp_path, SETFACL_NAME, {"ostack_log_acl_paths": paths})()
    assert result.returncode != 0, result.stdout
    assert inst._getfacl(t["target"]) == target_before
    assert f"user:{me}:r--" in inst._entries(t["target"])


def test_real_user_is_removed(tmp_path: Path) -> None:
    # Needs root and useradd; creates and removes a throwaway system user.
    if os.geteuid() != 0 or shutil.which("useradd") is None:
        pytest.skip("needs root and useradd")
    user = "ostack-ro-pytest"
    try:
        pwd.getpwnam(user)
    except KeyError:
        pass
    else:
        pytest.skip(f"user {user} exists on this host")
    t, install_argv, env = inst._acl_run_setup(tmp_path, user)
    home = tmp_path / "home" / "ostack-ro"
    home.parent.mkdir()
    names = ("Create the read-only user", "Make the read-only user's home root-owned")
    create = [task for task in inst._tasks() if task["name"] in names]
    extra = {"ostack_ro_user": user, "ostack_ro_home": str(home), "ostack_log_root": str(t["root"])}
    try:
        made = inst._sshd_run(tmp_path, create, extra)()
        assert made.returncode == 0, made.stdout + made.stderr
        granted = inst._run(install_argv, env)
        assert granted.returncode == 0, granted.stdout + granted.stderr
        run = inst._sshd_run(tmp_path, _part_4b(), extra)
        check = run("--check")
        assert check.returncode == 0, check.stdout + check.stderr
        assert home.is_dir()
        pwd.getpwnam(user)
        first = run()
        assert first.returncode == 0, first.stdout + first.stderr
        assert not home.exists()
        with pytest.raises(KeyError):
            pwd.getpwnam(user)
        assert f"user:{user}:" not in inst._getfacl(t["root"])
        second = run()
        assert second.returncode == 0, second.stdout + second.stderr
        assert inst._changed(second.stdout) == 0, second.stdout
    finally:
        cleanup = [{"name": "cleanup", "ansible.builtin.user": {"name": user, "state": "absent"}}]
        inst._sshd_run(tmp_path, cleanup, {})()
