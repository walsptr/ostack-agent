import ast
import builtins
import copy
import dataclasses
import ipaddress
import json
import re
import subprocess
import time
from pathlib import Path

import pytest
import yaml

from ostack_agent import config as config_mod
from ostack_agent import tripleo_inventory as ti
from ostack_agent.config import Node, parse_config
from ostack_agent.tripleo_inventory import (
    InventoryConfig,
    InventoryError,
    build_config,
    config_data,
    render_config,
)

FIXTURES = Path(__file__).parent / "fixtures" / "rhosp" / "inventory"
MODULE = Path(ti.__file__)

LEAK_VALUES = (
    "FAKE-mysql-root-pw-0001",
    "FAKE-rabbit-pw-0002",
    "FAKE-keystone-token-0003",
    "FAKE-private-key-0004",
    "rabbit://",
)
LEAK_KEYS = ("mysql_root_password", "transport_url", "keystone_admin_token", "ssh_private_key")


def _load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _minimal(**groups):
    hostvars = {}
    inventory = {"_meta": {"hostvars": hostvars}}
    counter = 10
    for group, hosts in groups.items():
        inventory[group] = {"hosts": list(hosts)}
        for host in hosts:
            if host not in hostvars:
                hostvars[host] = {"ctlplane_ip": f"192.0.2.{counter}"}
                counter += 1
    return inventory


# --------------------------------------------------------------------------
# fixture (a): full overcloud
# --------------------------------------------------------------------------


def test_overcloud_mapping():
    result = build_config(_load("overcloud.json"), cloud="overcloud")
    assert isinstance(result, InventoryConfig)
    assert result.warnings == ()
    assert result.cloud == "overcloud"
    assert result.log_timezone == "UTC"
    assert result.nodes == (
        Node("overcloud-controller-0", "192.0.2.10", ("controller",)),
        Node("overcloud-controller-1", "192.0.2.11", ("controller",)),
        Node("overcloud-controller-2", "192.0.2.12", ("controller",)),
        Node("overcloud-computeinstanceha-0", "2001:db8::30", ("compute",)),
        Node("overcloud-novacompute-0", "192.0.2.20", ("compute",)),
        Node("overcloud-novacompute-1", "192.0.2.21", ("compute",)),
    )
    names = {node.name for node in result.nodes}
    assert "overcloud-cephstorage-0" not in names
    assert "undercloud" not in names


def test_overcloud_render_roundtrip():
    result = build_config(_load("overcloud.json"), cloud="overcloud", log_timezone="Asia/Jakarta")
    text = render_config(result)
    assert text.startswith(ti.HEADER)
    data = yaml.safe_load(text)
    assert data == config_data(result)
    assert list(data) == ["platform", "cloud", "ssh_user", "log_timezone", "agent", "nodes"]
    assert data["platform"] == "rhosp"
    assert data["ssh_user"] == "ostack-ro"
    assert data["agent"] == {"provider": "claude-code"}
    assert data["log_timezone"] == "Asia/Jakarta"
    parsed = parse_config(data)
    assert parsed.platform == "rhosp"
    assert parsed.cloud == "overcloud"
    assert parsed.ssh_user == "ostack-ro"
    assert parsed.log_timezone == "Asia/Jakarta"
    assert parsed.agent is not None and parsed.agent.provider == "claude-code"
    assert parsed.nodes == result.nodes


def test_render_is_deterministic():
    inventory = _load("overcloud.json")
    first = render_config(build_config(inventory, cloud="overcloud"))
    second = render_config(build_config(copy.deepcopy(inventory), cloud="overcloud"))
    assert first.encode() == second.encode()
    # Input order does not change the output either.
    reordered = dict(reversed(list(inventory.items())))
    reordered["Controller"] = {"hosts": list(reversed(inventory["Controller"]["hosts"]))}
    assert render_config(build_config(reordered, cloud="overcloud")) == first


def test_header_has_no_secret_words():
    assert not SECRET_WORD_RE.search(ti.HEADER)
    assert all(line.startswith("# ") for line in ti.HEADER.splitlines())


def test_result_is_frozen():
    result = build_config(_load("overcloud.json"), cloud="overcloud")
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.nodes = ()  # type: ignore[misc]
    assert isinstance(result.nodes, tuple)
    assert isinstance(result.warnings, tuple)


# --------------------------------------------------------------------------
# roles
# --------------------------------------------------------------------------


def test_host_in_both_groups_gets_both_roles_in_fixed_order():
    inventory = _minimal(Compute=["overcloud-hci-0"], Controller=["overcloud-hci-0"])
    (node,) = build_config(inventory, cloud="overcloud").nodes
    assert node.roles == ("controller", "compute")


@pytest.mark.parametrize("group", ["Compute", "ComputeInstanceHA", "ComputeDpdk", "Compute1"])
def test_compute_group_names_are_mapped(group):
    inventory = _minimal(Controller=["overcloud-controller-0"], **{group: ["overcloud-c-0"]})
    nodes = build_config(inventory, cloud="overcloud").nodes
    assert nodes[1] == Node("overcloud-c-0", "192.0.2.11", ("compute",))


@pytest.mark.parametrize(
    "group", ["compute", "Compute_nova", "Compute-HA", "nova_compute", "XCompute", "Controllerx"]
)
def test_other_groups_are_not_mapped(group):
    inventory = _minimal(Controller=["overcloud-controller-0"], **{group: ["overcloud-x-0"]})
    nodes = build_config(inventory, cloud="overcloud").nodes
    assert [node.name for node in nodes] == ["overcloud-controller-0"]


def test_nested_children_are_resolved():
    inventory = _minimal(Leaf=["overcloud-controller-0"], Leaf2=["overcloud-compute-0"])
    inventory["Middle"] = {"children": ["Leaf"]}
    inventory["Controller"] = {"children": ["Middle", "Missing"]}
    inventory["ComputeX"] = {"children": ["Leaf2"]}
    nodes = build_config(inventory, cloud="overcloud").nodes
    assert [(n.name, n.roles) for n in nodes] == [
        ("overcloud-controller-0", ("controller",)),
        ("overcloud-compute-0", ("compute",)),
    ]


def test_children_cycle_is_ignored():
    inventory = _minimal(Controller=["overcloud-controller-0"], A=["overcloud-controller-1"])
    inventory["Controller"]["children"] = ["A"]
    inventory["A"]["children"] = ["Controller", "A"]
    nodes = build_config(inventory, cloud="overcloud").nodes
    assert [n.name for n in nodes] == ["overcloud-controller-0", "overcloud-controller-1"]


def test_children_depth_is_capped():
    depth = ti.MAX_CHILDREN_DEPTH + 2
    inventory = _minimal(G0=["overcloud-controller-0"])
    for level in range(1, depth):
        inventory[f"G{level}"] = {"children": [f"G{level - 1}"]}
    inventory["Controller"] = {"children": [f"G{depth - 1}"]}
    with pytest.raises(InventoryError, match="nested deeper"):
        build_config(inventory, cloud="overcloud")
    # Exactly at the cap is fine.
    ok = _minimal(G0=["overcloud-controller-0"])
    for level in range(1, ti.MAX_CHILDREN_DEPTH):
        ok[f"G{level}"] = {"children": [f"G{level - 1}"]}
    ok["Controller"] = {"children": [f"G{ti.MAX_CHILDREN_DEPTH - 1}"]}
    assert len(build_config(ok, cloud="overcloud").nodes) == 1


def test_no_controller_is_an_error():
    inventory = _minimal(Compute=["overcloud-compute-0"])
    with pytest.raises(InventoryError, match="no host in group Controller"):
        build_config(inventory, cloud="overcloud")
    inventory["Controller"] = {"hosts": []}
    with pytest.raises(InventoryError, match="no host in group Controller"):
        build_config(inventory, cloud="overcloud")


# --------------------------------------------------------------------------
# fixture (c): custom controller role
# --------------------------------------------------------------------------


def test_custom_controller_group_gives_warning():
    result = build_config(_load("custom_controller.json"), cloud="overcloud")
    assert [n.name for n in result.nodes if "controller" in n.roles] == [
        "overcloud-controller-0",
        "overcloud-controller-1",
        "overcloud-controller-2",
    ]
    assert "overcloud-controlleropenstack-0" not in {n.name for n in result.nodes}
    assert result.warnings == (
        "inventory group ControllerOpenstack looks like a custom controller role and is "
        "not mapped; add its nodes to config.yaml by hand so ostack logs covers them",
    )
    assert "ControllerOpenstack" not in render_config(result)


def test_custom_controller_group_with_bad_name_uses_placeholder():
    inventory = _minimal(Controller=["overcloud-controller-0"])
    inventory["Controller$(id) 192.0.2.99"] = {"hosts": []}
    inventory["ControllerB"] = {}
    result = build_config(inventory, cloud="overcloud")
    assert len(result.warnings) == 2
    assert "<invalid group name>" in result.warnings[0]
    assert "$(id)" not in "".join(result.warnings)
    assert "ControllerB" in result.warnings[1]


# --------------------------------------------------------------------------
# fixture (b) and addresses
# --------------------------------------------------------------------------


def test_missing_ctlplane_ip_stops():
    with pytest.raises(InventoryError) as info:
        build_config(_load("missing_ctlplane_ip.json"), cloud="overcloud")
    assert str(info.value) == (
        "inventory: host overcloud-novacompute-1 has no ctlplane_ip; "
        "fix the inventory and run again"
    )


def test_unmapped_host_without_ctlplane_ip_is_fine():
    inventory = _minimal(Controller=["overcloud-controller-0"], CephStorage=["overcloud-ceph-0"])
    del inventory["_meta"]["hostvars"]["overcloud-ceph-0"]
    assert len(build_config(inventory, cloud="overcloud").nodes) == 1


def test_host_missing_from_hostvars_stops():
    inventory = _minimal(Controller=["overcloud-controller-0"])
    del inventory["_meta"]["hostvars"]["overcloud-controller-0"]
    with pytest.raises(InventoryError, match="has no ctlplane_ip"):
        build_config(inventory, cloud="overcloud")


@pytest.mark.parametrize(
    "value",
    [
        "192.0.2.999",
        "not-an-ip",
        " 192.0.2.10",
        "192.0.2.10/24",
        "fe80::1%eth0",
        "[2001:db8::1]",
        "overcloud-controller-0.example.com",
        "",
        10,
        ["192.0.2.10"],
        {"ip": "192.0.2.10"},
        True,
    ],
)
def test_invalid_ctlplane_ip_stops_without_echo(value):
    inventory = _minimal(Controller=["overcloud-controller-0"])
    inventory["_meta"]["hostvars"]["overcloud-controller-0"]["ctlplane_ip"] = value
    with pytest.raises(InventoryError) as info:
        build_config(inventory, cloud="overcloud")
    message = str(info.value)
    assert message == (
        "inventory: host overcloud-controller-0 has an invalid ctlplane_ip "
        "(must be an IPv4 or IPv6 address)"
    )


@pytest.mark.parametrize(
    "value",
    [
        "0.0.0.0",  # noqa: S104 - a refused address, nothing binds
        "::",
        "127.0.0.1",
        "127.1.2.3",
        "::1",
        "224.0.0.1",
        "239.1.2.3",
        "ff02::1",
        "169.254.10.20",
        "fe80::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.1.1",
        "::ffff:0.0.0.0",
    ],
)
def test_unusable_ctlplane_ip_stops_without_echo(value):
    inventory = _minimal(Controller=["overcloud-controller-0"])
    inventory["_meta"]["hostvars"]["overcloud-controller-0"]["ctlplane_ip"] = value
    with pytest.raises(InventoryError) as info:
        build_config(inventory, cloud="overcloud")
    assert str(info.value) == (
        "inventory: host overcloud-controller-0 has an unusable ctlplane_ip "
        "(unspecified, loopback, multicast or link-local address)"
    )
    assert value not in str(info.value)


@pytest.mark.parametrize("value", ["192.0.2.10", "10.0.0.5", "2001:db8::5", "::ffff:192.0.2.10"])
def test_usable_ctlplane_ip_is_accepted(value):
    inventory = _minimal(Controller=["overcloud-controller-0"])
    inventory["_meta"]["hostvars"]["overcloud-controller-0"]["ctlplane_ip"] = value
    (node,) = build_config(inventory, cloud="overcloud").nodes
    assert node.address == str(ipaddress.ip_address(value))


def test_check_params_is_public():
    ti.check_params("overcloud", "UTC")
    with pytest.raises(InventoryError):
        ti.check_params("-bad", "UTC")
    with pytest.raises(InventoryError):
        ti.check_params("overcloud", "Not/AZone")


def test_address_uses_ctlplane_ip_only():
    inventory = _minimal(Controller=["overcloud-controller-0"])
    hostvars = inventory["_meta"]["hostvars"]["overcloud-controller-0"]
    hostvars["ansible_host"] = "198.51.100.7"
    hostvars["internal_api_ip"] = "203.0.113.7"
    (node,) = build_config(inventory, cloud="overcloud").nodes
    assert node.address == "192.0.2.10"


def test_ipv6_address_is_normalized():
    inventory = _minimal(Controller=["overcloud-controller-0"])
    inventory["_meta"]["hostvars"]["overcloud-controller-0"]["ctlplane_ip"] = "2001:DB8:0::1"
    (node,) = build_config(inventory, cloud="overcloud").nodes
    assert node.address == "2001:db8::1"


@pytest.mark.parametrize("name", ["-oProxyCommand=x", "a b", "x" * 64, "host/1", "ho$t", ""])
def test_invalid_host_name_stops_with_fixed_message(name):
    inventory = _minimal(Controller=[name])
    with pytest.raises(InventoryError) as info:
        build_config(inventory, cloud="overcloud")
    assert str(info.value) == (
        "inventory: a host name is not a valid config node name "
        "(1-63 chars [A-Za-z0-9._-], starting with a letter or digit)"
    )


def test_missing_ip_with_bad_host_name_uses_placeholder():
    assert ti._show_host("bad host") == "<invalid host name>"
    assert ti._show_host(None) == "<invalid host name>"
    assert ti._show_host("overcloud-controller-0") == "overcloud-controller-0"


# --------------------------------------------------------------------------
# parameters
# --------------------------------------------------------------------------


@pytest.mark.parametrize("cloud", ["", "-x", "a b", "x" * 64, None, 5, "c/d"])
def test_invalid_cloud_is_rejected_without_echo(cloud):
    with pytest.raises(InventoryError) as info:
        build_config(_load("overcloud.json"), cloud=cloud)
    assert str(info.value).startswith("cloud: must be")
    if isinstance(cloud, str) and cloud:
        assert cloud not in str(info.value)


@pytest.mark.parametrize("tz", ["", "Mars/Olympus", "+0700", "../etc/passwd", None, 7])
def test_invalid_log_timezone_is_rejected(tz):
    with pytest.raises(InventoryError) as info:
        build_config(_load("overcloud.json"), cloud="overcloud", log_timezone=tz)
    assert str(info.value).startswith("log_timezone: must be")


def test_valid_log_timezone_offset():
    result = build_config(_load("overcloud.json"), cloud="overcloud", log_timezone="+07:00")
    assert parse_config(yaml.safe_load(render_config(result))).log_timezone == "+07:00"


# --------------------------------------------------------------------------
# structure and limits
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "inventory",
    [
        None,
        [],
        "text",
        {},
        {"_meta": []},
        {"_meta": {"hostvars": []}},
        {"_meta": {"hostvars": {}}, "Controller": []},
        {"_meta": {"hostvars": {}}, "Controller": {"hosts": "overcloud-controller-0"}},
        {"_meta": {"hostvars": {}}, "Controller": {"hosts": [1]}},
        {"_meta": {"hostvars": {}}, "Controller": {"children": {"a": 1}}},
        {"_meta": {"hostvars": {}}, 5: {}},
    ],
)
def test_bad_structure_is_rejected(inventory):
    with pytest.raises(InventoryError) as info:
        build_config(inventory, cloud="overcloud")
    assert str(info.value).startswith("inventory: ")


def test_too_many_hostvars_is_rejected():
    hostvars = {f"h{i}": {"ctlplane_ip": "192.0.2.1"} for i in range(ti.MAX_HOSTS + 1)}
    inventory = {"_meta": {"hostvars": hostvars}, "Controller": {"hosts": ["h0"]}}
    with pytest.raises(InventoryError, match=f"more than {ti.MAX_HOSTS} hosts"):
        build_config(inventory, cloud="overcloud")


def test_too_many_group_hosts_is_rejected():
    inventory = {
        "_meta": {"hostvars": {}},
        "Controller": {"hosts": [f"h{i}" for i in range(ti.MAX_HOSTS + 1)]},
    }
    with pytest.raises(InventoryError, match=f"more than {ti.MAX_HOSTS} hosts"):
        build_config(inventory, cloud="overcloud")


def test_too_many_groups_is_rejected():
    inventory = {"_meta": {"hostvars": {}}}
    inventory.update({f"g{i}": {} for i in range(ti.MAX_GROUPS + 1)})
    with pytest.raises(InventoryError, match=f"more than {ti.MAX_GROUPS} groups"):
        build_config(inventory, cloud="overcloud")


def test_thousand_hosts_is_fast():
    hostvars = {}
    controllers, computes = [], []
    for i in range(ti.MAX_HOSTS):
        name = f"overcloud-node-{i:04d}"
        hostvars[name] = {"ctlplane_ip": str(ipaddress.ip_address("2001:db8::") + i)}
        (controllers if i < 3 else computes).append(name)
    inventory = {
        "_meta": {"hostvars": hostvars},
        "Controller": {"hosts": controllers},
        "Compute": {"hosts": computes},
        "nova_compute": {"children": ["Compute"]},
    }
    for i in range(200):
        inventory[f"ComputeR{i}"] = {"children": ["Compute", f"ComputeR{i + 1}"]}
    start = time.monotonic()
    text = render_config(build_config(inventory, cloud="overcloud"))
    assert time.monotonic() - start < 1.0
    assert len(parse_config(yaml.safe_load(text)).nodes) == ti.MAX_HOSTS


# --------------------------------------------------------------------------
# no leaks
# --------------------------------------------------------------------------


def test_secrets_in_hostvars_never_reach_output():
    result = build_config(_load("leak.json"), cloud="overcloud")
    text = render_config(result) + "\n".join(result.warnings)
    for needle in LEAK_VALUES + LEAK_KEYS:
        assert needle not in text
    assert "198.51.100." not in text  # ansible_host is never used
    clean = render_config(build_config(_load("overcloud.json"), cloud="overcloud"))
    assert text == clean


def test_secrets_never_reach_error_messages():
    inventory = _load("leak.json")
    for vars_ in inventory["_meta"]["hostvars"].values():
        vars_["ctlplane_ip"] = vars_["transport_url"]
    with pytest.raises(InventoryError) as info:
        build_config(inventory, cloud="overcloud")
    for needle in LEAK_VALUES + LEAK_KEYS:
        assert needle not in str(info.value)
    assert info.value.__cause__ is None
    assert info.value.__suppress_context__


# --------------------------------------------------------------------------
# purity
# --------------------------------------------------------------------------


def test_no_file_or_process_io(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("I/O is not allowed")

    inventory = _load("overcloud.json")
    custom = _load("custom_controller.json")
    monkeypatch.setattr(builtins, "open", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    render_config(build_config(inventory, cloud="overcloud"))
    build_config(custom, cloud="overcloud")
    with pytest.raises(InventoryError):
        build_config(_minimal(Compute=["overcloud-compute-0"]), cloud="overcloud")


def test_module_imports_only_allowed_modules():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported <= {"ipaddress", "re", "dataclasses", "typing", "yaml", "ostack_agent.config"}
    text = MODULE.read_text(encoding="utf-8")
    for word in ("open(", "subprocess", "socket", "import os", "os.environ", "getenv", "Path("):
        assert word not in text


def test_name_pattern_matches_config():
    assert ti._NAME_RE.pattern == config_mod._NAME_RE.pattern


# --------------------------------------------------------------------------
# fixtures are scrubbed
# --------------------------------------------------------------------------

IPV4_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
IPV6_RE = re.compile(r"\b[0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{0,4}){2,7}\b")
DOC_NETS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")]
DOC_V6 = ipaddress.ip_network("2001:db8::/32")
FQDN_RE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)+\.[a-z]{2,}\b")
SECRET_WORD_RE = re.compile(r"passw|token|secret|transport_url|private", re.IGNORECASE)


def _assert_scrubbed(text, where, allow_secrets):
    for match in IPV4_RE.finditer(text):
        ip = ipaddress.ip_address(match.group(0))
        assert any(ip in net for net in DOC_NETS), (where, match.group(0))
    for match in IPV6_RE.finditer(text):
        try:
            ip = ipaddress.ip_address(match.group(0))
        except ValueError:
            continue
        assert ip in DOC_V6, (where, match.group(0))
    for match in FQDN_RE.finditer(text.lower()):
        assert match.group(0).endswith("example.com"), (where, match.group(0))
    if not allow_secrets:
        assert not SECRET_WORD_RE.search(text), where


def test_fixtures_are_scrubbed():
    files = sorted(FIXTURES.glob("*.json"))
    assert [p.name for p in files] == [
        "custom_controller.json",
        "leak.json",
        "missing_ctlplane_ip.json",
        "overcloud.json",
    ]
    for path in files:
        text = path.read_text(encoding="utf-8")
        _assert_scrubbed(text, path.name, allow_secrets=path.name == "leak.json")
        data = json.loads(text)
        for name in data["_meta"]["hostvars"]:
            assert name.startswith("overcloud-") or name == "undercloud"
    leak = (FIXTURES / "leak.json").read_text(encoding="utf-8")
    for value in LEAK_VALUES[:-1]:
        assert value.startswith("FAKE-") and value in leak


def test_all_valid_fixtures_parse():
    for name in ("overcloud.json", "custom_controller.json", "leak.json"):
        result = build_config(_load(name), cloud="overcloud")
        text = render_config(result)
        assert parse_config(yaml.safe_load(text)).nodes == result.nodes
