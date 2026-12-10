"""Node wrapper: libvirt, ovn-controller and ovn-metadata-agent logs (M5.4 item 4c).

The wrapper is run directly with bash on a temporary copy whose LOG_ROOT
constant points at a probe directory, like tests/test_node_wrapper.py.
"""

import shutil
from pathlib import Path

import pytest

from ostack_agent.platform import rhosp
from tests.test_node_wrapper import (
    LOG_ROOT_LINE,
    REQ_1,
    REQ_3,
    SCRIPT,
    _install_doc_log_paths,
    _script_log_paths,
    assert_rejected,
    run,
)

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "tests" / "fixtures" / "rhosp" / "logs"

# Explicit table (not generated from the script): service -> path relative
# to /var/log/containers.
NEW_PATHS = {
    "libvirt": "libvirt/virtqemud.log",
    "ovn-controller": "openvswitch/ovn-controller.log",
    "ovn-metadata-agent": "neutron/ovn-metadata-agent.log",
}
ALL_PATHS = {
    "nova-api": "nova/nova-api.log",
    "nova-compute": "nova/nova-compute.log",
    "nova-conductor": "nova/nova-conductor.log",
    "nova-scheduler": "nova/nova-scheduler.log",
    "placement-api": "placement/placement.log",
    "neutron-server": "neutron/server.log",
    "keystone": "keystone/keystone.log",
    "glance-api": "glance/api.log",
    "cinder-api": "cinder/cinder-api.log",
    "cinder-scheduler": "cinder/scheduler.log",
    "cinder-volume": "cinder/volume.log",
    **NEW_PATHS,
}
FIXTURES = {
    "libvirt": LOGS / "libvirt.log",
    "ovn-controller": LOGS / "ovn-controller.log",
    "ovn-metadata-agent": LOGS / "ovn-metadata-agent.log",
}
NOT_AVAILABLE = "ostack-node-wrapper: log not available"


@pytest.fixture
def probe(tmp_path):
    root = tmp_path / "logs"
    root.mkdir()
    return root


@pytest.fixture
def script(tmp_path, probe):
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count(LOG_ROOT_LINE) == 1
    copy = tmp_path / "ostack-node-wrapper.sh"
    copy.write_text(text.replace(LOG_ROOT_LINE, f"readonly LOG_ROOT='{probe}'"), "utf-8")
    copy.chmod(0o755)
    return copy


def _install(probe: Path, service: str, relative: str = "") -> Path:
    path = probe / (relative or NEW_PATHS[service])
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURES[service], path)
    return path


def _assert_not_available(result, probe: Path) -> None:
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.strip() == NOT_AVAILABLE
    assert str(probe) not in result.stderr


def test_path_table_is_exact():
    assert _script_log_paths() == ALL_PATHS
    assert _install_doc_log_paths() == ALL_PATHS
    assert tuple(ALL_PATHS) == rhosp.SERVICES


def test_list_services_has_fourteen_names_in_rhosp_order(script):
    result = run(script, "list-services")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == list(rhosp.SERVICES)
    assert len(result.stdout.splitlines()) == 14


def test_version_unchanged(script):
    result = run(script, "version")
    assert result.stdout == "ostack-node-wrapper 2\n"


@pytest.mark.parametrize("service", sorted(NEW_PATHS))
def test_tail_reads_only_table_path(script, probe, service):
    path = _install(probe, service)
    # Decoys at other plausible paths must never be read.
    for decoy in ("libvirt/libvirtd.log", "openvswitch/ovs-vswitchd.log", "neutron/server.log"):
        other = probe / decoy
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("DECOY-LINE\n", "utf-8")
    result = run(script, f"tail {service} 3")
    assert result.returncode == 0, result.stderr
    expected = path.read_text(encoding="utf-8").splitlines(keepends=True)[-3:]
    assert result.stdout == "".join(expected)
    assert "DECOY" not in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize("service", sorted(NEW_PATHS))
def test_missing_log_not_available(script, probe, service):
    _assert_not_available(run(script, f"tail {service}"), probe)
    _assert_not_available(run(script, f"grep-req {service} {REQ_1}"), probe)


@pytest.mark.parametrize("service", sorted(NEW_PATHS))
def test_symlinked_log_refused(script, probe, tmp_path, service):
    secret = tmp_path / "secret.txt"
    secret.write_text("not-a-log\n", "utf-8")
    link = probe / NEW_PATHS[service]
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(secret)
    for command in (f"tail {service}", f"grep-req {service} {REQ_1}"):
        result = run(script, command)
        _assert_not_available(result, probe)
        assert "not-a-log" not in result.stderr
        assert NEW_PATHS[service] not in result.stderr


@pytest.mark.parametrize("service", sorted(NEW_PATHS))
def test_directory_instead_of_log_refused(script, probe, service):
    (probe / NEW_PATHS[service]).mkdir(parents=True)
    _assert_not_available(run(script, f"tail {service}"), probe)


@pytest.mark.parametrize("service", sorted(NEW_PATHS))
def test_grep_req_allowed_and_empty(script, probe, service):
    # The protocol is uniform: grep-req is served (the client refuses it).
    _install(probe, service)
    result = run(script, f"grep-req {service} {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


def test_grep_req_metadata_agent_returns_matching_lines(script, probe):
    # ovn-metadata-agent logs through oslo.log: its lines carry request ids.
    path = _install(probe, "ovn-metadata-agent")
    result = run(script, f"grep-req ovn-metadata-agent {REQ_3}")
    assert result.returncode == 0, result.stderr
    expected = [line for line in path.read_text("utf-8").splitlines(True) if REQ_3 in line]
    assert len(expected) == 3
    assert result.stdout == "".join(expected)
    assert result.stderr == ""


@pytest.mark.parametrize("service", sorted(NEW_PATHS))
def test_grep_req_symlinked_rotated_file_ignored(script, probe, tmp_path, service):
    path = _install(probe, service)
    path.write_text(f"current {REQ_1}\n", "utf-8")
    secret = tmp_path / "secret.txt"
    secret.write_text(f"SECRET {REQ_1}\n", "utf-8")
    (path.parent / (path.name + ".1")).symlink_to(secret)
    result = run(script, f"grep-req {service} {REQ_1}")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"current {REQ_1}\n"


@pytest.mark.parametrize(
    "name",
    [
        "libvirt/..",
        "../libvirt",
        "LIBVIRT",
        "Libvirt",
        "libvirt.log",
        "libvirtd",
        "ovn",
        "qemu",
        "virtqemud",
        "virtqemud.log",
        "ovn_controller",
        "ovn-controller.log",
        "OVN-controller",
        "ovn-metadata",
        "openvswitch",
        "metadata-agent",
    ],
)
def test_name_variants_rejected(script, probe, name):
    for service in NEW_PATHS:
        _install(probe, service)
    for command in (f"tail {name}", f"grep-req {name} {REQ_1}"):
        result = run(script, command)
        assert result.returncode == 2, (command, result.stderr)
        assert_rejected(result, command)
        assert name not in result.stderr
