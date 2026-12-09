"""Tests for runtime/minimize-inventory.py (inventory filter run as the operator).

The filter keeps only group ``hosts``/``children`` and the ``ctlplane_ip``
host variable, so the config generator gives exactly the same config.yaml
from the minimal JSON as from the full listing.
"""

import ast
import copy
import importlib.util
import io
import json
import subprocess  # nosec B404 - test runs the filter with fixed argv
import sys
from pathlib import Path

import pytest

from ostack_agent.tripleo_inventory import InventoryError, build_config, render_config

ROOT = Path(__file__).resolve().parent.parent
FILTER = ROOT / "runtime" / "minimize-inventory.py"
FIXTURES = ROOT / "tests" / "fixtures" / "rhosp" / "inventory"
MAX = 8 * 1024 * 1024

SECRET_VALUES = (
    "FAKE-mysql-root-pw-0001",
    "FAKE-rabbit-pw-0002",
    "FAKE-keystone-token-0003",
    "FAKE-private-key-0004",
    "FAKE-admin-pw-0005",
    "FAKE-ansible-pw-0006",
    "rabbit://",
)
SECRET_KEYS = (
    "overcloud_admin_password",
    "ansible_password",
    "transport_url",
    "mysql_root_password",
    "keystone_admin_token",
    "ssh_private_key",
    '"vars"',
)


def _load_module():
    spec = importlib.util.spec_from_file_location("minimize_inventory", FILTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mi = _load_module()


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _minimized(inventory):
    return json.loads(mi.minimize_bytes(json.dumps(inventory).encode("utf-8")))


def _outcome(inventory, **kwargs):
    """Rendered config + warnings, or the error message."""
    try:
        result = build_config(inventory, cloud="overcloud", **kwargs)
    except InventoryError as exc:
        return ("error", str(exc))
    return ("ok", render_config(result), result.warnings)


def _run(data):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-S", str(FILTER)],
        input=data,
        capture_output=True,
        timeout=60,
        check=False,
    )


# --- content -----------------------------------------------------------------


def test_leak_fixture_has_the_secrets():
    leak = _fixture("leak.json")
    for key in ("overcloud_admin_password", "ansible_password", "transport_url"):
        assert key in leak["Controller"]["vars"]
        assert key in leak["all"]["vars"]
        for vars_ in leak["_meta"]["hostvars"].values():
            assert key in vars_


def test_only_hosts_children_and_ctlplane_ip_kept():
    out = mi.minimize_bytes((FIXTURES / "leak.json").read_bytes())
    text = out.decode("ascii")
    for needle in SECRET_VALUES + SECRET_KEYS:
        assert needle not in text, needle
    for needle in ("ansible_host", "198.51.100.", "ctlplane_hostname", "internal_api_ip"):
        assert needle not in text
    data = json.loads(text)
    for name, body in data.items():
        if name == "_meta":
            assert set(body) == {"hostvars"}
            for vars_ in body["hostvars"].values():
                assert set(vars_) <= {"ctlplane_ip"}
                assert all(isinstance(v, str) for v in vars_.values())
        else:
            assert set(body) <= {"hosts", "children"}
            for value in body.values():
                assert all(isinstance(item, str) for item in value)
    assert data["Controller"] == {
        "hosts": ["overcloud-controller-0", "overcloud-controller-1", "overcloud-controller-2"]
    }
    assert data["all"] == {"children": _fixture("leak.json")["all"]["children"]}
    assert data["_meta"]["hostvars"]["overcloud-controller-0"] == {"ctlplane_ip": "192.0.2.10"}


def test_host_without_string_ctlplane_ip_kept_empty():
    inventory = {
        "Controller": {"hosts": ["c0", "c1", "c2"]},
        "_meta": {
            "hostvars": {
                "c0": {"ctlplane_ip": 10, "ansible_password": "FAKE-x"},
                "c1": {"ansible_password": "FAKE-x"},
                "c2": {"ctlplane_ip": None},
            }
        },
    }
    assert _minimized(inventory)["_meta"]["hostvars"] == {"c0": {}, "c1": {}, "c2": {}}


def test_null_or_missing_lists_dropped():
    inventory = {"g": {"hosts": None, "vars": {"a": 1}}, "h": {}, "_meta": {"hostvars": {}}}
    assert _minimized(inventory) == {"g": {}, "h": {}, "_meta": {"hostvars": {}}}


def test_no_meta_passed_on_without_meta():
    # The generator reports the missing _meta.hostvars with its own message.
    assert _minimized({"Controller": {"hosts": ["c0"]}}) == {"Controller": {"hosts": ["c0"]}}


def test_output_deterministic_compact_sorted():
    raw = (FIXTURES / "leak.json").read_bytes()
    out = mi.minimize_bytes(raw)
    assert out.endswith(b"\n") and out.count(b"\n") == 1
    assert b": " not in out and b", " not in out
    shuffled = dict(reversed(list(json.loads(raw).items())))
    assert mi.minimize_bytes(json.dumps(shuffled, indent=4).encode()) == out
    data = json.loads(out)
    assert out == json.dumps(data, sort_keys=True, separators=(",", ":")).encode() + b"\n"


# --- equivalence with the full listing ------------------------------------------


@pytest.mark.parametrize("path", sorted(FIXTURES.glob("*.json")), ids=lambda p: p.name)
@pytest.mark.parametrize("tz", ["UTC", "+07:00"])
def test_fixture_equivalence(path, tz):
    inventory = json.loads(path.read_text(encoding="utf-8"))
    full = _outcome(inventory, log_timezone=tz)
    minimal = _outcome(_minimized(inventory), log_timezone=tz)
    assert minimal == full


def test_fixture_set_covers_the_cases():
    outcomes = {p.name: _outcome(json.loads(p.read_text())) for p in FIXTURES.glob("*.json")}
    assert outcomes["missing_ctlplane_ip.json"][0] == "error"
    assert outcomes["custom_controller.json"][2]  # warnings
    assert "overcloud-computeinstanceha-0" in outcomes["leak.json"][1]


def _synthetic():
    base = {
        "Controller": {"hosts": ["c0"], "vars": {"ansible_password": "FAKE-x"}},
        "_meta": {
            "hostvars": {
                "c0": {"ctlplane_ip": "192.0.2.10", "ansible_password": "FAKE-x"},
                "k0": {"ctlplane_ip": "192.0.2.20"},
                "k1": {"ctlplane_ip": "2001:db8::21"},
                "k2": {"ctlplane_ip": "192.0.2.22"},
            }
        },
    }
    cases = {}
    cycle = copy.deepcopy(base)
    cycle["Compute"] = {"children": ["inner"]}
    cycle["inner"] = {"hosts": ["k0"], "children": ["Compute", "inner"]}
    cases["cycle"] = cycle
    nested = copy.deepcopy(base)
    nested["Controller"] = {"children": ["ctl1"]}
    nested["ctl1"] = {"children": ["ctl2"]}
    nested["ctl2"] = {"hosts": ["c0"]}
    nested["ComputeInstanceHA"] = {"hosts": ["k1"]}
    nested["ComputeHCI"] = {"hosts": ["k2"]}
    cases["nested"] = nested
    deep = copy.deepcopy(base)
    deep["Compute"] = {"children": ["d0"]}
    for i in range(20):
        deep[f"d{i}"] = {"children": [f"d{i + 1}"]}
    deep["d20"] = {"hosts": ["k0"]}
    cases["too-deep"] = deep
    custom = copy.deepcopy(base)
    custom["ControllerNetwork"] = {"hosts": ["k2"], "vars": {"transport_url": "rabbit://x"}}
    cases["custom-controller"] = custom
    bad_ip = copy.deepcopy(base)
    bad_ip["_meta"]["hostvars"]["c0"]["ctlplane_ip"] = "127.0.0.1"
    cases["loopback"] = bad_ip
    no_ip = copy.deepcopy(base)
    del no_ip["_meta"]["hostvars"]["c0"]["ctlplane_ip"]
    cases["no-ip"] = no_ip
    no_controller = copy.deepcopy(base)
    no_controller["Controller"] = {"hosts": []}
    cases["no-controller"] = no_controller
    no_meta = copy.deepcopy(base)
    del no_meta["_meta"]
    cases["no-meta"] = no_meta
    return cases


@pytest.mark.parametrize("name", sorted(_synthetic()))
def test_synthetic_equivalence(name):
    inventory = _synthetic()[name]
    assert _outcome(_minimized(inventory)) == _outcome(inventory)


# --- errors --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not json FAKE-x",
        b'{"a": ',
        b"\xff\xfe{}",
        b"[1, 2]",
        b'"FAKE-x"',
        b"null",
        b'{"g": "FAKE-x"}',
        b'{"g": {"hosts": "FAKE-x"}}',
        b'{"g": {"hosts": [1]}}',
        b'{"g": {"children": {"FAKE-x": 1}}}',
        b'{"_meta": []}',
        b'{"_meta": {}}',
        b'{"_meta": {"hostvars": []}}',
        b'{"_meta": {"hostvars": {"h": "FAKE-x"}}}',
        b'{"g": {"hosts": [' + b"1" * 40 + b"]}}",
        b"[" * 100000 + b"]" * 100000,
    ],
    ids=[
        "empty", "text", "truncated", "utf8", "list", "string", "null", "group-str",
        "hosts-str", "hosts-int", "children-dict", "meta-list", "meta-no-hostvars",
        "hostvars-list", "hostvar-str", "big-int", "deep",
    ],
)  # fmt: skip
def test_bad_input_exit_1_fixed_line(data):
    result = _run(data)
    assert result.returncode == 1
    assert result.stdout == b""
    err = result.stderr.decode("utf-8")
    assert err in {mi.ERR_JSON + "\n", mi.ERR_SHAPE + "\n"}
    assert "FAKE-" not in err


def test_size_limit():
    ok = b"{}" + b" " * (MAX - 2)
    result = _run(ok)
    assert result.returncode == 0
    assert result.stdout == b"{}\n"
    result = _run(ok + b" ")
    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr.decode() == mi.ERR_TOO_BIG + "\n"


def test_unexpected_error_is_a_fixed_line(monkeypatch):
    def boom(_inventory):
        raise RuntimeError("FAKE-secret")

    monkeypatch.setattr(mi, "minimize", boom)
    out, err = io.BytesIO(), io.StringIO()
    assert mi.main(io.BytesIO(b"{}"), out, err) == 1
    assert err.getvalue() == mi.ERR_UNEXPECTED + "\n"
    assert out.getvalue() == b""


def test_output_error_is_a_fixed_line():
    class Broken(io.BytesIO):
        def write(self, _data):
            raise BrokenPipeError

    err = io.StringIO()
    assert mi.main(io.BytesIO(b"{}"), Broken(), err) == 1
    assert err.getvalue() == mi.ERR_OUTPUT + "\n"


def test_run_as_script_with_isolated_flags():
    result = _run((FIXTURES / "leak.json").read_bytes())
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert result.stdout == mi.minimize_bytes((FIXTURES / "leak.json").read_bytes())


# --- static ----------------------------------------------------------------------------


def test_stdlib_json_sys_only_and_python39():
    source = FILTER.read_text(encoding="utf-8")
    tree = ast.parse(source, feature_version=(3, 9))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {"json", "sys"}
    for word in ("open(", "subprocess", "os.environ", "argv"):
        assert word not in source, word
