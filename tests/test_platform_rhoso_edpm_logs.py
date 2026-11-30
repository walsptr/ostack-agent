"""Tests for RhosoAdapter.fetch_logs on EDPM services (nova-compute over ssh).

No real ssh or oc: both runners are injected fakes (the oc runner fails the
test when called). Behaviour is compared with RhospAdapter.fetch_logs on a
config that holds only the EDPM nodes; fixtures are the fictional RHOSP
nova-compute logs in tests/fixtures/rhosp/logs/.
"""

import dataclasses
import datetime
import inspect
import subprocess  # nosec B404 - only for TimeoutExpired
from pathlib import Path

import pytest

from ostack_agent.config import Config, Node
from ostack_agent.normalize import format_record
from ostack_agent.platform import rhoso, rhosp
from ostack_agent.platform.base import PlatformError, RunResult
from ostack_agent.platform.rhoso import (
    EDPM_LOG_SERVICES,
    NO_EDPM_NODES,
    NOT_EDPM_NODE,
    RhosoAdapter,
)
from ostack_agent.platform.rhosp import RhospAdapter
from ostack_agent.rhoso_pods import LOG_SOURCES

LOGS = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "logs"
LOG0 = (LOGS / "nova-compute.log").read_bytes()
LOG1 = (LOGS / "nova-compute-1.log").read_bytes()
LOG_TZ = (LOGS / "nova-compute-local-tz.log").read_bytes()
SECRETS = ("FAKEtoken0000", "FAKEpass")
EVIL = "evil-INPUT-zz9"

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 1, 15, 10, 30, tzinfo=UTC)
HOUR = datetime.timedelta(hours=1)
SVC = "nova-compute"
REQ3 = "req-33333333-cccc-4ddd-8eee-000000000003"

EDPM0 = Node(name="edpm-compute-0", address="192.0.2.31", roles=("edpm",))
OCP0 = Node(name="ocp-master-0", address="192.0.2.41", roles=("controller",))
EDPM1 = Node(name="edpm-compute-1", address="edpm-compute-1.example.test", roles=("x", "edpm"))
UPPER = Node(name="edpm-upper", address="192.0.2.43", roles=("EDPM",))
BARE = Node(name="node-x", address="192.0.2.42")
CFG = Config(platform="rhoso", ssh_user="ostack-ro", nodes=(EDPM0, OCP0, EDPM1, UPPER, BARE))
EDPM_ONLY = dataclasses.replace(CFG, nodes=(EDPM0, EDPM1))


class FakeSsh:
    """Per-address RunResult (or exception); records every argv."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, argv):
        assert isinstance(argv, list)
        assert all(isinstance(a, str) for a in argv)
        self.calls.append(list(argv))
        response = self.responses[argv[-2]]
        if isinstance(response, BaseException):
            raise response
        return response


def _no_oc(argv):
    raise AssertionError("oc must not run for EDPM logs")


def ok(data):
    return RunResult(0, data, b"")


def _rhoso(responses, config=CFG, now=NOW):
    fake = FakeSsh(responses)
    return RhosoAdapter(runner=_no_oc, now=lambda: now, config=config, ssh_runner=fake), fake


def _rhosp(responses, config=EDPM_ONLY, now=NOW):
    fake = FakeSsh(responses)
    return RhospAdapter(config, runner=fake, now=lambda: now), fake


def _outcome(adapter, **kwargs):
    try:
        return adapter.fetch_logs(SVC, **kwargs)
    except PlatformError as exc:
        return (PlatformError, str(exc), exc.errors)
    except ValueError as exc:
        return (ValueError, str(exc))


# --------------------------------------------------------------------------
# Criterion 1: constants
# --------------------------------------------------------------------------


def test_edpm_log_services_constant():
    assert EDPM_LOG_SERVICES == ("nova-compute",)
    assert NO_EDPM_NODES == "no EDPM nodes configured (role 'edpm')"


def test_edpm_log_services_in_wrapper_and_not_pods():
    for service in EDPM_LOG_SERVICES:
        assert service in rhosp.SERVICES  # the wrapper serves it
        assert service not in LOG_SOURCES


# --------------------------------------------------------------------------
# Criteria 2 and 3: node selection and exact argv
# --------------------------------------------------------------------------


def _argv(node, remote):
    return rhosp.ssh_argv(node, "ostack-ro", remote)


def test_all_edpm_nodes_in_config_order_exact_argv():
    a, fake = _rhoso({EDPM0.address: ok(LOG0), EDPM1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR)
    remote = rhosp.tail_command(SVC)
    assert fake.calls == [_argv(EDPM0, remote), _argv(EDPM1, remote)]
    assert {r.node for r in result.records} == {EDPM0.name, EDPM1.name}
    assert all(r.service == SVC for r in result.records)


def test_req_id_uses_grep_req_exact_argv():
    a, fake = _rhoso({EDPM0.address: ok(LOG0), EDPM1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR, req_id=REQ3)
    remote = rhosp.grep_req_command(SVC, REQ3)
    assert fake.calls == [_argv(EDPM0, remote), _argv(EDPM1, remote)]
    assert result.records
    assert all(REQ3 in r.message for r in result.records if r.timestamp is not None)


@pytest.mark.parametrize("node", [EDPM0, EDPM1])
def test_single_edpm_node(node):
    a, fake = _rhoso({node.address: ok(LOG0)})
    result = a.fetch_logs(SVC, since=HOUR, node=node.name)
    assert fake.calls == [_argv(node, rhosp.tail_command(SVC))]
    assert {r.node for r in result.records} == {node.name}


@pytest.mark.parametrize(
    "node, message",
    [
        (OCP0.name, NOT_EDPM_NODE),
        (BARE.name, NOT_EDPM_NODE),
        (UPPER.name, NOT_EDPM_NODE),  # role match is case-sensitive
        (EVIL, "unknown node (not listed in config nodes)"),
        ("", "unknown node (not listed in config nodes)"),
    ],
)
def test_non_edpm_or_unknown_node_refused_before_ssh(node, message):
    a, fake = _rhoso({})
    with pytest.raises(PlatformError) as info:
        a.fetch_logs(SVC, since=HOUR, node=node)
    assert str(info.value) == message
    assert info.value.errors == ()
    assert fake.calls == []
    assert EVIL not in str(info.value)
    if node:
        assert node not in str(info.value)


@pytest.mark.parametrize(
    "config",
    [
        None,
        Config(platform="rhoso"),
        dataclasses.replace(CFG, nodes=(OCP0, UPPER, BARE)),
    ],
)
@pytest.mark.parametrize("node", [None, EDPM0.name])
def test_no_edpm_nodes_refused_before_ssh(config, node):
    a, fake = _rhoso({}, config=config)
    with pytest.raises(PlatformError) as info:
        a.fetch_logs(SVC, since=HOUR, node=node)
    if node is not None and config is not None and config.nodes:
        assert str(info.value) == "unknown node (not listed in config nodes)"
    else:
        assert str(info.value) == NO_EDPM_NODES
    assert fake.calls == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"req_id": "req-*"},
        {"req_id": EVIL},
        {"since": datetime.timedelta(0)},
        {"since": datetime.timedelta(days=31)},
        {"since": 3600},
        {"node": 1},
    ],
)
def test_invalid_input_rejected_before_ssh(kwargs):
    a, fake = _rhoso({})
    args = {"since": HOUR, **kwargs}
    with pytest.raises(ValueError) as info:
        a.fetch_logs(SVC, **args)
    assert fake.calls == []
    assert EVIL not in str(info.value)


# --------------------------------------------------------------------------
# Criterion 3: same behaviour as RhospAdapter on the EDPM nodes
# --------------------------------------------------------------------------


SCENARIOS = {
    "both ok": {EDPM0.address: ok(LOG0), EDPM1.address: ok(LOG1)},
    "one skipped": {EDPM0.address: ok(LOG0), EDPM1.address: RunResult(1, b"", b"")},
    "all skipped": {EDPM0.address: RunResult(1, b"", b""), EDPM1.address: RunResult(1, b"", b"")},
    "rejected": {EDPM0.address: ok(LOG0), EDPM1.address: RunResult(2, b"", b"x")},
    "ssh 255": {
        EDPM0.address: RunResult(255, b"", b"Permission denied password=FAKEpass1"),
        EDPM1.address: ok(LOG1),
    },
    "timeout": {
        EDPM0.address: subprocess.TimeoutExpired(["ssh"], 60),
        EDPM1.address: ok(LOG1),
    },
    "all failed": {
        EDPM0.address: RunResult(255, b"", b"ssh: connect refused"),
        EDPM1.address: RunResult(2, b"", b""),
    },
    "all failed timeout": {
        EDPM0.address: subprocess.TimeoutExpired(["ssh"], 60),
        EDPM1.address: OSError("no ssh"),
    },
}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
@pytest.mark.parametrize(
    "kwargs",
    [
        {"since": HOUR},
        {"since": datetime.timedelta(seconds=5)},
        {"since": HOUR, "req_id": REQ3},
        {"since": HOUR, "node": EDPM1.name},
    ],
)
def test_same_as_rhosp_on_edpm_nodes(name, kwargs):
    responses = SCENARIOS[name]
    a, rhoso_fake = _rhoso(responses)
    b, rhosp_fake = _rhosp(responses)
    got = _outcome(a, **kwargs)
    assert got == _outcome(b, **kwargs)
    assert rhoso_fake.calls == rhosp_fake.calls
    text = repr(got)
    for secret in SECRETS:
        assert secret not in text


def test_all_nodes_failed_message():
    a, _ = _rhoso(SCENARIOS["all failed"])
    with pytest.raises(PlatformError) as info:
        a.fetch_logs(SVC, since=HOUR)
    assert str(info.value).startswith("all nodes failed: edpm-compute-0: ")
    assert [e.node for e in info.value.errors] == [EDPM0.name, EDPM1.name]
    assert info.value.errors[1].message == "request rejected by node wrapper"


def test_skip_and_failure_reported_per_node():
    a, _ = _rhoso({EDPM0.address: RunResult(1, b"", b""), EDPM1.address: RunResult(2, b"", b"")})
    result = a.fetch_logs(SVC, since=HOUR)
    assert result.records == ()
    assert result.skipped == (EDPM0.name,)
    assert [(e.node, e.message) for e in result.errors] == [
        (EDPM1.name, "request rejected by node wrapper")
    ]


def test_records_normalized_and_redacted():
    a, _ = _rhoso({EDPM0.address: ok(LOG0), EDPM1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR)
    lines = [format_record(r) for r in result.records]
    assert lines
    for line in lines:
        for secret in SECRETS:
            assert secret not in line
    stamped = [r.timestamp for r in result.records if r.timestamp is not None]
    assert stamped == sorted(stamped)


def test_node_log_timezone_applied():
    node = dataclasses.replace(EDPM0, log_timezone="+07:00")
    config = dataclasses.replace(CFG, nodes=(node, OCP0))
    now = datetime.datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
    a, _ = _rhoso({node.address: ok(LOG_TZ)}, config=config, now=now)
    result = a.fetch_logs(SVC, since=HOUR)
    assert [format_record(r).split(" | ")[0] for r in result.records] == [
        "2026-11-29T02:44:05.325Z"
    ]


def test_default_ssh_runner_is_rhosp_run_ssh():
    default = inspect.signature(RhosoAdapter).parameters["ssh_runner"].default
    assert default is rhosp.run_ssh


# --------------------------------------------------------------------------
# Criterion 4: pod services unchanged (no ssh)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("service", sorted(LOG_SOURCES))
def test_pod_service_with_node_still_rejected_without_ssh(service):
    fake = FakeSsh({})
    a = RhosoAdapter(runner=_no_oc, now=lambda: NOW, config=CFG, ssh_runner=fake)
    with pytest.raises(ValueError) as info:
        a.fetch_logs(service, since=HOUR, node=EDPM0.name)
    assert str(info.value) == rhoso.NODE_NOT_SUPPORTED
    assert fake.calls == []
