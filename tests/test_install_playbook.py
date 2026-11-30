"""Checks for the node wrapper Ansible installer (M4.6 parts 1 and 2a).

``node-wrapper/install-vars.yml`` must hold exactly the values of the manual
steps in ``node-wrapper/INSTALL.md`` and the log map of the wrapper, and
``node-wrapper/install.yml`` must validate its three required inputs before
any other task, then install the wrapper, the read-only user, its key file
and (controllers only) the sudoers file exactly as INSTALL.md does. The agent
itself never runs ansible.
"""

import base64
import ipaddress
import os
import re
import shutil
import subprocess  # nosec B404 - fixed argv, test only
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
NODE_WRAPPER = ROOT / "node-wrapper"
VARS_FILE = NODE_WRAPPER / "install-vars.yml"
PLAYBOOK = NODE_WRAPPER / "install.yml"
INSTALL = NODE_WRAPPER / "INSTALL.md"
WRAPPER = NODE_WRAPPER / "ostack-node-wrapper.sh"
REQUIRED_INPUTS = ("ostack_agent_pubkey_file", "ostack_agent_addr", "ostack_target_group")
FORBIDDEN_MODULES = ("shell", "command", "raw", "script")
VALIDATION_MODULES = ("ansible.builtin.assert", "ansible.builtin.fail", "ansible.builtin.set_fact")
TASK_KEYWORDS = frozenset(
    (
        "name",
        "run_once",
        "delegate_to",
        "become",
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


def _tasks() -> List[Dict[str, Any]]:
    return _plays()[0]["tasks"]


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
    assert set(v["ostack_log_dirs"]) == wrapper_dirs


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


def test_single_play_settings() -> None:
    plays = _plays()
    assert len(plays) == 1
    play = plays[0]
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


def test_validation_tasks_come_first() -> None:
    tasks = _tasks()
    flags = [_is_validation(t) for t in tasks]
    first_other = flags.index(False) if False in flags else len(tasks)
    # No validation task after a task that may change a node.
    assert not any(flags[first_other:])
    validation = tasks[:first_other]
    asserts = " ".join(str(t) for t in validation if _module(t) == "ansible.builtin.assert")
    for name in REQUIRED_INPUTS:
        assert f"{name} is defined" in asserts
    assert "ostack_target_group in groups" in asserts
    assert "ostack_agent_pubkey_file is abs" in asserts
    for regex in ("ostack_pubkey_regex", "ostack_agent_addr_regex", "ostack_group_regex"):
        assert f"is match({regex})" in asserts
    read = [i for i, t in enumerate(validation) if _module(t) == "ansible.builtin.set_fact"]
    check = [i for i, t in enumerate(validation) if "ostack_pubkey_regex" in str(t)]
    assert len(read) == 1 and len(check) == 1 and read[0] < check[0]


def test_modules_are_builtin_and_no_shell() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8")
    for task in _tasks():
        module = _module(task)
        assert module.startswith("ansible.builtin."), module
        assert module.rsplit(".", 1)[-1] not in FORBIDDEN_MODULES
    for name in FORBIDDEN_MODULES:
        # A module key sits at task level ("- name:" items are indented 4, keys
        # 6); "shell:" deeper down is the user module's login shell parameter.
        task_key = rf"^(?:\s*-\s*|\s{{0,6}})(?:ansible\.(?:builtin|legacy)\.)?{name}:"
        assert not re.search(task_key, text, re.MULTILINE), name
        assert not re.search(rf"ansible\.(?:builtin|legacy)\.{name}\b", text), name
    shells = re.findall(r"^\s*shell:.*$", text, re.MULTILINE)
    assert shells == ['        shell: "{{ ostack_ro_shell }}"']


def test_required_inputs_have_no_default() -> None:
    v = _vars()
    play = _plays()[0]
    for name in REQUIRED_INPUTS:
        assert name not in v
        assert name not in play.get("vars", {})
        assert f"{name} | default" not in PLAYBOOK.read_text(encoding="utf-8")
        assert f"{name}|default" not in PLAYBOOK.read_text(encoding="utf-8")


def test_key_is_read_without_logging_and_never_echoed() -> None:
    (read,) = [t for t in _tasks() if _module(t).endswith("set_fact")]
    assert read["no_log"] is True
    assert "rstrip=false" in read["ansible.builtin.set_fact"]["ostack_agent_pubkey"]
    for task in _tasks():
        body = task[_module(task)]
        if isinstance(body, dict) and "fail_msg" in body:
            assert "{{" not in body["fail_msg"]
            assert "ostack_agent_pubkey }}" not in body["fail_msg"]


# --- 5b. install.yml part 2a: wrapper, user, key file, sudoers ---------------

NODE_MODULES = frozenset(
    (
        "ansible.builtin.copy",
        "ansible.builtin.file",
        "ansible.builtin.user",
        "ansible.builtin.stat",
        "ansible.builtin.assert",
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
    registered = [t["register"] for t in _tasks() if "register" in t]
    assert registered
    for task in _tasks():
        assert task.get("changed_when") is not True
        assert "changed_when" not in task or task["changed_when"] is False
        assert "check_mode" not in task
        # Every task reading a registered result is skipped in check mode.
        if any(name in str(task[_module(task)]) for name in registered):
            assert task.get("when") == NOT_CHECK_MODE, task
        if "register" in task:
            assert task.get("when") == NOT_CHECK_MODE, task
    # The run_once key fact reaches every host only because serial is 1.
    assert _plays()[0]["serial"] == 1
    assert "once per batch" in text


def test_no_sshd_acl_or_handlers_yet() -> None:
    text = PLAYBOOK.read_text(encoding="utf-8").lower()
    for word in ("sshd_config", "setfacl", "acl", "handlers", "notify", "match user"):
        assert word not in text, word
    play = _plays()[0]
    assert "handlers" not in play
    for task in _tasks():
        assert "notify" not in task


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


@pytest.mark.skipif(shutil.which("ansible-playbook") is None, reason="ansible-playbook not found")
def test_ansible_syntax_check(tmp_path: Path) -> None:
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
