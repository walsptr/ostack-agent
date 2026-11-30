"""Tests for RhosoAdapter.node_check (EDPM nodes over the RHOSP ssh transport).

No real ssh or oc: both runners are injected fakes. Every behaviour is
compared with RhospAdapter.node_check on the same config and output.
"""

import ast
import inspect
import subprocess  # nosec B404 - only for TimeoutExpired / patching run
from pathlib import Path

import pytest

from ostack_agent.config import Config, Node
from ostack_agent.platform import rhoso, rhosp
from ostack_agent.platform.base import CheckResult, PlatformError, RunResult
from ostack_agent.platform.rhoso import EDPM_ROLE, NOT_EDPM_NODE, RhosoAdapter
from ostack_agent.platform.rhosp import NODE_CHECKS, RhospAdapter

CHECKS = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "checks"
EVIL = "evil-INPUT-zz9"

EDPM0 = Node(name="edpm-compute-0", address="192.0.2.31", roles=("edpm",))
EDPM1 = Node(name="edpm-compute-1", address="edpm-compute-1.example.test", roles=("x", "edpm"))
OCP0 = Node(name="ocp-master-0", address="192.0.2.41", roles=("controller",))
BARE = Node(name="node-x", address="192.0.2.42")
CFG = Config(platform="rhoso", ssh_user="ostack-ro", nodes=(EDPM0, EDPM1, OCP0, BARE))


class FakeSsh:
    """Returns one fixed RunResult (or raises one exception); records argv."""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, argv):
        assert isinstance(argv, list)
        assert all(isinstance(a, str) for a in argv)
        self.calls.append(argv)
        if isinstance(self.response, BaseException):
            raise self.response
        if self.response is None:
            name = argv[-1].split(" ")[1]
            return RunResult(0, (CHECKS / f"{name}.txt").read_bytes(), b"")
        return self.response


def _no_oc(argv):
    raise AssertionError("oc must not run for node checks")


def _rhoso(fake, config=CFG):
    return RhosoAdapter(runner=_no_oc, config=config, ssh_runner=fake)


def _outcome(adapter, node, check):
    try:
        return adapter.node_check(node, check)
    except (PlatformError, ValueError) as exc:
        return (type(exc), str(exc))


def test_edpm_role_constant():
    assert EDPM_ROLE == "edpm"
    assert NOT_EDPM_NODE == "node is not an EDPM node (role 'edpm') for rhoso"


def test_default_ssh_runner_is_rhosp_run_ssh():
    default = inspect.signature(RhosoAdapter).parameters["ssh_runner"].default
    assert default is rhosp.run_ssh


@pytest.mark.parametrize("node", [EDPM0, EDPM1])
@pytest.mark.parametrize("check", NODE_CHECKS)
def test_node_check_runs_once_and_matches_rhosp(node, check):
    fake = FakeSsh(None)
    result = _rhoso(fake).node_check(node.name, check)
    assert isinstance(result, CheckResult)
    assert (result.node, result.check) == (node.name, check)
    assert result.lines
    assert len(fake.calls) == 1
    argv = fake.calls[0]
    assert argv[-3:] == ["--", node.address, f"check {check}"]
    for opt in ("BatchMode=yes", "StrictHostKeyChecking=yes"):
        assert opt in argv

    rhosp_fake = FakeSsh(None)
    expected = RhospAdapter(CFG, runner=rhosp_fake).node_check(node.name, check)
    assert rhosp_fake.calls == fake.calls  # identical argv for the same node
    assert result == expected


@pytest.mark.parametrize(
    "response",
    [
        RunResult(0, b"", b""),
        RunResult(0, b"a\x0bpassword=FAKEpass123 tail\n\x1b[31mred\x1b[0m\n", b""),
        RunResult(0, b"x" * 5000 + b"\n", b""),
        RunResult(0, "".join(f"line {i}\n" for i in range(1000)).encode(), b""),
        RunResult(0, (b"y" * 99 + b"\n") * 2000, b""),
        RunResult(1, b"partial password=FAKEpass123\n", b""),
        RunResult(2, b"", b"rejected"),
        RunResult(3, b"", b""),
        RunResult(255, b"", b"Permission denied password=FAKEpass123\n" + b"z" * 9000),
        subprocess.TimeoutExpired(["ssh"], 60),
        FileNotFoundError("ssh"),
        PermissionError("ssh"),
        OSError("boom"),
    ],
)
def test_output_caps_redaction_and_errors_identical_to_rhosp(response):
    got = _outcome(_rhoso(FakeSsh(response)), EDPM0.name, "df")
    expected = _outcome(RhospAdapter(CFG, runner=FakeSsh(response)), EDPM0.name, "df")
    assert got == expected
    assert "FAKEpass123" not in repr(got)
    if isinstance(got, CheckResult):
        assert len(got.lines) <= rhosp.MAX_CHECK_LINES
        assert all(len(line) <= rhosp.MAX_CHECK_LINE_LEN for line in got.lines)


@pytest.mark.parametrize("node", [OCP0, BARE])
@pytest.mark.parametrize("check", NODE_CHECKS)
def test_non_edpm_node_refused_before_ssh(node, check):
    fake = FakeSsh(None)
    with pytest.raises(PlatformError) as info:
        _rhoso(fake).node_check(node.name, check)
    assert str(info.value) == NOT_EDPM_NODE
    assert node.name not in str(info.value)
    assert fake.calls == []


@pytest.mark.parametrize("node", ["compute-9", EVIL, "-oProxyCommand=x", ""])
def test_unknown_node_not_echoed(node):
    fake = FakeSsh(None)
    with pytest.raises(PlatformError) as info:
        _rhoso(fake).node_check(node, "df")
    assert "unknown node" in str(info.value)
    if node:
        assert node not in str(info.value)
    assert fake.calls == []


@pytest.mark.parametrize("config", [None, Config(platform="rhoso")])
def test_no_nodes(config):
    fake = FakeSsh(None)
    with pytest.raises(PlatformError) as info:
        _rhoso(fake, config).node_check(EDPM0.name, "df")
    assert "no nodes configured" in str(info.value)
    assert fake.calls == []


@pytest.mark.parametrize("check", ["Uptime", "df -h", "../x", "-x", "", "cp pacemaker", EVIL, None])
def test_check_validated_before_runner(check):
    fake = FakeSsh(None)
    with pytest.raises(ValueError) as info:
        _rhoso(fake).node_check(EDPM0.name, check)
    assert EVIL not in str(info.value)
    assert fake.calls == []


@pytest.mark.parametrize("node", [None, 1, [EDPM0.name]])
def test_non_str_node(node):
    fake = FakeSsh(None)
    with pytest.raises(ValueError):
        _rhoso(fake).node_check(node, "df")
    assert fake.calls == []


def test_no_subprocess_outside_injected_runners(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("subprocess must not run")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    fake = FakeSsh(None)
    for check in NODE_CHECKS:
        _rhoso(fake).node_check(EDPM0.name, check)
    assert [argv[-1] for argv in fake.calls] == [f"check {c}" for c in NODE_CHECKS]


def test_no_exec_rsh_or_debug_path_in_rhoso_module():
    tree = ast.parse(inspect.getsource(rhoso))
    words = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            words.update(node.value.split())
    for forbidden in ("exec", "rsh", "debug", "attach", "cp", "port-forward", "proxy"):
        assert forbidden not in words, forbidden


def test_node_check_uses_shared_rhosp_helpers_only():
    source = inspect.getsource(RhosoAdapter.node_check)
    for helper in ("rhosp.check_command", "rhosp.ssh_argv", "rhosp.check_lines"):
        assert helper in source
    assert '"ssh"' not in inspect.getsource(rhoso)  # no duplicate ssh argv builder
