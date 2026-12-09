"""Tests for runtime/node-host-keys.py (node ed25519 host keys from Ansible slurp).

``targets`` must pick exactly the nodes and addresses that the config
generator puts into config.yaml; ``keys`` must give ssh_trust input, or fail
closed with a fixed message that never echoes a host name, an address, a key
or any other input value.
"""

import ast
import base64
import importlib.util
import io
import ipaddress
import json
import subprocess  # nosec B404 - test runs the filter with fixed argv
import sys
from pathlib import Path

import pytest

from ostack_agent import ssh_trust, tripleo_inventory
from ostack_agent.tripleo_inventory import build_config

ROOT = Path(__file__).resolve().parent.parent
KEYS_FILTER = ROOT / "runtime" / "node-host-keys.py"
TZ_FILTER = ROOT / "runtime" / "node-timezones.py"
MINIMIZE = ROOT / "runtime" / "minimize-inventory.py"
INVENTORIES = ROOT / "tests" / "fixtures" / "rhosp" / "inventory"
OUTPUTS = ROOT / "tests" / "fixtures" / "rhosp" / "node_host_keys"
TARGETS = (
    "overcloud-computeinstanceha-0=2001:db8::30,overcloud-controller-0=192.0.2.10,"
    "overcloud-controller-1=192.0.2.11,overcloud-controller-2=192.0.2.12,"
    "overcloud-novacompute-0=192.0.2.20,overcloud-novacompute-1=192.0.2.21"
)
SMALL = "ctl-0=192.0.2.10,cmp-0=2001:db8::5"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nk = _load(KEYS_FILTER, "node_host_keys")
nt = _load(TZ_FILTER, "node_timezones_for_keys")
mi = _load(MINIMIZE, "minimize_inventory_for_keys")


def _main(argv, data):
    out = io.BytesIO()
    err = io.StringIO()
    rc = nk.main(argv, stdin=io.BytesIO(data), stdout=out, stderr=err)
    return rc, out.getvalue().decode("ascii"), err.getvalue()


def _blob(seed, key_type=b"ssh-ed25519", key_len=32):
    return (
        len(key_type).to_bytes(4, "big")
        + key_type
        + key_len.to_bytes(4, "big")
        + bytes([seed]) * key_len
    )


def _b64(data):
    return base64.b64encode(data).decode("ascii")


def _pub(seed, comment=" root@node"):
    return f"ssh-ed25519 {_b64(_blob(seed))}{comment}\n"


def _line(host, file_text, status="SUCCESS", **extra):
    if isinstance(file_text, str):
        file_text = file_text.encode("latin-1")
    result = {"changed": False, "content": _b64(file_text), "encoding": "base64"}
    result["source"] = "/etc/ssh/ssh_host_ed25519_key.pub"
    result.update(extra)
    return f"{host} | {status} => {json.dumps(result)}\n"


def _small(first=None, second=None):
    first = _pub(1) if first is None else first
    second = _pub(2) if second is None else second
    return (_line("ctl-0", first) + _line("cmp-0", second)).encode("latin-1")


def _keys(data, targets=SMALL):
    return _main(["keys", targets], data)


def _output(name):
    return (OUTPUTS / f"{name}.txt").read_bytes()


def _minimal(name):
    return mi.minimize_bytes((INVENTORIES / name).read_bytes())


def _assert_fail(result, message):
    rc, out, err = result
    assert rc == 1
    assert out == ""
    assert err == message + "\n"
    assert err.count("\n") == 1
    for word in ("overcloud-", "ctl-0", "cmp-0", "192.0.2", "2001:db8", "AAAA", "root@"):
        assert word not in err, word


# --- targets ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["overcloud.json", "leak.json", "custom_controller.json"])
def test_targets_equal_timezone_hosts_and_generator_nodes(name):
    full = json.loads((INVENTORIES / name).read_text(encoding="utf-8"))
    minimal = _minimal(name)
    rc, out, err = _main(["targets"], minimal)
    assert rc == 0, err
    assert out.endswith("\n") and out.count("\n") == 1
    pairs = [item.split("=", 1) for item in out[:-1].split(",")]
    hosts = [host for host, _address in pairs]
    assert hosts == sorted(hosts)
    tz_out = io.BytesIO()
    assert nt.main(["hosts"], stdin=io.BytesIO(minimal), stdout=tz_out, stderr=io.StringIO()) == 0
    assert hosts == tz_out.getvalue().decode("ascii")[:-1].split(",")
    nodes = {n.name: n.address for n in build_config(full, cloud="overcloud").nodes}
    assert dict(pairs) == nodes


def test_targets_leak_fixture_exact():
    rc, out, err = _main(["targets"], _minimal("leak.json"))
    assert (rc, out, err) == (0, TARGETS + "\n", "")
    assert "cephstorage" not in out
    assert "undercloud" not in out


def test_targets_missing_ctlplane_ip_fixture():
    _assert_fail(_main(["targets"], _minimal("missing_ctlplane_ip.json")), nk.ERR_NO_IP)


def test_targets_nested_children_and_ipv6_normalized():
    inventory = {
        "_meta": {
            "hostvars": {
                "ctl-0": {"ctlplane_ip": "192.0.2.10"},
                "hci-0": {"ctlplane_ip": "2001:DB8:0:0::7"},
                "other-0": {"ctlplane_ip": "192.0.2.99"},
            }
        },
        "Controller": {"children": ["ctl_a"]},
        "ctl_a": {"hosts": ["ctl-0"], "children": ["Controller"]},
        "ComputeHCI": {"hosts": ["hci-0"]},
        "Other": {"hosts": ["other-0"]},
    }
    rc, out, _err = _main(["targets"], json.dumps(inventory).encode())
    assert (rc, out) == (0, "ctl-0=192.0.2.10,hci-0=2001:db8::7\n")


def _inv(ip=None, **hostvar):
    vars_ = {"ctlplane_ip": ip} if ip is not None else {}
    vars_.update(hostvar)
    return {"_meta": {"hostvars": {"c0": vars_}}, "Controller": {"hosts": ["c0"]}}


@pytest.mark.parametrize(
    "inventory,message",
    [
        ({"Compute": {"hosts": ["c0"]}}, nk.ERR_NO_CONTROLLER),
        ({"Controller": {"hosts": ["-x"]}}, nk.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["a,b"]}}, nk.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["a=b"]}}, nk.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["*"]}}, nk.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["all"]}, "all": {"children": ["Controller"]}}, nk.ERR_HOST_NAME),
        ({"Controller": {"hosts": "c0"}}, nk.ERR_INVENTORY),
        ({"Controller": []}, nk.ERR_INVENTORY),
        ([], nk.ERR_INVENTORY),
        ({"_meta": [], "Controller": {"hosts": ["c0"]}}, nk.ERR_INVENTORY),
        ({"_meta": {"hostvars": []}, "Controller": {"hosts": ["c0"]}}, nk.ERR_INVENTORY),
        ({"Controller": {"hosts": [f"c{i}" for i in range(1001)]}}, nk.ERR_TOO_MANY),
        ({"Controller": {"hosts": ["c0"]}}, nk.ERR_NO_IP),
        ({"_meta": {"hostvars": {"c0": []}}, "Controller": {"hosts": ["c0"]}}, nk.ERR_NO_IP),
        (_inv(), nk.ERR_NO_IP),
        (_inv(10), nk.ERR_BAD_IP),
        (_inv(["192.0.2.1"]), nk.ERR_BAD_IP),
        (_inv("node-0.example"), nk.ERR_BAD_IP),
        (_inv("192.0.2.300"), nk.ERR_BAD_IP),
        (_inv("192.0.2.1/24"), nk.ERR_BAD_IP),
        (_inv("fe80::1%eth0"), nk.ERR_BAD_IP),
        (_inv("127.0.0.1"), nk.ERR_BAD_IP),
        (_inv("0.0.0.0"), nk.ERR_BAD_IP),  # noqa: S104  # nosec B104 - test value
        (_inv("::ffff:127.0.0.1"), nk.ERR_BAD_IP),
        (_inv(""), nk.ERR_BAD_IP),
    ],
    ids=[
        "no-controller", "dash", "comma", "equals", "glob", "all-group", "bad-hosts",
        "bad-group", "list", "meta-list", "hostvars-list", "too-many", "no-hostvars",
        "hostvar-list", "no-ip", "int-ip", "list-ip", "name-ip", "bad-octet", "cidr",
        "scope", "loopback", "unspecified", "mapped-loopback", "empty-ip",
    ],
)  # fmt: skip
def test_targets_errors(inventory, message):
    _assert_fail(_main(["targets"], json.dumps(inventory).encode()), message)


def test_targets_same_ip_twice():
    inventory = {
        "_meta": {
            "hostvars": {"a0": {"ctlplane_ip": "192.0.2.5"}, "b0": {"ctlplane_ip": "192.0.2.5"}}
        },
        "Controller": {"hosts": ["a0"]},
        "Compute": {"hosts": ["b0"]},
    }
    _assert_fail(_main(["targets"], json.dumps(inventory).encode()), nk.ERR_SAME_IP)


def test_targets_children_too_deep():
    inventory = {"Controller": {"hosts": ["c0"], "children": ["g0"]}}
    for i in range(20):
        inventory[f"g{i}"] = {"hosts": [], "children": [f"g{i + 1}"]}
    inventory["g20"] = {"hosts": []}
    _assert_fail(_main(["targets"], json.dumps(inventory).encode()), nk.ERR_DEPTH)


@pytest.mark.parametrize("data", [b"not json", b"\xff", b"{" * 100000, b"1" * 100])
def test_targets_bad_json(data):
    _assert_fail(_main(["targets"], data), nk.ERR_INVENTORY)


def test_targets_input_over_8_mib():
    _assert_fail(_main(["targets"], b" " * (nk.MAX_INVENTORY_BYTES + 1)), nk.ERR_INVENTORY)


# --- keys: success ----------------------------------------------------------------------


def test_keys_fixture_ok_passes_ssh_trust():
    rc, out, err = _keys(_output("ok"), TARGETS)
    assert rc == 0, err
    assert err == ""
    assert "root@" not in out
    lines = out.splitlines()
    assert len(lines) == 6
    assert [line.split()[0] for line in lines] == [
        "192.0.2.10", "192.0.2.11", "192.0.2.12", "192.0.2.20", "192.0.2.21", "2001:db8::30",
    ]  # fmt: skip
    parsed = ssh_trust.parse_host_keys(out)
    assert "".join(k.line() + "\n" for k in parsed) == out
    expected = {
        "192.0.2.10": 1, "192.0.2.11": 2, "192.0.2.12": 3,
        "192.0.2.20": 4, "192.0.2.21": 5, "2001:db8::30": 6,
    }  # fmt: skip
    assert {k.address: k.key for k in parsed} == {
        address: _b64(_blob(seed)) for address, seed in expected.items()
    }


def test_keys_ipv6_sorted_after_ipv4_and_comment_dropped():
    rc, out, err = _keys(_small(_pub(1, " a comment with spaces"), _pub(2, "")))
    assert (rc, err) == (0, "")
    assert out == (
        f"192.0.2.10 ssh-ed25519 {_b64(_blob(1))}\n2001:db8::5 ssh-ed25519 {_b64(_blob(2))}\n"
    )
    assert [k.address for k in ssh_trust.parse_host_keys(out)] == ["192.0.2.10", "2001:db8::5"]


def test_keys_without_final_newline_and_line_order_free():
    data = (_line("cmp-0", _pub(2)[:-1]) + _line("ctl-0", _pub(1))).encode()
    rc, out, _err = _keys(data)
    assert rc == 0
    assert out.splitlines()[0].startswith("192.0.2.10 ")


def test_keys_output_without_final_newline():
    rc, _out, _err = _keys(_small()[:-1])
    assert rc == 0


# --- keys: fail closed ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,message",
    [
        ("unreachable", nk.ERR_FAILED),
        ("failed", nk.ERR_FAILED),
        ("missing_host", nk.ERR_MISSING),
        ("rsa_key", nk.ERR_KEY),
    ],
)
def test_keys_fixtures_fail_closed(name, message):
    _assert_fail(_keys(_output(name), TARGETS), message)


RSA_BLOB = (
    (7).to_bytes(4, "big") + b"ssh-rsa" + (3).to_bytes(4, "big") + b"\x01\x00\x01"
    + (33).to_bytes(4, "big") + b"\x00" + b"\x09" * 32
)  # fmt: skip
GOOD = _b64(_blob(1))


@pytest.mark.parametrize(
    "content,message",
    [
        (f"ssh-rsa {_b64(RSA_BLOB)} root@node\n", nk.ERR_KEY),
        (f"ssh-ed25519 {_b64(RSA_BLOB)}\n", nk.ERR_KEY),
        (f"ecdsa-sha2-nistp256 {GOOD}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {_b64(_blob(1, key_len=31))}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {_b64(_blob(1, key_len=33))}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {_b64(_blob(1) + b'x')}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {_b64(_blob(1, key_type=b'ssh-ed25518'))}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD[:-1]}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD[:4]}={GOOD[4:]}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD}=\n", nk.ERR_KEY),
        (f"ssh-ed25519  {GOOD}\n", nk.ERR_KEY),
        (f"ssh-ed25519\t{GOOD}\n", nk.ERR_KEY),
        (f" ssh-ed25519 {GOOD}\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD} root@node\r\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD} ré\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD} root\x00\n", nk.ERR_KEY),
        (f"@cert-authority * ssh-ed25519 {GOOD}\n", nk.ERR_KEY),
        (f"@revoked * ssh-ed25519 {GOOD}\n", nk.ERR_KEY),
        (f"192.0.2.10 ssh-ed25519 {GOOD}\n", nk.ERR_KEY),
        (f"# ssh-ed25519 {GOOD}\n", nk.ERR_KEY),
        ("", nk.ERR_KEY),
        ("\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD}\nssh-ed25519 {GOOD}\n", nk.ERR_KEY_LINES),
        (f"ssh-ed25519 {GOOD}\n\n", nk.ERR_KEY_LINES),
        (f"ssh-ed25519 {GOOD} " + "c" * (16 * 1024) + "\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD}  root@node\n", nk.ERR_KEY),
        (f"ssh-ed25519 {GOOD} \n", nk.ERR_KEY),
    ],
    ids=[
        "rsa", "rsa-blob-as-ed25519", "ecdsa-type", "short-key", "long-key", "trailing-byte",
        "wrong-name", "truncated-b64", "pad-in-middle", "extra-pad", "two-spaces", "tab",
        "leading-space", "crlf", "non-ascii", "nul", "cert-authority", "revoked",
        "known-hosts-line", "comment-line", "empty", "blank", "two-keys", "two-lines",
        "over-16-kib", "two-spaces-before-comment", "trailing-space",
    ],
)  # fmt: skip
def test_keys_bad_key_file(content, message):
    _assert_fail(_keys(_small(second=content)), message)


@pytest.mark.parametrize(
    "line,message",
    [
        ("ctl-0 | UNREACHABLE! => {}\n", nk.ERR_FAILED),
        ("ctl-0 | FAILED! => {}\n", nk.ERR_FAILED),
        ("ctl-0 | SKIPPED\n", nk.ERR_FAILED),
        ("garbage\n", nk.ERR_OUTPUT),
        ("\n", nk.ERR_OUTPUT),
        ("other-0 | UNREACHABLE! => {}\n", nk.ERR_OUTPUT),
        ("ctl-0 | SUCCESS => not json\n", nk.ERR_OUTPUT),
        ("ctl-0 | SUCCESS => {\"a\": 1\n", nk.ERR_OUTPUT),
        ("ctl-0 | SUCCESS => {\"n\": " + "9" * 40 + "}\n", nk.ERR_OUTPUT),
        ("\x1b[0;32mctl-0 | SUCCESS => {}\x1b[0m\n", nk.ERR_OUTPUT),
    ],
    ids=[
        "unreachable", "failed", "skipped", "text", "blank", "other-host-failed",
        "bad-json", "broken-json", "huge-int", "color",
    ],
)  # fmt: skip
def test_keys_extra_output_line(line, message):
    _assert_fail(_keys(line.encode() + _small()), message)


def test_keys_failure_wins_over_spoofed_success():
    data = _small() + b"ctl-0 | UNREACHABLE!: boom\n" + _line("ctl-0", _pub(1)).encode()
    _assert_fail(_keys(data), nk.ERR_FAILED)


@pytest.mark.parametrize(
    "data,message",
    [
        (_small() + _line("ctl-0", _pub(1)).encode(), nk.ERR_TWICE),
        (_line("ctl-0", _pub(1)).encode(), nk.ERR_MISSING),
        (b"", nk.ERR_MISSING),
        (_small() + _line("other-0", _pub(3)).encode(), nk.ERR_OUTPUT),
        (_line("ctl-0", _pub(1)).encode() + _line("cmp-0", _pub(2), "CHANGED").encode(),
         nk.ERR_OUTPUT),
        (b"\xff\n", nk.ERR_OUTPUT),
        (_small() + b"ctl-0 | SUCCESS => []\n", nk.ERR_OUTPUT),
    ],
    ids=["twice", "missing", "empty", "not-asked", "changed", "bad-utf8", "list-result"],
)  # fmt: skip
def test_keys_host_set(data, message):
    _assert_fail(_keys(data), message)


@pytest.mark.parametrize(
    "extra,message",
    [
        ({"encoding": "utf-8"}, nk.ERR_CONTENT),
        ({"encoding": None}, nk.ERR_CONTENT),
        ({"content": 5}, nk.ERR_CONTENT),
        ({"content": None}, nk.ERR_CONTENT),
        ({"content": "not base64!"}, nk.ERR_CONTENT),
        ({"content": "c3No\nLWVk"}, nk.ERR_CONTENT),
        ({"content": "c3NoLW"}, nk.ERR_CONTENT),
        ({"content": "é"}, nk.ERR_CONTENT),
        ({"content": "A" * (40 * 1024)}, nk.ERR_CONTENT),
    ],
    ids=[
        "utf8-encoding", "null-encoding", "int-content", "null-content", "bad-char",
        "newline", "bad-padding", "non-ascii", "huge",
    ],
)  # fmt: skip
def test_keys_bad_slurp_result(extra, message):
    data = _line("ctl-0", _pub(1)).encode() + _line("cmp-0", _pub(2), **extra).encode()
    _assert_fail(_keys(data), message)


def test_keys_missing_encoding_or_content():
    for drop in ("encoding", "content"):
        result = {"changed": False, "content": _b64(_pub(2).encode()), "encoding": "base64"}
        del result[drop]
        data = (
            _line("ctl-0", _pub(1)).encode() + f"cmp-0 | SUCCESS => {json.dumps(result)}\n".encode()
        )
        _assert_fail(_keys(data), nk.ERR_CONTENT)


def test_keys_very_long_line():
    data = _line("ctl-0", _pub(1), pad="x" * (nk.MAX_LINE_CHARS + 10)).encode()
    _assert_fail(_keys(_small() + data), nk.ERR_OUTPUT)


def test_keys_input_over_4_mib():
    _assert_fail(_keys(b"x" * (nk.MAX_OUTPUT_BYTES + 1)), nk.ERR_TOO_BIG)


@pytest.mark.parametrize(
    "targets,message",
    [
        ("", nk.ERR_TARGETS),
        ("ctl-0", nk.ERR_TARGETS),
        ("ctl-0=", nk.ERR_TARGETS),
        ("=192.0.2.10", nk.ERR_TARGETS),
        ("ctl-0=192.0.2.10,", nk.ERR_TARGETS),
        ("ctl-0=192.0.2.10,,cmp-0=192.0.2.11", nk.ERR_TARGETS),
        ("ctl-0=192.0.2.10 ", nk.ERR_TARGETS),
        ("-x=192.0.2.10", nk.ERR_TARGETS),
        ("ctl-0=192.0.2.10,ctl-0=192.0.2.11", nk.ERR_TARGETS),
        ("ctl-0=192.0.2.300", nk.ERR_TARGETS),
        ("ctl-0=2001:DB8::5", nk.ERR_TARGETS),
        ("ctl-0=2001:db8:0::5", nk.ERR_TARGETS),
        ("ctl-0=127.0.0.1", nk.ERR_TARGETS),
        ("ctl-0=fe80::1", nk.ERR_TARGETS),
        ("ctl-0=node.example", nk.ERR_TARGETS),
        ("ctl-0=192.0.2.10=x", nk.ERR_TARGETS),
        (",".join(f"h{i}=192.0.2.{i % 250 + 1}" for i in range(1001)), nk.ERR_TARGETS),
        ("ctl-0=192.0.2.10,cmp-0=192.0.2.10", nk.ERR_SAME_IP),
    ],
    ids=[
        "empty", "no-ip", "empty-ip", "empty-name", "trailing-comma", "empty-item", "space",
        "dash", "dup-name", "bad-octet", "upper-v6", "long-v6", "loopback", "link-local",
        "name", "two-equals", "too-many", "same-ip",
    ],
)  # fmt: skip
def test_keys_bad_targets(targets, message):
    _assert_fail(_keys(_small(), targets), message)


def test_keys_messages_never_echo_input():
    for name in ("unreachable", "failed", "missing_host", "rsa_key"):
        _rc, _out, err = _keys(_output(name), TARGETS)
        for word in ("overcloud-", "192.0.2", "2001:db8", "AAAA", "Connection", "root@", "rsa"):
            assert word not in err, (name, word)


# --- usage ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["keys"],
        ["targets", "x"],
        ["keys", "a=192.0.2.1", "b"],
        ["other"],
        ["hosts"],
        ["zone", "a"],
    ],
)
def test_usage_errors(argv):
    rc, out, err = _main(argv, b"")
    assert (rc, out, err) == (2, "", nk.ERR_USAGE + "\n")


# --- module rules -----------------------------------------------------------------------------


def test_constants_equal_timezones_and_generator():
    assert nk.NAME_RE.pattern == nt.NAME_RE.pattern == tripleo_inventory._NAME_RE.pattern
    assert nk.COMPUTE_GROUP_RE.pattern == nt.COMPUTE_GROUP_RE.pattern
    assert nk.COMPUTE_GROUP_RE.pattern == tripleo_inventory._COMPUTE_GROUP_RE.pattern
    assert nk.CONTROLLER_GROUP == nt.CONTROLLER_GROUP == tripleo_inventory.CONTROLLER_GROUP
    assert nk.MAX_HOSTS == nt.MAX_HOSTS == tripleo_inventory.MAX_HOSTS
    assert nk.MAX_CHILDREN_DEPTH == nt.MAX_CHILDREN_DEPTH == tripleo_inventory.MAX_CHILDREN_DEPTH
    assert nk.SUCCESS_RE.pattern == nt.SUCCESS_RE.pattern
    assert nk.FAILED_RE.pattern == nt.FAILED_RE.pattern
    assert nk.BLOB_LEN == ssh_trust._BLOB_LEN
    assert nk.KEY_TYPE.decode("ascii") == ssh_trust.KEY_TYPE


@pytest.mark.parametrize(
    "value",
    [
        "192.0.2.1", "2001:db8::1", "127.0.0.1", "0.0.0.0", "::", "::1", "224.0.0.1",  # noqa: S104  # nosec B104
        "ff02::1", "169.254.1.1", "fe80::1", "::ffff:127.0.0.1", "::ffff:192.0.2.1",
    ],
)  # fmt: skip
def test_unusable_equals_generator(value):
    address = ipaddress.ip_address(value)
    assert nk.unusable(address) == tripleo_inventory.unusable_address(address)


def test_stdlib_only_no_process_no_file_no_env():
    source = KEYS_FILTER.read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported == {"base64", "binascii", "ipaddress", "json", "re", "sys"}
    calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert not calls & {"open", "eval", "exec", "compile", "__import__"}
    for word in ("subprocess", "os.environ", "getenv"):
        assert word not in source


def test_no_keyscan_in_new_files():
    word = "ssh-" + "keyscan"
    assert word not in KEYS_FILTER.read_text(encoding="utf-8")
    assert word not in Path(__file__).read_text(encoding="utf-8")
    for path in OUTPUTS.iterdir():
        assert word not in path.read_text(encoding="utf-8")


# --- as a script ---------------------------------------------------------------------------


def _run(argv, data, stdout=subprocess.PIPE):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-S", str(KEYS_FILTER), *argv],
        input=data,
        stdout=stdout,
        stderr=subprocess.PIPE,
        timeout=60,
        check=False,
    )


def test_script_targets_and_keys():
    result = _run(["targets"], _minimal("overcloud.json"))
    assert (result.returncode, result.stderr) == (0, b"")
    targets = result.stdout.decode("ascii").strip()
    assert targets == TARGETS
    result = _run(["keys", targets], _output("ok"))
    assert (result.returncode, result.stderr) == (0, b"")
    assert len(ssh_trust.parse_host_keys(result.stdout.decode("ascii"))) == 6


def test_script_failure_exit_1():
    result = _run(["keys", TARGETS], _output("unreachable"))
    assert (result.returncode, result.stdout) == (1, b"")
    assert result.stderr == (nk.ERR_FAILED + "\n").encode()


def test_script_usage_exit_2():
    result = _run(["bogus"], b"")
    assert (result.returncode, result.stdout) == (2, b"")
    assert result.stderr == (nk.ERR_USAGE + "\n").encode()


@pytest.mark.skipif(not Path("/dev/full").exists(), reason="needs /dev/full")
def test_script_stdout_full_exit_1_without_traceback():
    with open("/dev/full", "wb") as full:
        result = _run(["keys", TARGETS], _output("ok"), stdout=full)
    assert result.returncode == 1
    assert result.stderr == (nk.ERR_WRITE + "\n").encode()
    assert b"Traceback" not in result.stderr
    assert b"Exception ignored" not in result.stderr
