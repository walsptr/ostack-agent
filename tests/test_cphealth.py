"""Tests for cphealth.py: pure crm_mon / podman ps parsers (fixture-based)."""

import ast
import dataclasses
import re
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
from ostack_agent.platform.rhosp import MAX_CP_LINE_LEN
from tests.test_scenario_no_valid_host import _assert_scrubbed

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
        "haproxy-bundle",
        "redis-bundle",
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
    # ovn-dbs-bundle is absent but optional: never listed as missing.
    assert status.missing_bundles == ()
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
    # Invalid name: kept as a placeholder (criterion: never dropped silently).
    assert status.standby.items == ("c-3", "node-?")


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
    # The invalid name becomes one placeholder, its text is never shown.
    assert status.other.items[:2] == ("node-?", "c-x online (weird)")
    assert len(status.other.items) == cphealth.MAX_OTHER_NODES
    assert status.other.omitted == 42 - cphealth.MAX_OTHER_NODES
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


# --------------------------------------------------------------------------
# crm_mon hardening: fencing, inactive resources, clones, remote/guest nodes
# --------------------------------------------------------------------------


def test_crm_mon_hardening_fixture():
    status = parse_crm_mon(_clean("crm_mon_hardening.txt"))
    assert status.parsed is True
    assert status.online == Capped(("controller-0", "controller-1", "controller-2"))
    for name in ("compute-0", "galera-bundle-0@controller-0", "galera-bundle-1@controller-1"):
        assert name not in status.online.items
        assert name not in status.offline.items
    assert status.offline == Capped(
        ("compute-1", "galera-bundle-2@controller-2", "compute-2"),
    )
    assert status.other == Capped()
    assert status.stopped_resources == Capped(
        (
            "compute-unfence-trigger-clone stopped on 2 node(s)",
            "ovn-dbs-clone stopped (disabled) on 1 node(s)",
            "ping FAILED controller-1",
            "ip-198.51.100.11 Stopped",
        )
    )
    rabbit = _bundle(status, "rabbitmq-bundle")
    assert (rabbit.total, rabbit.healthy) == (2, 0)
    assert len(status.failed_actions.items) == 1
    assert status.failed_actions.items[0].startswith("rabbitmq-bundle-0_start_0")
    assert len(status.failed_fencing.items) == 2
    assert status.failed_fencing.items[0].startswith("reboot of controller-2 failed:")
    assert status.failed_fencing.items[1].startswith("pending: reboot of compute-1 pending:")
    assert all(len(a) <= cphealth.MAX_FAILED_ACTION_LEN for a in status.failed_fencing.items)


def _sections(*body):
    return ["Cluster Summary:", "Node List:", "* Online: [ c-0 c-1 ]", *body]


def test_crm_mon_failed_fencing_separate_from_failed_actions():
    status = parse_crm_mon(
        _sections(
            "Failed Fencing Actions:",
            "* reboot of c-1 failed: delegate=c-0, origin=c-0",
            "not a bullet line",
            "Pending Fencing Actions:",
            "* off of c-2 pending: client=x, origin=c-0",
        )
    )
    assert status.failed_actions == Capped()
    assert status.failed_fencing == Capped(
        (
            "reboot of c-1 failed: delegate=c-0, origin=c-0",
            "pending: off of c-2 pending: client=x, origin=c-0",
        )
    )


def test_crm_mon_failed_fencing_capped():
    body = ["Failed Fencing Actions:"] + [
        f"* reboot of c-{i} failed " + "z" * 400 for i in range(8)
    ]
    body += ["Pending Fencing Actions:"] + [f"* reboot of c-{i} pending" for i in range(8)]
    status = parse_crm_mon(_sections(*body))
    assert len(status.failed_fencing.items) == cphealth.MAX_FAILED_FENCING
    assert status.failed_fencing.omitted == 16 - cphealth.MAX_FAILED_FENCING
    assert all(len(a) <= cphealth.MAX_FAILED_ACTION_LEN for a in status.failed_fencing.items)
    assert status.failed_fencing.items[-1] == "pending: reboot of c-1 pending"


def test_crm_mon_inactive_resources():
    status = parse_crm_mon(
        _sections(
            "Inactive Resources:",
            "* ip-198.51.100.20 (ocf:heartbeat:IPaddr2): Stopped",
            "* ip-198.51.100.21 (ocf:heartbeat:IPaddr2): Stopped (disabled)",
            "* Container bundle set: redis-bundle [img]:",
            "* redis-bundle-0 (ocf:heartbeat:redis): Stopped",
        )
    )
    assert status.stopped_resources == Capped(
        ("ip-198.51.100.20 Stopped", "ip-198.51.100.21 Stopped (disabled)")
    )
    redis = _bundle(status, "redis-bundle")
    assert (redis.total, redis.healthy) == (1, 0)


def test_crm_mon_clone_lists():
    status = parse_crm_mon(
        _sections(
            "Full List of Resources:",
            "* Clone Set: a-clone [a]:",
            "* Started: [ c-0 c-1 ]",
            "* Stopped: [ c-2 bad;name c-3 ]",
            "* Clone Set: b-clone [b] (promotable):",
            "* Promoted: [ c-0 ]",
            "* Unpromoted: [ c-1 ]",
            "* Stopped (disabled): [ c-2 ]",
            "* Clone Set: c-clone [c] (promotable):",
            "* Promoted: [ c-0 ]",
            "* Unpromoted: [ c-1 c-2 ]",
            "* Clone Set: bad;clone [d]:",
            "* Stopped: [ c-0 ]",
            "* Clone Set: e-clone [e]:",
            "* e (ocf:heartbeat:e): FAILED c-1",
            "* e (ocf:heartbeat:e): Started c-0",
            "* Started: [ c-2 ]",
        )
    )
    assert status.stopped_resources == Capped(
        (
            "a-clone stopped on 2 node(s)",
            "b-clone stopped (disabled) on 1 node(s)",
            "clone-? stopped on 1 node(s)",
            "e FAILED c-1",
        )
    )
    assert all("bad" not in item for item in status.stopped_resources.items)


def test_crm_mon_clone_unknown_list_state_is_unhealthy():
    status = parse_crm_mon(
        _sections("Full List of Resources:", "* Clone Set: m-clone [m]:", "* Masters: [ c-0 ]")
    )
    assert status.stopped_resources == Capped(("m-clone Masters on 1 node(s)",))


def test_crm_mon_clone_healthy_only():
    status = parse_crm_mon(
        _sections(
            "Full List of Resources:",
            "* Clone Set: a-clone [a]:",
            "* Started: [ c-0 c-1 ]",
            "* Container bundle set: galera-bundle [img]:",
            "* galera-bundle-0 (ocf:heartbeat:galera): Promoted c-0",
        )
    )
    assert status.stopped_resources == Capped()
    assert _bundle(status, "galera-bundle").healthy == 1


def test_crm_mon_stopped_list_outside_clone_fails_closed():
    # A list line outside any recognized clone is still reported as clone-?.
    status = parse_crm_mon(
        _sections(
            "Full List of Resources:",
            "* Stopped: [ c-0 bad;name c-1 ]",
            "* Started: [ c-0 ]",
            "Inactive Resources:",
            "* Stopped (disabled): [ c-2 ]",
        )
    )
    assert status.stopped_resources == Capped(
        ("clone-? stopped on 2 node(s)", "clone-? stopped (disabled) on 1 node(s)")
    )
    assert status.offline == Capped()


def test_crm_mon_list_outside_resource_sections_ignored():
    status = parse_crm_mon(
        _sections("Failed Resource Actions:", "Cluster Summary:", "* Stopped: [ c-0 ]")
    )
    assert status.stopped_resources == Capped()


@pytest.mark.parametrize(
    "header",
    [
        "* Clone Set: x-clone [x] (1 of 2 disabled) [weird]:",
        "* Clone Set: x-clone [x] (promotable) extra:",
        "* Clone Set: x-clone [x] (a) (b) (c) (d) (e):",
        "* Clone Set:",
    ],
)
def test_crm_mon_unparseable_clone_header_fails_closed(header):
    status = parse_crm_mon(
        _sections("Full List of Resources:", header, "* Stopped: [ c-1 ]", "* Started: [ c-0 ]")
    )
    assert status.stopped_resources == Capped(
        (f"clone-? {cphealth.UNRECOGNIZED}", "clone-? stopped on 1 node(s)")
    )


@pytest.mark.parametrize(
    "header, issue",
    [
        ("* Clone Set: x-clone [x] (unmanaged):", "x-clone unmanaged"),
        ("* Clone Set: x-clone [x] (promotable, unmanaged):", "x-clone promotable, unmanaged"),
        ("* Clone Set: x-clone [x] (promotable) (disabled):", "x-clone disabled"),
        ("* Clone Set: x-clone [x] (1 of 2 disabled):", "x-clone 1 of 2 disabled"),
        ("* Clone Set: x-clone [x] (maintenance):", "x-clone maintenance"),
        ("* Clone Set: x-clone [x] (blocked):", "x-clone blocked"),
        ("* Clone Set: x-clone [x] (FAILED):", "x-clone FAILED"),
    ],
)
def test_crm_mon_clone_header_tags_unhealthy(header, issue):
    status = parse_crm_mon(_sections("Full List of Resources:", header, "* Started: [ c-0 c-1 ]"))
    assert status.stopped_resources == Capped((issue,))


@pytest.mark.parametrize(
    "header",
    [
        "* Clone Set: x-clone [x]:",
        "* Clone Set: x-clone [x] (promotable):",
        "* Clone Set: x-clone [x] (unique):",
        "* Clone Set: x-clone [x] (promotable, unique):",
    ],
)
def test_crm_mon_clone_header_tags_healthy(header):
    status = parse_crm_mon(_sections("Full List of Resources:", header, "* Started: [ c-0 c-1 ]"))
    assert status.stopped_resources == Capped()


def test_crm_mon_clone_list_state_bounded():
    long_state = "Q" * 5000
    status = parse_crm_mon(
        _sections(
            "Full List of Resources:",
            "* Clone Set: x-clone [x]:",
            f"* {long_state}: [ c-0 ]",
            "* Started (" + "z" * 200 + "): [ c-0 ]",
            "* " + "Q" * 32 + ": [ c-1 ]",
            "* Started (unmanaged): [ c-2 ]",
        )
    )
    items = status.stopped_resources.items
    assert items == (
        f"x-clone {cphealth.UNRECOGNIZED}",
        f"x-clone {cphealth.UNRECOGNIZED}",
        "x-clone " + "Q" * 32 + " on 1 node(s)",
        "x-clone Started (unmanaged) on 1 node(s)",
    )
    assert all(len(item) <= len("x-clone ") + cphealth.MAX_STATUS_LEN + 20 for item in items)


def test_crm_mon_remote_and_guest_nodes():
    status = parse_crm_mon(
        [
            "Node List:",
            "* Online: [ c-0 ]",
            "* RemoteOnline: [ compute-0 ]",
            "* GuestOnline: [ galera-bundle-0@c-0 ]",
            "* RemoteOFFLINE: [ compute-1 bad;name ]",
            "* GuestOFFLINE: [ galera-bundle-1@c-1 x@y@z ]",
            "* Node compute-2: RemoteOFFLINE",
            "* Node galera-bundle-2@c-2: GuestOFFLINE",
            "* Node compute-3: RemoteOnline",
            "* RemoteNode compute-4: OFFLINE",
        ]
    )
    assert status.online == Capped(("c-0",))
    # Invalid offline names become one ``node-?`` placeholder.
    assert status.offline == Capped(
        (
            "compute-1",
            "node-?",
            "galera-bundle-1@c-1",
            "compute-2",
            "galera-bundle-2@c-2",
            "compute-4",
        )
    )
    assert status.other == Capped()


@pytest.mark.parametrize(
    "line, offline",
    [
        ("* GuestNode galera-bundle-1@controller-1: OFFLINE", "galera-bundle-1@controller-1"),
        ("* RemoteNode compute-0: OFFLINE", "compute-0"),
        (
            "* GuestNode galera-bundle-1@controller-1: UNCLEAN (offline)",
            "galera-bundle-1@controller-1",
        ),
        ("* Node galera-bundle-1@controller-1: GuestOFFLINE", "galera-bundle-1@controller-1"),
        ("* Node compute-1: RemoteOFFLINE", "compute-1"),
    ],
)
def test_crm_mon_remote_guest_node_state_offline(line, offline):
    status = parse_crm_mon(["Node List:", "* Online: [ c-0 ]", line])
    assert status.offline == Capped((offline,))
    assert status.online == Capped(("c-0",))


@pytest.mark.parametrize(
    "line",
    [
        "* RemoteNode compute-0: online",
        "* GuestNode galera-bundle-0@c-0: online",
        "* Node compute-0: RemoteOnline",
        "* Node galera-bundle-0@c-0: GuestOnline",
    ],
)
def test_crm_mon_remote_guest_node_state_online_not_listed(line):
    status = parse_crm_mon(["Node List:", "* Online: [ c-0 ]", line])
    assert status.online == Capped(("c-0",))
    assert status.offline == Capped()
    assert status.other == Capped()


def test_crm_mon_plain_node_keeps_strict_name_pattern():
    # '@' is only valid for remote/guest nodes.
    status = parse_crm_mon(
        [
            "Node List:",
            "* Node a@b: OFFLINE",
            "* Node c@d: standby",
            "* Node e@f: online",
            "* Node g@h: pending",
            "* Node c-1: OFFLINE",
        ]
    )
    # '@' names are invalid for cluster nodes: placeholders where unhealthy,
    # dropped from online.
    assert status.offline == Capped(("node-?", "c-1"))
    assert status.standby == Capped(("node-?",))
    assert status.online == Capped()
    assert status.other == Capped(("node-?",))


# --------------------------------------------------------------------------
# Hardening part 2: continuation lines, invalid node names, long lists,
# podman (starting)
# --------------------------------------------------------------------------


def test_crm_mon_pacemaker20_fixture_continuation_lines():
    status = parse_crm_mon(_clean("crm_mon_pcmk20.txt"))
    assert status.parsed is True
    # Continuation lines (last-rc-change=..., origin=...) add no items.
    assert len(status.failed_actions.items) == 2
    assert status.failed_actions.items[0].startswith("rabbitmq-bundle-2_monitor_60000")
    assert status.failed_actions.items[1].startswith("galera-bundle-1_promote_0")
    assert status.failed_fencing.items == (
        "reboot of controller-2 failed: delegate=controller-0, "
        "client=stonith_admin.12345, origin=controller-0,",
        "pending: reboot of controller-2 pending: client=pacemaker-controld.6789,",
    )
    assert not any("last-rc-change" in a for a in status.failed_actions.items)
    # Everything else in the fixture is healthy.
    assert status.stopped_resources == Capped()
    assert all(b.healthy == b.total for b in status.bundles)


@pytest.mark.parametrize(
    "section, field, item",
    [
        ("Failed Resource Actions:", "failed_actions", "unrecognized"),
        ("Failed Fencing Actions:", "failed_fencing", "unrecognized"),
        ("Pending Fencing Actions:", "failed_fencing", "pending: unrecognized"),
    ],
)
def test_crm_mon_text_before_first_action_fails_closed(section, field, item):
    status = parse_crm_mon(
        _sections(section, "something odd", "more odd text", "* x on c-0", "continued")
    )
    # One unrecognized item for the leading text, then the real item; the
    # second leading line and the trailing one are continuations.
    assert getattr(status, field).items == (item, (item[: -len("unrecognized")] + "x on c-0"))


@pytest.mark.parametrize(
    "section, field",
    [
        ("Failed Resource Actions:", "failed_actions"),
        ("Failed Fencing Actions:", "failed_fencing"),
        ("Pending Fencing Actions:", "failed_fencing"),
    ],
)
def test_crm_mon_only_text_in_action_section_is_one_item(section, field):
    status = parse_crm_mon(_sections(section, "odd 1", "odd 2", "odd 3"))
    assert len(getattr(status, field).items) == 1
    assert "odd" not in getattr(status, field).items[0]


def test_crm_mon_continuation_state_resets_per_section():
    status = parse_crm_mon(
        _sections(
            "Failed Resource Actions:",
            "* a on c-0",
            "continued",
            "Failed Fencing Actions:",
            "leading text",
        )
    )
    assert status.failed_actions.items == ("a on c-0",)
    assert status.failed_fencing.items == ("unrecognized",)


def test_crm_mon_continuation_keeps_action_length_capped():
    long = "* " + "a" * 500
    status = parse_crm_mon(_sections("Failed Resource Actions:", long, "b" * 500))
    assert len(status.failed_actions.items) == 1
    assert len(status.failed_actions.items[0]) == cphealth.MAX_FAILED_ACTION_LEN


@pytest.mark.parametrize(
    "line, field",
    [
        ("* OFFLINE: [ c-1 bad;x also;bad ]", "offline"),
        ("* Standby: [ bad;x ]", "standby"),
        ("* RemoteOFFLINE: [ bad;x ]", "offline"),
        ("* GuestOFFLINE: [ a@b@c ]", "offline"),
        ("* Node bad;x: OFFLINE", "offline"),
        ("* Node bad;x: UNCLEAN (offline)", "offline"),
        ("* Node bad;x: standby", "standby"),
        ("* RemoteNode bad;x: OFFLINE", "offline"),
        ("* Node bad;x: maintenance", "other"),
        ("* Node bad;x: pending", "other"),
    ],
)
def test_crm_mon_invalid_node_name_is_placeholder(line, field):
    status = parse_crm_mon(["Node List:", "* Online: [ c-0 ]", line, line])
    items = getattr(status, field).items
    # Exactly one placeholder per category, original text never shown.
    assert items.count("node-?") == 1
    assert not any("bad" in i or "@b@" in i for i in _strings(status))


def test_crm_mon_invalid_online_name_dropped():
    status = parse_crm_mon(["Node List:", "* Online: [ c-0 bad;x ]", "* Node a;b: online"])
    assert status.online == Capped(("c-0",))
    assert status.offline == status.standby == status.other == Capped()


def test_crm_mon_long_clone_stopped_list_read():
    names = " ".join(f"compute-{i:03d}" for i in range(90))
    line = f"* Stopped: [ {names} ]"
    assert len(line) > 1000
    status = parse_crm_mon(_sections("Full List of Resources:", "* Clone Set: x-clone [x]:", line))
    assert status.stopped_resources == Capped(("x-clone stopped on 90 node(s)",))


def test_podman_starting():
    status = parse_podman_ps(
        [
            "a|Up 5 seconds (starting)",
            "b|Up 3 days ago (healthy)",
            "c|Up 3 days ago",
            "d|Up 1 minute (unhealthy)",
        ]
    )
    assert status.running == 4
    assert status.starting == Capped(("a",))
    assert status.unhealthy == Capped(("d",))
    assert status.other == Capped()


def test_podman_starting_capped():
    lines = [f"c{i}|Up 1 second (starting)" for i in range(cphealth.MAX_CONTAINER_NAMES + 3)]
    status = parse_podman_ps(lines)
    assert len(status.starting.items) == cphealth.MAX_CONTAINER_NAMES
    assert status.starting.omitted == 3


def test_podman_fixture_has_no_starting():
    status = parse_podman_ps(_clean("podman_ps.txt"))
    assert status.starting == Capped()


# --------------------------------------------------------------------------
# RHOSP 17.1 verdict rules (I-7): optional bundles, controller-excluded clone
# --------------------------------------------------------------------------

LAB = "crm_mon_rhosp171_lab.txt"
UNFENCE = "compute-unfence-trigger-clone"


def test_bundle_lists():
    assert cphealth.REQUIRED_BUNDLES == ("galera-bundle", "rabbitmq-bundle", "haproxy-bundle")
    assert cphealth.OPTIONAL_BUNDLES == ("redis-bundle", "ovn-dbs-bundle")
    assert cphealth.KEY_BUNDLES == cphealth.REQUIRED_BUNDLES + cphealth.OPTIONAL_BUNDLES
    assert cphealth.CONTROLLER_EXCLUDED_CLONES == (UNFENCE,)


def test_lab_fixture():
    """Synthetic, fictional reconstruction of RHOSP 17.1.13 crm_mon output.

    Shaped after the lab report (docs/lab-tests/2026-11-29-rhosp17.1.md,
    section 3 and row #21): three controllers Online, compute nodes
    RemoteOnline, bundle replicas GuestOnline, no redis/ovn-dbs bundles, one
    stopped VIP and compute-unfence-trigger-clone stopped on the controllers.
    It is not a copy of real output; names and addresses are fictional.
    """
    status = parse_crm_mon(_clean(LAB))
    assert status.parsed is True
    assert status.quorum is True
    assert status.online == Capped(("controller-0", "controller-1", "controller-2"))
    assert status.offline == status.standby == status.other == Capped()
    assert [b.name for b in status.bundles] == [
        "galera-bundle",
        "rabbitmq-bundle",
        "haproxy-bundle",
        "openstack-cinder-volume",
        "openstack-manila-share",
    ]
    assert all(b.total == b.healthy > 0 for b in status.bundles)
    assert status.missing_bundles == ()
    assert status.stopped_resources == Capped(("ip-192.0.2.10 Stopped",))
    assert status.failed_actions == status.failed_fencing == Capped()


def _unfence_lines(stopped, started="compute-0", tag=""):
    """Healthy cluster (three controllers, compute remote nodes) + unfence clone."""
    return [
        "Cluster Summary:",
        "* Current DC: controller-0 (version 2.1.5) - partition with quorum",
        "Node List:",
        "* Online: [ controller-0 controller-1 controller-2 ]",
        "* RemoteOnline: [ compute-0 compute-1 ]",
        "* GuestOnline: [ galera-bundle-0@controller-0 ]",
        "Full List of Resources:",
        f"* Clone Set: {UNFENCE} [compute-unfence-trigger]:",
        f"* Started: [ {started} ]",
        f"* Stopped{tag}: [ {stopped} ]",
    ]


def test_unfence_stopped_on_controllers_ignored():
    status = parse_crm_mon(_unfence_lines("controller-0 controller-1 controller-2"))
    assert status.stopped_resources == Capped()


def test_unfence_order_does_not_matter():
    lines = _unfence_lines("controller-0 controller-1 controller-2")
    # Clone list before the node list.
    reordered = lines[:2] + lines[6:] + lines[2:6]
    assert reordered.index("Node List:") > reordered.index("Full List of Resources:")
    assert parse_crm_mon(reordered).stopped_resources == Capped()


@pytest.mark.parametrize(
    "names, count",
    [
        pytest.param("compute-1", 1, id="remote-node"),
        pytest.param("controller-0 compute-1", 2, id="controller-and-remote"),
        pytest.param("galera-bundle-0@controller-0", 0, id="guest-node"),
        pytest.param("controller-0 controller-9", 2, id="unknown-node"),
        pytest.param("controller-0 bad;name", 1, id="invalid-name"),
        pytest.param("", 0, id="empty-list"),
    ],
)
def test_unfence_stopped_elsewhere_reported(names, count):
    status = parse_crm_mon(_unfence_lines(names))
    assert status.stopped_resources == Capped((f"{UNFENCE} stopped on {count} node(s)",))


@pytest.mark.parametrize(
    "extra",
    [
        pytest.param("* OFFLINE: [ controller-2 ]", id="offline"),
        pytest.param("* Standby: [ controller-2 ]", id="standby"),
        pytest.param("* Node controller-2: maintenance", id="maintenance"),
        pytest.param("* RemoteOnline: [ controller-2 ]", id="also-remote"),
        pytest.param("* GuestOnline: [ controller-2 ]", id="also-guest"),
    ],
)
def test_unfence_stopped_on_non_member_controller_reported(extra):
    lines = _unfence_lines("controller-0 controller-1 controller-2")
    lines.insert(4, extra)
    status = parse_crm_mon(lines)
    assert f"{UNFENCE} stopped on 3 node(s)" in status.stopped_resources.items


def test_unfence_disabled_still_reported():
    status = parse_crm_mon(_unfence_lines("controller-0", tag=" (disabled)"))
    assert status.stopped_resources == Capped((f"{UNFENCE} stopped (disabled) on 1 node(s)",))


def test_unfence_unhealthy_header_and_failed_instance_reported():
    lines = _unfence_lines("controller-0 controller-1 controller-2")
    lines[7] = f"* Clone Set: {UNFENCE} [compute-unfence-trigger] (unmanaged):"
    lines.insert(8, "* compute-unfence-trigger (ocf:pacemaker:Dummy): FAILED compute-1")
    status = parse_crm_mon(lines)
    assert status.stopped_resources == Capped(
        (f"{UNFENCE} unmanaged", "compute-unfence-trigger FAILED compute-1")
    )


@pytest.mark.parametrize(
    "clone", ["other-clone", "compute-unfence-trigger-clone-2", "Compute-unfence-trigger-clone"]
)
def test_other_clone_stopped_on_controllers_reported(clone):
    lines = _unfence_lines("controller-0 controller-1 controller-2")
    lines[7] = f"* Clone Set: {clone} [x]:"
    status = parse_crm_mon(lines)
    assert status.stopped_resources == Capped((f"{clone} stopped on 3 node(s)",))


def test_unfence_ignored_list_keeps_other_items_in_order():
    lines = _unfence_lines("controller-0 controller-1 controller-2")
    lines.insert(7, "* ip-192.0.2.10 (ocf:heartbeat:IPaddr2): Stopped")
    lines.append("* ip-192.0.2.11 (ocf:heartbeat:IPaddr2): Stopped")
    status = parse_crm_mon(lines)
    assert status.stopped_resources == Capped(("ip-192.0.2.10 Stopped", "ip-192.0.2.11 Stopped"))


def test_optional_bundles_never_missing_required_are():
    lines = _sections(
        "Full List of Resources:",
        "* Container bundle set: rabbitmq-bundle [img]:",
        "* rabbitmq-bundle-0 (ocf:heartbeat:rabbitmq-cluster): Started c-0",
    )
    status = parse_crm_mon(lines)
    assert status.missing_bundles == ("galera-bundle", "haproxy-bundle")


def test_optional_bundles_reported_after_required():
    lines = _sections("Full List of Resources:")
    for name in ("ovn-dbs-bundle", "x-bundle", "redis-bundle", "haproxy-bundle", "galera-bundle"):
        lines += [f"* Container bundle set: {name} [img]:", f"* {name}-0 (ocf:x:y): Started c-0"]
    lines += ["* Container bundle set: rabbitmq-bundle [img]:"]
    status = parse_crm_mon(lines)
    assert [b.name for b in status.bundles] == [
        "galera-bundle",
        "rabbitmq-bundle",
        "haproxy-bundle",
        "redis-bundle",
        "ovn-dbs-bundle",
        "x-bundle",
    ]
    assert status.missing_bundles == ()
    assert _bundle(status, "rabbitmq-bundle").total == 0


def test_lab_fixture_is_scrubbed_and_has_no_comments():
    text = (CP / LAB).read_text(encoding="utf-8")
    _assert_scrubbed(text, LAB)
    for match in re.finditer(r"ip-([0-9.]+)", text):
        assert match.group(1).startswith(("192.0.2.", "198.51.100.", "203.0.113.")), match
    assert not any(line.lstrip().startswith("#") for line in text.splitlines())


# --------------------------------------------------------------------------
# Real RHOSP 17.1.13 crm_mon output, scrubbed and approved by the operator (N-6)
# --------------------------------------------------------------------------

REAL = "crm_mon_rhosp171_real.txt"
REAL_HOST_RE = re.compile(r"overcloud-(?:controller|novacompute)-[0-9]+")
# Tokens that contain "-" and end in a digit must be one of these shapes:
# a fictional host, a bundle replica or bundle podman container, a VIP in
# 192.0.2.0/24, a scrubbed stonith device, the pacemaker version, a date.
REAL_TOKEN_RE = re.compile(
    r"overcloud-(?:controller|novacompute)-[0-9]+"
    r"|(?:galera|rabbitmq)-bundle-[0-9]+"
    r"|(?:haproxy-bundle|openstack-cinder-volume|openstack-manila-share)-podman-[0-9]+"
    r"|ip-192\.0\.2\.[0-9]{1,3}"
    r"|stonith-fence_ipmilan-0{11}[0-9]"
    r"|[0-9]+\.[0-9]+\.[0-9]+-[0-9]+\.el9_[0-9]+\.[0-9]+-[0-9a-f]+"
    r"|[0-9]{4}-[0-9]{2}-[0-9]{2}"
)


def _real_lines():
    """Fixture lines through the adapter's cleaning path (same line cap)."""
    raw = (CP / REAL).read_text(encoding="utf-8").split("\n")
    return [c for c in (clean_line(line, MAX_CP_LINE_LEN) for line in raw) if c]


def test_real_fixture_nodes():
    status = parse_crm_mon(_real_lines())
    assert status.parsed is True
    assert status.quorum is True
    assert status.dc == "overcloud-controller-0"
    assert status.maintenance_mode is False
    # RemoteOnline computes and GuestOnline bundle replicas are not members.
    assert status.online == Capped(
        ("overcloud-controller-0", "overcloud-controller-1", "overcloud-controller-2")
    )
    assert status.offline == status.standby == status.other == Capped()


def test_real_fixture_bundles():
    status = parse_crm_mon(_real_lines())
    assert [(b.name, b.healthy, b.total) for b in status.bundles] == [
        ("galera-bundle", 3, 3),
        ("rabbitmq-bundle", 3, 3),
        ("haproxy-bundle", 3, 3),
        ("openstack-cinder-volume", 1, 1),
        ("openstack-manila-share", 1, 1),
    ]
    assert sum(1 for b in status.bundles if b.healthy == b.total) == 5
    assert all(b.unhealthy == Capped() for b in status.bundles)
    assert status.bundles_omitted == status.bundles_omitted_unhealthy == 0
    # redis/ovn-dbs are absent but optional.
    assert status.missing_bundles == ()


def test_real_fixture_stopped_and_actions():
    status = parse_crm_mon(_real_lines())
    # compute-unfence-trigger-clone is Stopped only on Online controllers.
    assert status.stopped_resources == Capped(("ip-192.0.2.16 Stopped",))
    assert UNFENCE not in " ".join(_strings(status))
    assert status.failed_actions == status.failed_fencing == Capped()
    assert status.truncated is False


def test_real_fixture_is_scrubbed():
    text = (CP / REAL).read_text(encoding="utf-8")
    _assert_scrubbed(text, REAL)
    for match in re.finditer(r"(?<![0-9.])[0-9]{1,3}(?:\.[0-9]{1,3}){3}(?![0-9.])", text):
        assert match.group(0).startswith("192.0.2."), match
    assert not re.search(r"password|passwd|token|secret|transport_url", text, re.IGNORECASE)
    hosts = set(REAL_HOST_RE.findall(text))
    assert hosts == {
        "overcloud-controller-0",
        "overcloud-controller-1",
        "overcloud-controller-2",
        "overcloud-novacompute-0",
        "overcloud-novacompute-1",
    }
    for word in text.split():
        token = word.strip("[]():*,'")
        if "-" in token and token[-1:].isdigit():
            assert REAL_TOKEN_RE.fullmatch(token), token
    assert not any(line.lstrip().startswith("#") for line in text.splitlines())


# --------------------------------------------------------------------------
# Leftover pacemaker bundle replica containers (N-2)
# --------------------------------------------------------------------------

LEFTOVER = "podman_ps_rhosp171_leftover.txt"


@pytest.mark.parametrize(
    "name, expected",
    [
        ("rabbitmq-bundle-podman-1", ("rabbitmq-bundle", 1)),
        ("galera-bundle-0", ("galera-bundle", 0)),
        ("ovn-dbs-bundle-podman-2", ("ovn-dbs-bundle", 2)),
        ("haproxy-bundle-podman-999", ("haproxy-bundle", 999)),
        ("haproxy-bundle-podman-1000", None),
        ("galera-bundle-1234", None),
        ("foo-podman-1", None),
        ("openstack-cinder-volume-podman-0", None),
        ("rabbitmq-bundle-podman-x", None),
        ("rabbitmq-bundle-podman-", None),
        ("rabbitmq-bundle", None),
        ("-bundle-0", None),
        ("Rabbitmq-bundle-0", None),
        ("rabbitmq-bundle-podman-1 ", None),
        ("rabbitmq_bundle-0", None),
        ("a" * 130 + "-bundle-0", None),
        ("", None),
    ],
)
def test_bundle_replica(name, expected):
    assert cphealth.bundle_replica(name) == expected


def test_podman_leftover_states():
    status = parse_podman_ps(
        [
            "rabbitmq-bundle-podman-1|Created",
            "ovn-dbs-bundle-podman-1|Created",
            "galera-bundle-podman-2|Exited (0) 3 hours ago",
            "rabbitmq-bundle-podman-0|Up 2 days ago",
        ]
    )
    assert status.bundle_leftover == Capped(
        ("rabbitmq-bundle-podman-1", "ovn-dbs-bundle-podman-1", "galera-bundle-podman-2")
    )
    assert status.other == status.exited_nonzero == Capped()
    assert status.total == 4
    assert status.running == 1


@pytest.mark.parametrize(
    "line, field, item",
    [
        (
            "rabbitmq-bundle-podman-1|Exited (1) 3 hours ago",
            "exited_nonzero",
            "rabbitmq-bundle-podman-1",
        ),
        ("rabbitmq-bundle-podman-1|Exited (-0) 3 hours ago", None, None),
        ("rabbitmq-bundle-podman-1|Paused", "other", "rabbitmq-bundle-podman-1 Paused"),
        ("rabbitmq-bundle-podman-1|Created now", "other", "rabbitmq-bundle-podman-1 Created now"),
        ("foo-podman-1|Created", "other", "foo-podman-1 Created"),
        ("rabbitmq-bundle-podman-x|Created", "other", "rabbitmq-bundle-podman-x Created"),
        ("rabbitmq-bundle-podman-1|Up 1 day (unhealthy)", "unhealthy", "rabbitmq-bundle-podman-1"),
    ],
)
def test_podman_leftover_other_states_keep_old_path(line, field, item):
    status = parse_podman_ps([line])
    assert status.bundle_leftover == Capped()
    for name in ("exited_nonzero", "other", "unhealthy"):
        expected = Capped((item,)) if name == field else Capped()
        assert getattr(status, name) == expected, name


def test_podman_non_bundle_exited_zero_still_ignored():
    status = parse_podman_ps(["nova_db_sync|Exited (0) 3 days ago"])
    assert status.total == 1
    assert status.bundle_leftover == status.other == status.exited_nonzero == Capped()


def test_podman_leftover_capped():
    lines = [f"galera-bundle-podman-{i}|Created" for i in range(cphealth.MAX_CONTAINER_NAMES + 2)]
    status = parse_podman_ps(lines)
    assert len(status.bundle_leftover.items) == cphealth.MAX_CONTAINER_NAMES
    assert status.bundle_leftover.omitted == 2


def test_leftover_fixture():
    status = parse_podman_ps(_clean(LEFTOVER))
    assert status.bundle_leftover == Capped(("rabbitmq-bundle-podman-1",))
    assert status.other == status.exited_nonzero == status.unhealthy == Capped()
    assert status.malformed == 0


def test_leftover_fixture_is_scrubbed():
    text = (CP / LEFTOVER).read_text(encoding="utf-8")
    _assert_scrubbed(text, LEFTOVER)
    assert not re.search(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+", text)
    assert "overcloud" not in text
    assert not any(line.lstrip().startswith("#") for line in text.splitlines())


def _leftover(*names, omitted=0):
    return cphealth.ContainerStatus(total=1, bundle_leftover=Capped(tuple(names), omitted))


def _real_pcmk(**changes):
    return dataclasses.replace(parse_crm_mon(_real_lines()), **changes)


def test_leftovers_explained_none():
    assert cphealth.leftovers_explained(_leftover(), None) is True


@pytest.mark.parametrize(
    "names",
    [
        ("rabbitmq-bundle-podman-1",),
        ("rabbitmq-bundle-podman-2", "galera-bundle-podman-0", "haproxy-bundle-podman-1"),
        ("ovn-dbs-bundle-podman-1",),
        ("redis-bundle-podman-0",),
        ("rabbitmq-bundle-podman-1", "ovn-dbs-bundle-podman-1"),
    ],
)
def test_leftovers_explained_real_fixture(names):
    assert cphealth.leftovers_explained(_leftover(*names), _real_pcmk()) is True


def _unhealthy_rabbit(pcmk):
    bundles = tuple(
        dataclasses.replace(b, healthy=b.total - 1) if b.name == "rabbitmq-bundle" else b
        for b in pcmk.bundles
    )
    return dataclasses.replace(pcmk, bundles=bundles)


def _without(pcmk, name):
    return dataclasses.replace(pcmk, bundles=tuple(b for b in pcmk.bundles if b.name != name))


@pytest.mark.parametrize(
    "names, pcmk",
    [
        # Bundle not healthy in pacemaker.
        (("rabbitmq-bundle-podman-1",), lambda p: _unhealthy_rabbit(p)),
        # Replica index out of range.
        (("rabbitmq-bundle-podman-3",), lambda p: p),
        (("rabbitmq-bundle-podman-5",), lambda p: p),
        # Required bundle absent from pacemaker.
        (("galera-bundle-podman-0",), lambda p: _without(p, "galera-bundle")),
        # Unknown non-optional bundle absent from pacemaker.
        (("foo-bundle-podman-0",), lambda p: p),
        # Optional bundle absent, but bundles were left out of the view.
        (("ovn-dbs-bundle-podman-1",), lambda p: dataclasses.replace(p, bundles_omitted=1)),
        # Bundle with zero instances.
        (
            ("rabbitmq-bundle-podman-0",),
            lambda p: dataclasses.replace(
                p,
                bundles=tuple(
                    dataclasses.replace(b, total=0, healthy=0) if b.name == "rabbitmq-bundle" else b
                    for b in p.bundles
                ),
            ),
        ),
        # Pacemaker not usable.
        (("rabbitmq-bundle-podman-1",), lambda p: None),
        (("rabbitmq-bundle-podman-1",), lambda p: cphealth.PacemakerStatus(parsed=False)),
        (("rabbitmq-bundle-podman-1",), lambda p: dataclasses.replace(p, truncated=True)),
        # One good, one bad leftover.
        (("rabbitmq-bundle-podman-1", "foo-bundle-podman-0"), lambda p: p),
        # Not a bundle replica name at all.
        (("keystone",), lambda p: p),
    ],
)
def test_leftovers_not_explained(names, pcmk):
    assert cphealth.leftovers_explained(_leftover(*names), pcmk(_real_pcmk())) is False


def test_leftovers_omitted_not_explained():
    status = _leftover("rabbitmq-bundle-podman-1", omitted=1)
    assert cphealth.leftovers_explained(status, _real_pcmk()) is False
    assert cphealth.leftovers_explained(_leftover(omitted=1), _real_pcmk()) is False
