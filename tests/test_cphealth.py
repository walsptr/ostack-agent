"""Tests for cphealth.py: pure crm_mon / podman ps parsers (fixture-based)."""

import ast
import dataclasses
from pathlib import Path

import pytest

from ostack_agent import cphealth
from ostack_agent.cphealth import (
    BundleSummary,
    Capped,
    ContainerStatus,
    PacemakerStatus,
    parse_crm_mon,
    parse_podman_ps,
)
from ostack_agent.normalize import clean_line

CP = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "cp"


def _clean(name):
    """Fixture lines through the same cleaning path the adapter uses."""
    raw = (CP / name).read_text(encoding="utf-8").split("\n")
    return [c for c in (clean_line(line, 300) for line in raw) if c]


def _strings(obj):
    """Every string inside a (nested) result dataclass."""
    if isinstance(obj, str):
        yield obj
    elif dataclasses.is_dataclass(obj):
        for field in dataclasses.fields(obj):
            yield from _strings(getattr(obj, field.name))
    elif isinstance(obj, (tuple, list)):
        for item in obj:
            yield from _strings(item)


def test_module_is_pure():
    tree = ast.parse(Path(cphealth.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"re", "dataclasses", "typing"}
    for word in ("open(", "subprocess", "socket", "os."):
        assert word not in Path(cphealth.__file__).read_text(encoding="utf-8")


def test_results_are_frozen():
    for value in (Capped(), BundleSummary("x"), PacemakerStatus(), ContainerStatus()):
        with pytest.raises(dataclasses.FrozenInstanceError):
            value.total = 1  # type: ignore[misc]


# --------------------------------------------------------------------------
# crm_mon
# --------------------------------------------------------------------------


def _bundle(status, name):
    return next(b for b in status.bundles if b.name == name)


def test_crm_mon_healthy_fixture():
    status = parse_crm_mon(_clean("crm_mon.txt"))
    assert status.parsed is True
    assert status.quorum is True
    assert status.dc == "controller-1"
    assert status.online == Capped(("controller-0", "controller-1", "controller-2"))
    assert status.offline == Capped()
    assert status.standby == Capped()
    names = [b.name for b in status.bundles]
    assert names == [
        "galera-bundle",
        "rabbitmq-bundle",
        "redis-bundle",
        "haproxy-bundle",
        "ovn-dbs-bundle",
        "openstack-cinder-volume",
    ]
    assert status.missing_bundles == ()
    assert status.bundles_omitted == 0
    for name in ("galera-bundle", "redis-bundle", "haproxy-bundle", "ovn-dbs-bundle"):
        bundle = _bundle(status, name)
        assert (bundle.total, bundle.healthy, bundle.unhealthy) == (3, 3, Capped())
    rabbit = _bundle(status, "rabbitmq-bundle")
    assert (rabbit.total, rabbit.healthy) == (3, 2)
    assert rabbit.unhealthy == Capped(("rabbitmq-bundle-2 Stopped",))
    cinder = _bundle(status, "openstack-cinder-volume")
    assert (cinder.total, cinder.healthy) == (1, 1)
    assert len(status.failed_actions.items) == 1
    assert status.failed_actions.items[0].startswith(
        "rabbitmq-bundle-2_monitor_60000 on controller-2"
    )
    assert all(len(a) <= cphealth.MAX_FAILED_ACTION_LEN for a in status.failed_actions.items)


def test_crm_mon_degraded_fixture():
    status = parse_crm_mon(_clean("crm_mon_degraded.txt"))
    assert status.parsed is True
    assert status.quorum is False
    assert status.dc == "controller-0"
    assert status.online.items == ("controller-0",)
    assert status.offline.items == ("controller-2",)
    assert status.standby.items == ("controller-1",)
    assert status.missing_bundles == ("ovn-dbs-bundle",)
    galera = _bundle(status, "galera-bundle")
    assert (galera.total, galera.healthy) == (3, 0)
    assert galera.unhealthy.items[0] == "galera-bundle-0 FAILED Promoted controller-0"
    redis = _bundle(status, "redis-bundle")
    assert (redis.total, redis.healthy) == (3, 0)
    assert redis.unhealthy.items[0] == "redis-bundle-0 Promoted controller-0 (unmanaged)"
    assert status.maintenance_mode is True
    assert status.other.items == ("controller-3 maintenance", "controller-4 pending")
    assert status.stopped_resources == Capped(
        ("ip-198.51.100.10 Stopped", "ip-198.51.100.11 Started controller-0 (blocked)")
    )
    haproxy = _bundle(status, "haproxy-bundle")
    assert (haproxy.total, haproxy.healthy) == (3, 1)
    assert len(status.failed_actions.items) == 2


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [""],
        ["Error: cluster is not available on this node"],
        ["random", "* Online: [ controller-0 ]"],
        ["crm_mon: Error: cluster is not available on this node"],
    ],
)
def test_crm_mon_unrecognized(lines):
    assert parse_crm_mon(lines) == PacemakerStatus(parsed=False)


def test_crm_mon_quorum_unknown_and_no_dc():
    status = parse_crm_mon(["Cluster Summary:", "* Current DC: NONE"])
    assert status.parsed is True
    assert status.quorum is None
    assert status.dc is None


def test_crm_mon_node_state_lines():
    status = parse_crm_mon(
        [
            "Node List:",
            "* Node c-0: UNCLEAN (offline)",
            "* Node c-1: OFFLINE",
            "* Node c-2: online",
            "* Node c-3: standby (with active resources)",
            "* Node bad;name: standby",
        ]
    )
    assert status.offline.items == ("c-0", "c-1")
    assert status.online.items == ("c-2",)
    assert status.standby.items == ("c-3",)


@pytest.mark.parametrize(
    "garbled, shown",
    [
        ("* galera-bundle-2 FAILED something weird", "galera-bundle-2"),
        ("* galera-bundle-2", "galera-bundle-2"),
        ("galera-bundle-2 (ocf:heartbeat:galera) Promoted c-2", "galera-bundle-2"),
        ("* galera-bundle-2;x (ocf:heartbeat:galera): Promoted c-2", "galera-bundle-?"),
    ],
)
def test_crm_mon_garbled_replica_counts_unhealthy(garbled, shown):
    lines = [
        "Node List:",
        "* Online: [ c-0 c-1 c-2 ]",
        "Full List of Resources:",
        "* Container bundle set: galera-bundle [img]:",
        "* galera-bundle-0 (ocf:heartbeat:galera): Promoted c-0",
        garbled,
        "* galera-bundle-1 (ocf:heartbeat:galera): Promoted c-1",
        "* ip-198.51.100.10 (ocf:heartbeat:IPaddr2): Started c-0",
    ]
    status = parse_crm_mon(lines)
    (galera,) = [b for b in status.bundles if b.name == "galera-bundle"]
    assert (galera.total, galera.healthy) == (3, 2)
    assert galera.unhealthy.items == (f"{shown} {cphealth.UNRECOGNIZED}",)
    # A line without the bundle prefix still ends the bundle.
    assert status.stopped_resources.items == ()


def test_crm_mon_other_line_still_ends_bundle():
    lines = [
        "Node List:",
        "Full List of Resources:",
        "* Container bundle set: galera-bundle [img]:",
        "* galera-bundle-0 (ocf:heartbeat:galera): Promoted c-0",
        "* something else entirely",
        "* galera-bundle-1 FAILED weird",
    ]
    (galera,) = parse_crm_mon(lines).bundles
    assert (galera.total, galera.healthy) == (1, 1)


def _extra_bundles(count, unhealthy):
    lines = ["Node List:", "* Online: [ c-0 ]", "Full List of Resources:"]
    for b in range(count):
        state = "Stopped" if b in unhealthy else "Started c-0"
        lines.append(f"* Container bundle set: extra{b}-bundle [img]:")
        lines.append(f"* extra{b}-bundle-0 (ocf:heartbeat:podman): {state}")
    return lines


@pytest.mark.parametrize(
    "count, unhealthy, omitted_unhealthy",
    [
        (11, {10}, 0),
        (15, {14}, 0),
        (30, {0, 29}, 0),
        (30, set(range(18, 30)), 2),
        (12, set(range(12)), 2),
    ],
)
def test_crm_mon_unhealthy_bundles_kept_before_cap(count, unhealthy, omitted_unhealthy):
    status = parse_crm_mon(_extra_bundles(count, unhealthy))
    assert len(status.bundles) == cphealth.MAX_OTHER_BUNDLES
    assert status.bundles_omitted == count - cphealth.MAX_OTHER_BUNDLES
    assert status.bundles_omitted_unhealthy == omitted_unhealthy
    shown_bad = {b.name for b in status.bundles if b.healthy != b.total}
    assert len(shown_bad) == min(len(unhealthy), cphealth.MAX_OTHER_BUNDLES)
    # Stable: unhealthy first, each group in crm_mon order.
    expected_bad = [f"extra{b}-bundle" for b in sorted(unhealthy)]
    assert [b.name for b in status.bundles][: len(shown_bad)] == expected_bad[: len(shown_bad)]


def test_crm_mon_caps_lists():
    names = " ".join(f"c-{i}" for i in range(50))
    lines = ["Node List:", f"* Online: [ {names} ]", "Full List of Resources:"]
    for b in range(15):
        lines.append(f"* Container bundle set: extra{b}-bundle [img]:")
        lines.append(f"* extra{b}-bundle-0 (ocf:heartbeat:podman): Started c-0")
    lines.append("* Container bundle set: galera-bundle [img]:")
    for i in range(25):
        lines.append(f"* galera-bundle-{i} (ocf:heartbeat:galera): Stopped")
    lines.append("Failed Resource Actions:")
    for i in range(30):
        lines.append(f"* action-{i} " + "x" * 400)
    status = parse_crm_mon(lines)
    assert len(status.online.items) == cphealth.MAX_NODE_NAMES
    assert status.online.omitted == 50 - cphealth.MAX_NODE_NAMES
    assert status.bundles[0].name == "galera-bundle"
    assert len(status.bundles) == 1 + cphealth.MAX_OTHER_BUNDLES
    assert status.bundles_omitted == 15 - cphealth.MAX_OTHER_BUNDLES
    galera = status.bundles[0]
    assert galera.total == 25
    assert len(galera.unhealthy.items) == cphealth.MAX_BUNDLE_ISSUES
    assert galera.unhealthy.omitted == 25 - cphealth.MAX_BUNDLE_ISSUES
    assert len(status.failed_actions.items) == cphealth.MAX_FAILED_ACTIONS
    assert status.failed_actions.omitted == 20
    assert all(len(a) <= 200 for a in status.failed_actions.items)


def test_crm_mon_instance_must_belong_to_bundle():
    status = parse_crm_mon(
        [
            "Full List of Resources:",
            "* Container bundle set: galera-bundle [img]:",
            "* galera-bundle-0 (ocf:heartbeat:galera): Promoted c-0",
            "* ip-198.51.100.10 (ocf:heartbeat:IPaddr2): Stopped",
            "* galera-bundle-1 (ocf:heartbeat:galera): Stopped",
            "Cluster Summary:",
        ]
    )
    galera = status.bundles[0]
    assert (galera.total, galera.healthy, galera.unhealthy) == (1, 1, Capped())


def test_crm_mon_long_status_shortened():
    status = parse_crm_mon(
        [
            "Node List:",
            "* Container bundle set: redis-bundle [img]:",
            "* redis-bundle-0 (ocf:heartbeat:redis): FAILED " + "y" * 300,
        ]
    )
    (item,) = status.bundles[0].unhealthy.items
    assert len(item) <= len("redis-bundle-0 ") + cphealth.MAX_STATUS_LEN


def test_crm_mon_ignores_non_printable_lines():
    status = parse_crm_mon(["Node List:", "* Online: [ c-0\x1b[31m ]", "* Online: [ c-1 ]", 5])
    assert status.online.items == ("c-1",)


# --------------------------------------------------------------------------
# podman ps
# --------------------------------------------------------------------------


def test_podman_ps_fixture():
    status = parse_podman_ps(_clean("podman_ps.txt"))
    assert status.total == 17
    assert status.running == 16
    assert status.unhealthy == Capped(("nova_scheduler",))
    assert status.exited_nonzero == Capped()
    assert status.malformed == 0


def test_podman_ps_exit_codes_and_malformed():
    status = parse_podman_ps(
        [
            "a|Exited (0) 3 days ago",
            "b|Exited (1) 2 hours ago",
            "c|Exited (137) 1 hour ago",
            "d|Created",
            "no separator here",
            "bad name|Up 1 day",
            "pass=***|Up 1 day",
            "|Up 1 day",
            "x" * 129 + "|Up",
            "",
            "e|Up 1 day ago (healthy)",
            "f|Up 1 day ago (unhealthy)",
            "g\x1b[31m|Up",
            None,
        ]
    )
    assert status.total == 6
    assert status.running == 2
    assert status.unhealthy.items == ("f",)
    assert status.exited_nonzero.items == ("b", "c")
    assert status.malformed == 7


def test_podman_ps_caps_names():
    lines = [f"n{i}|Up 1 day (unhealthy)" for i in range(30)]
    lines += [f"x{i}|Exited (2) now" for i in range(25)]
    status = parse_podman_ps(lines)
    assert status.unhealthy.items == tuple(f"n{i}" for i in range(20))
    assert status.unhealthy.omitted == 10
    assert len(status.exited_nonzero.items) == 20
    assert status.exited_nonzero.omitted == 5


def test_parsers_never_show_secrets_or_control_chars():
    crm = _clean("crm_mon.txt")
    raw_extra = [
        "* Current DC: password=FAKEpass123 - partition with quorum",
        "* Online: [ \x1b[31mcontroller-9 token=FAKEtok999 ]",
        "* Container bundle set: galera-bundle [img]:",
        "* galera-bundle-7 (ocf:heartbeat:galera): FAILED password=FAKEpass123",
        "Failed Resource Actions:",
        "* x on c-0 \x9b31m secret=FAKEsec456",
        "* y on c-0 transport_url=rabbit://u:FAKEpw789@h:5672/",
    ]
    crm += [c for c in (clean_line(line, 300) for line in raw_extra) if c]
    podman = _clean("podman_ps.txt") + [
        c
        for c in (
            clean_line(line, 300)
            for line in (
                "password=FAKEpass123|Up",
                "ok_name|Up password=FAKEpass123 (unhealthy)",
                "evil\x1b[2J|Exited (1)",
                "ctl\x07x|Up",
            )
        )
        if c
    ]
    for result in (parse_crm_mon(crm), parse_podman_ps(podman)):
        for text in _strings(result):
            for secret in ("FAKEpass123", "FAKEtok999", "FAKEsec456", "FAKEpw789"):
                assert secret not in text
            assert text.isprintable(), repr(text)
            assert "\x1b" not in text and "\x9b" not in text


def test_healthy_fixture_has_no_maintenance_or_stopped_resources():
    status = parse_crm_mon(_clean("crm_mon.txt"))
    assert status.maintenance_mode is False
    assert status.other == Capped()
    assert status.stopped_resources == Capped()


@pytest.mark.parametrize(
    "status, healthy",
    [
        ("Started controller-0", True),
        ("Promoted controller-0", True),
        ("Unpromoted controller-1", True),
        ("Started controller-0 (blocked)", False),
        ("Promoted controller-0 (unmanaged)", False),
        ("Started controller-0 (failed)", False),
        ("Stopped (disabled)", False),
        ("Started (disabled)", False),
        ("FAILED Promoted controller-0", False),
        ("Started FAILED", False),
        ("Master controller-0", False),
        ("Slave controller-1", False),
        ("Stopped", False),
        ("Starting controller-0", False),
        ("", False),
    ],
)
def test_is_healthy(status, healthy):
    assert cphealth.is_healthy(status) is healthy


@pytest.mark.parametrize(
    "status",
    ["Started X (blocked)", "Promoted X (unmanaged)", "Master X", "Slave X"],
)
def test_bundle_instance_with_marker_is_unhealthy(status):
    result = parse_crm_mon(
        [
            "Cluster Summary:",
            "Full List of Resources:",
            "* Container bundle set: galera-bundle [img]:",
            f"* galera-bundle-0 (ocf:heartbeat:galera): {status}",
        ]
    )
    galera = result.bundles[0]
    assert (galera.total, galera.healthy) == (1, 0)
    assert galera.unhealthy.items == (f"galera-bundle-0 {status}",)


def test_stopped_resources_only_in_resource_section_and_capped():
    lines = ["Node List:", "* stray-x (ocf:heartbeat:IPaddr2): Stopped", "Full List of Resources:"]
    lines += [f"* ip-{i} (ocf:heartbeat:IPaddr2): Stopped" for i in range(30)]
    lines += ["* ip-ok (ocf:heartbeat:IPaddr2): Started c-0"]
    status = parse_crm_mon(lines)
    assert len(status.stopped_resources.items) == cphealth.MAX_STOPPED_RESOURCES
    assert status.stopped_resources.omitted == 30 - cphealth.MAX_STOPPED_RESOURCES
    assert status.stopped_resources.items[0] == "ip-0 Stopped"
    assert not any("stray" in i or "ip-ok" in i for i in status.stopped_resources.items)


def test_other_nodes_capped_and_validated():
    lines = ["Node List:", "* Node bad;name: maintenance", "* Node c-x: online (weird)"]
    lines += [f"* Node c-{i}: pending" for i in range(40)]
    status = parse_crm_mon(lines)
    assert status.other.items[0] == "c-x online (weird)"
    assert len(status.other.items) == cphealth.MAX_OTHER_NODES
    assert status.other.omitted == 41 - cphealth.MAX_OTHER_NODES
    assert not any("bad" in i for i in status.other.items)


def test_maintenance_banner_detected():
    status = parse_crm_mon(["Cluster Summary:", "*** Resource management is DISABLED ***"])
    assert status.maintenance_mode is True


def test_maintenance_banner_not_spoofable_from_failed_action():
    action = "* x_start_0 on c-0 'error' (1): exitreason='Resource management is DISABLED'"
    status = parse_crm_mon(
        [
            "Cluster Summary:",
            "* Current DC: c-0 (version 2.1) - partition with quorum",
            "Failed Resource Actions:",
            action,
        ]
    )
    assert status.maintenance_mode is False
    assert any("x_start_0" in a for a in status.failed_actions.items)


def test_podman_other_statuses():
    status = parse_podman_ps(
        [
            "a|Created",
            "b|Paused",
            "c|Stopping",
            "d|Restarting (1) 2 seconds ago",
            "e|Exited (0) 1 day ago",
            "f|Exited (2) 1 day ago",
            "g|Up 1 day",
            "h|" + "z" * 200,
        ]
    )
    assert status.total == 8
    assert status.running == 1
    assert status.exited_nonzero.items == ("f",)
    assert status.other.items[:4] == (
        "a Created",
        "b Paused",
        "c Stopping",
        "d Restarting (1) 2 seconds ago",
    )
    assert len(status.other.items) == 5
    assert len(status.other.items[4]) <= len("h ") + cphealth.MAX_STATUS_LEN


def test_podman_other_capped():
    status = parse_podman_ps([f"n{i}|Created" for i in range(25)])
    assert len(status.other.items) == cphealth.MAX_CONTAINER_NAMES
    assert status.other.omitted == 5
