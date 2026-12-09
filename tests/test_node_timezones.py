"""Tests for runtime/node-timezones.py (node time zone from stat /etc/localtime).

``hosts`` must pick exactly the nodes that the config generator puts into
config.yaml; ``zone`` must give one IANA zone name, or fail closed with a
fixed message that never echoes a host name or an input value.
"""

import ast
import importlib.util
import io
import json
import subprocess  # nosec B404 - test runs the filter with fixed argv
import sys
from pathlib import Path

import pytest

from ostack_agent import tripleo_inventory
from ostack_agent.tripleo_inventory import build_config

ROOT = Path(__file__).resolve().parent.parent
TZ_FILTER = ROOT / "runtime" / "node-timezones.py"
MINIMIZE = ROOT / "runtime" / "minimize-inventory.py"
INVENTORIES = ROOT / "tests" / "fixtures" / "rhosp" / "inventory"
OUTPUTS = ROOT / "tests" / "fixtures" / "rhosp" / "node_timezones"
HOSTS = "overcloud-controller-0,overcloud-controller-1,overcloud-novacompute-0"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


nt = _load(TZ_FILTER, "node_timezones")
mi = _load(MINIMIZE, "minimize_inventory")


def _main(argv, data):
    out = io.BytesIO()
    err = io.StringIO()
    rc = nt.main(argv, stdin=io.BytesIO(data), stdout=out, stderr=err)
    return rc, out.getvalue().decode("ascii"), err.getvalue()


def _zone(data, hosts=HOSTS):
    return _main(["zone", hosts], data)


def _output(name):
    return (OUTPUTS / f"{name}.txt").read_bytes()


def _line(host, target, source=None, **stat):
    info = {"exists": True, "islnk": True, "lnk_target": target}
    if source is not None:
        info["lnk_source"] = source
    info.update(stat)
    return f"{host} | SUCCESS => {json.dumps({'changed': False, 'stat': info})}\n"


def _all(target, hosts=HOSTS, **kwargs):
    return "".join(_line(h, target, **kwargs) for h in hosts.split(",")).encode()


def _assert_fail(result, message):
    rc, out, err = result
    assert rc == 1
    assert out == ""
    assert err == message + "\n"
    assert "overcloud-" not in err
    assert err.endswith("; set the zone with --log-timezone TZ\n")


# --- hosts ------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["overcloud.json", "leak.json", "custom_controller.json"])
def test_hosts_equal_the_generator_nodes(name):
    full = json.loads((INVENTORIES / name).read_text(encoding="utf-8"))
    minimal = mi.minimize_bytes(json.dumps(full).encode())
    rc, out, err = _main(["hosts"], minimal)
    assert rc == 0, err
    assert out.endswith("\n") and out.count("\n") == 1
    hosts = out[:-1].split(",")
    assert hosts == sorted(hosts)
    expected = sorted(n.name for n in build_config(full, cloud="overcloud").nodes)
    assert hosts == expected


def test_hosts_leak_fixture():
    minimal = mi.minimize_bytes((INVENTORIES / "leak.json").read_bytes())
    rc, out, _err = _main(["hosts"], minimal)
    assert rc == 0
    assert out == (
        "overcloud-computeinstanceha-0,overcloud-controller-0,overcloud-controller-1,"
        "overcloud-controller-2,overcloud-novacompute-0,overcloud-novacompute-1\n"
    )
    assert "cephstorage" not in out
    assert "undercloud" not in out


def test_hosts_nested_children_resolved():
    inventory = {
        "Controller": {"children": ["ctl_a"]},
        "ctl_a": {"hosts": ["ctl-0"], "children": ["Controller"]},
        "ComputeHCI": {"hosts": ["hci-0"]},
        "Computeish_x": {"hosts": ["no-0"]},
        "Other": {"hosts": ["other-0"]},
    }
    rc, out, _err = _main(["hosts"], json.dumps(inventory).encode())
    assert rc == 0
    assert out == "ctl-0,hci-0\n"


@pytest.mark.parametrize(
    "inventory,message",
    [
        ({"Compute": {"hosts": ["c0"]}}, nt.ERR_NO_CONTROLLER),
        ({"Controller": {"hosts": ["-x"]}}, nt.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["a,b"]}}, nt.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["a b"]}}, nt.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["*"]}}, nt.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["all"]}, "all": {"children": ["Controller"]}}, nt.ERR_HOST_NAME),
        ({"Controller": {"hosts": ["Compute"]}, "Compute": {"hosts": []}}, nt.ERR_HOST_NAME),
        ({"Controller": {"hosts": "c0"}}, nt.ERR_INVENTORY),
        ({"Controller": []}, nt.ERR_INVENTORY),
        ([], nt.ERR_INVENTORY),
        ({"Controller": {"hosts": [f"c{i}" for i in range(1001)]}}, nt.ERR_TOO_MANY),
    ],
    ids=[
        "no-controller", "dash", "comma", "space", "glob", "all-group", "group-name",
        "bad-hosts", "bad-group", "list", "too-many",
    ],
)  # fmt: skip
def test_hosts_errors(inventory, message):
    rc, out, err = _main(["hosts"], json.dumps(inventory).encode())
    assert (rc, out, err) == (1, "", message + "\n")


def test_hosts_children_too_deep():
    inventory = {"Controller": {"hosts": ["c0"], "children": ["g0"]}}
    for i in range(20):
        inventory[f"g{i}"] = {"hosts": [], "children": [f"g{i + 1}"]}
    inventory["g20"] = {"hosts": []}
    rc, _out, err = _main(["hosts"], json.dumps(inventory).encode())
    assert (rc, err) == (1, nt.ERR_DEPTH + "\n")


@pytest.mark.parametrize("data", [b"not json", b"\xff", b"{" * 100000, b"1" * 100])
def test_hosts_bad_json(data):
    rc, out, err = _main(["hosts"], data)
    assert (rc, out, err) == (1, "", nt.ERR_INVENTORY + "\n")


def test_hosts_input_over_8_mib():
    rc, _out, err = _main(["hosts"], b" " * (nt.MAX_INVENTORY_BYTES + 1))
    assert (rc, err) == (1, nt.ERR_INVENTORY + "\n")


# --- zone: fixtures ---------------------------------------------------------------------


@pytest.mark.parametrize("name,zone", [("etc_utc", "UTC"), ("jakarta", "Asia/Jakarta")])
def test_zone_fixtures_ok(name, zone):
    assert _zone(_output(name)) == (0, zone + "\n", "")


@pytest.mark.parametrize(
    "name,message",
    [
        ("unreachable", nt.ERR_FAILED),
        ("failed", nt.ERR_FAILED),
        ("not_symlink", nt.ERR_NOT_LINK),
        ("mixed", nt.ERR_MIXED),
        ("right", nt.ERR_UNKNOWN),
        ("traversal", nt.ERR_UNKNOWN),
        ("missing_host", nt.ERR_MISSING),
    ],
)
def test_zone_fixtures_fail_closed(name, message):
    result = _zone(_output(name))
    _assert_fail(result, message)
    assert "192.0.2" not in result[2]


# --- zone: names --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target,zone",
    [
        ("../usr/share/zoneinfo/UTC", "UTC"),
        ("/usr/share/zoneinfo/UTC", "UTC"),
        ("../../usr/share/zoneinfo/Etc/UTC", "UTC"),
        ("../usr/share/zoneinfo/Etc/Universal", "UTC"),
        ("../usr/share/zoneinfo/Etc/Zulu", "UTC"),
        ("../usr/share/zoneinfo/Universal", "UTC"),
        ("../usr/share/zoneinfo/Zulu", "UTC"),
        ("/usr/share/zoneinfo/Asia/Jakarta", "Asia/Jakarta"),
        ("../usr/share/zoneinfo/America/Argentina/Buenos_Aires", "America/Argentina/Buenos_Aires"),
        ("../usr/share/zoneinfo/Etc/GMT-7", "Etc/GMT-7"),
        ("../usr/share/zoneinfo/Europe/Amsterdam", "Europe/Amsterdam"),
    ],
)
def test_zone_names(target, zone):
    assert nt.zone_name(target) == zone
    assert _zone(_all(target)) == (0, zone + "\n", "")


@pytest.mark.parametrize(
    "target",
    [
        "usr/share/zoneinfo/UTC",
        "./usr/share/zoneinfo/UTC",
        "//usr/share/zoneinfo/UTC",
        "/usr/share/zoneinfo/",
        "/usr/share/zoneinfo/../../../etc/shadow",
        "/usr/share/zoneinfo/Asia/../UTC",
        "/usr/share/zoneinfo/./UTC",
        "/usr/share/zoneinfo/Asia//Jakarta",
        "/usr/share/zoneinfo/posix/Asia/Jakarta",
        "/usr/share/zoneinfo/right/UTC",
        "/usr/share/zoneinfo/a/b/c/d",
        "/usr/share/zoneinfo/Asia/Jakarta\n",
        "/usr/share/zoneinfo/Asia/Jak arta",
        "/usr/lib/zoneinfo/UTC",
        "/etc/alternatives/localtime",
        "/usr/share/zoneinfo/Asia/Jakarta/",
        "",
        None,
        7,
    ],
)
def test_zone_unknown_targets(target):
    assert nt.zone_name(target) is None
    _assert_fail(_zone(_all(target)), nt.ERR_UNKNOWN)


def test_zone_falls_back_to_lnk_source():
    data = _all("/etc/alternatives/tz", source="/usr/share/zoneinfo/Asia/Jakarta")
    assert _zone(data) == (0, "Asia/Jakarta\n", "")


def test_zone_lnk_target_wins_over_source():
    data = _all("../usr/share/zoneinfo/Asia/Jakarta", source="/usr/share/zoneinfo/Asia/Makassar")
    assert _zone(data) == (0, "Asia/Jakarta\n", "")


def test_zone_utc_aliases_are_one_zone():
    hosts = HOSTS.split(",")
    data = (
        _line(hosts[0], "../usr/share/zoneinfo/UTC")
        + _line(hosts[1], "../usr/share/zoneinfo/Etc/UTC")
        + _line(hosts[2], "/usr/share/zoneinfo/Zulu")
    ).encode()
    assert _zone(data) == (0, "UTC\n", "")


# --- zone: output shape ---------------------------------------------------------------


@pytest.mark.parametrize(
    "stat,message",
    [
        ({"islnk": False}, nt.ERR_NOT_LINK),
        ({"exists": False}, nt.ERR_NOT_LINK),
        ({"islnk": "true"}, nt.ERR_NOT_LINK),
    ],
)
def test_zone_not_a_symlink(stat, message):
    _assert_fail(_zone(_all("../usr/share/zoneinfo/UTC", **stat)), message)


@pytest.mark.parametrize(
    "text",
    [
        "garbage\n",
        "overcloud-controller-0 | SUCCESS => not json\n",
        "overcloud-controller-0 | SUCCESS => []\n",
        'overcloud-controller-0 | SUCCESS => {"changed": false}\n',
        'overcloud-controller-0 | SUCCESS => {"stat": []}\n',
        'overcloud-controller-0 | CHANGED => {"stat": {}}\n',
        "\x1b[0;32movercloud-controller-0 | SUCCESS => {}\x1b[0m\n",
        'other-host | SUCCESS => {"stat": {}}\n',
        "\n",
    ],
    ids=["text", "bad-json", "list", "no-stat", "stat-list", "changed", "color", "other", "blank"],
)
def test_zone_unreadable_output(text):
    _assert_fail(_zone(text.encode() + _all("../usr/share/zoneinfo/UTC")), nt.ERR_OUTPUT)


def test_zone_empty_output_is_missing():
    _assert_fail(_zone(b""), nt.ERR_MISSING)


def test_zone_host_twice():
    host = HOSTS.split(",")[0]
    data = _all("../usr/share/zoneinfo/UTC") + _line(host, "../usr/share/zoneinfo/UTC").encode()
    _assert_fail(_zone(data), nt.ERR_TWICE)


def test_zone_failure_wins_over_spoofed_success():
    # An unreachable message spanning lines cannot hide the failure.
    host = HOSTS.split(",")[1]
    data = (
        _all("../usr/share/zoneinfo/UTC").decode()
        + f"{host} | UNREACHABLE!: boom\n"
        + _line(host, "../usr/share/zoneinfo/UTC")
    ).encode()
    _assert_fail(_zone(data), nt.ERR_FAILED)


def test_zone_skipped_is_a_failure():
    host = HOSTS.split(",")[0]
    data = f"{host} | SKIPPED\n".encode() + _all("../usr/share/zoneinfo/UTC", hosts=HOSTS)
    _assert_fail(_zone(data), nt.ERR_FAILED)


def test_zone_very_long_line():
    host = HOSTS.split(",")[0]
    padding = "x" * (nt.MAX_LINE_CHARS + 10)
    data = _line(host, "../usr/share/zoneinfo/UTC", pad=padding).encode()
    _assert_fail(_zone(data, hosts=host), nt.ERR_OUTPUT)


def test_zone_input_over_4_mib():
    _assert_fail(_zone(b"x" * (nt.MAX_OUTPUT_BYTES + 1)), nt.ERR_TOO_BIG)


def test_zone_invalid_utf8():
    _assert_fail(_zone(b"\xff\n"), nt.ERR_OUTPUT)


def test_zone_huge_integer_rejected():
    host = HOSTS.split(",")[0]
    data = _line(host, "../usr/share/zoneinfo/UTC", size=1).replace(
        '"size": 1', '"size": ' + "9" * 5000
    )
    _assert_fail(_zone(data.encode(), hosts=host), nt.ERR_OUTPUT)


def test_zone_messages_never_echo_input():
    for name in ("unreachable", "failed", "not_symlink", "mixed", "right", "traversal"):
        _rc, _out, err = _zone(_output(name))
        for word in ("overcloud", "Jakarta", "shadow", "right/", "Connection", "Permission"):
            assert word not in err, (name, word)


# --- usage --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["zone"],
        ["hosts", "x"],
        ["zone", ""],
        ["zone", "a,,b"],
        ["zone", "-a"],
        ["zone", "a b"],
        ["zone", "a", "b"],
        ["zone", ",".join(f"h{i}" for i in range(1001))],
        ["other"],
    ],
)
def test_usage_errors(argv):
    rc, out, err = _main(argv, b"")
    assert (rc, out, err) == (2, "", nt.ERR_USAGE + "\n")


# --- as a script ---------------------------------------------------------------------------


def _run(argv, data):
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [sys.executable, "-I", "-S", str(TZ_FILTER), *argv],
        input=data,
        capture_output=True,
        timeout=60,
        check=False,
    )


def test_script_zone_and_hosts():
    result = _run(["zone", HOSTS], _output("jakarta"))
    assert (result.returncode, result.stdout, result.stderr) == (0, b"Asia/Jakarta\n", b"")
    minimal = mi.minimize_bytes((INVENTORIES / "overcloud.json").read_bytes())
    result = _run(["hosts"], minimal)
    assert result.returncode == 0
    assert result.stdout.count(b"\n") == 1


def test_script_failure_has_no_traceback():
    result = _run(["zone", HOSTS], _output("unreachable"))
    assert result.returncode == 1
    assert result.stdout == b""
    assert result.stderr == (nt.ERR_FAILED + "\n").encode()


def test_name_pattern_equals_config_names():
    assert nt.NAME_RE.pattern == tripleo_inventory._NAME_RE.pattern
    assert nt.COMPUTE_GROUP_RE.pattern == tripleo_inventory._COMPUTE_GROUP_RE.pattern
    assert nt.CONTROLLER_GROUP == tripleo_inventory.CONTROLLER_GROUP
    assert nt.MAX_HOSTS == tripleo_inventory.MAX_HOSTS
    assert nt.MAX_CHILDREN_DEPTH == tripleo_inventory.MAX_CHILDREN_DEPTH


def test_stdlib_only_no_process_no_file():
    tree = ast.parse(TZ_FILTER.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module)
    assert imported == {"json", "re", "sys"}
    calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "open" not in calls
    assert "eval" not in calls
    assert "exec" not in calls
