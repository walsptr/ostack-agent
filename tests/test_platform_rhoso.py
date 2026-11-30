"""Tests for platform/rhoso.py (CR status over a guarded oc) with a fake runner.

No real oc or cluster: the runner is injected and returns fictional fixture
bytes from tests/fixtures/rhoso/.
"""

import ast
import datetime
import inspect
import subprocess  # nosec B404 - only to fake TimeoutExpired / patch run
from pathlib import Path
from typing import List

import pytest
import yaml

from ostack_agent import rhoso_status
from ostack_agent.normalize import MAX_SINCE
from ostack_agent.platform import base, rhoso, rhosp
from ostack_agent.platform.base import PlatformError, RunResult
from ostack_agent.platform.rhoso import (
    CR_KINDS,
    MAX_LOG_TAIL,
    NAMESPACE,
    OC_TIMEOUT,
    RhosoAdapter,
    RhosoStatusResult,
    oc_get_argv,
    oc_logs_argv,
    oc_pods_argv,
    run_oc,
)
from ostack_agent.readonly import ReadOnlyViolation, check_oc_argv
from ostack_agent.rhoso_pods import LOG_SOURCES
from ostack_agent.rhoso_status import CONTROLPLANE_KIND, NODESET_KIND, verdict

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "rhoso"
MANIFEST = ROOT / "rhoso-rbac.example.yaml"
CP_JSON = (FIXTURES / "controlplane_ready.json").read_bytes()
NS_JSON = (FIXTURES / "nodesets_mixed.json").read_bytes()

EXPECTED_ARGV = {
    kind: ["oc", "get", kind, "--namespace=openstack", "-o", "json"] for kind in CR_KINDS
}
SECRET_STDERR = (
    b"error: token=abc rejected\nAuthorization: Bearer xyzsecret\n"
    b"password=hunter2 Forbidden\x1b[31m"
)


class FakeOc:
    """Records argv; answers per kind with a RunResult or raises an exception."""

    def __init__(self, answers):  # type: ignore[no-untyped-def]
        self.answers = answers
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        self.calls.append(list(argv))
        answer = self.answers[argv[2]]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def ok(stdout: bytes) -> RunResult:
    return RunResult(0, stdout, b"")


def both_ok() -> FakeOc:
    return FakeOc({CONTROLPLANE_KIND: ok(CP_JSON), NODESET_KIND: ok(NS_JSON)})


# --------------------------------------------------------------------------
# constants and argv
# --------------------------------------------------------------------------


def test_namespace_matches_rbac_manifest() -> None:
    namespaces = {
        doc["metadata"]["namespace"]
        for doc in yaml.safe_load_all(MANIFEST.read_text())
        if doc and "namespace" in doc.get("metadata", {})
    }
    assert namespaces == {NAMESPACE}
    assert NAMESPACE == "openstack"


def test_cr_kinds_come_from_parser() -> None:
    assert CR_KINDS == (rhoso_status.CONTROLPLANE_KIND, rhoso_status.NODESET_KIND)
    assert set(CR_KINDS) == set(rhoso_status.KINDS)


@pytest.mark.parametrize("kind", CR_KINDS)
def test_oc_get_argv_is_fixed_and_guarded(kind: str) -> None:
    argv = oc_get_argv(kind)
    assert argv == EXPECTED_ARGV[kind]
    check_oc_argv(argv[1:], namespace=NAMESPACE)


@pytest.mark.parametrize(
    "kind", ["secrets", "pods", "hunter2", "OpenStackControlPlane", "", None, 1]
)
def test_oc_get_argv_rejects_other_kinds_without_echo(kind) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError) as exc:
        oc_get_argv(kind)
    assert "hunter2" not in str(exc.value)
    assert "secrets" not in str(exc.value)


# --------------------------------------------------------------------------
# log argv builders (not run in this task)
# --------------------------------------------------------------------------

HOUR = datetime.timedelta(hours=1)
ALL_CONTAINERS = sorted({c for src in LOG_SOURCES.values() for c in src.containers})


@pytest.mark.parametrize("service", sorted(LOG_SOURCES))
def test_oc_pods_argv_is_fixed_and_guarded(service: str) -> None:
    argv = oc_pods_argv(service)
    assert argv == [
        "oc",
        "get",
        "pods",
        "--namespace=openstack",
        f"--selector={LOG_SOURCES[service].selector}",
        "-o",
        "json",
    ]
    check_oc_argv(argv[1:], namespace=NAMESPACE)


@pytest.mark.parametrize(
    "service", ["nova-compute", "hunter2", "Keystone", "keystone,x", "", None, 1]
)
def test_oc_pods_argv_rejects_unknown_service_without_echo(service) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError) as exc:
        oc_pods_argv(service)
    assert "hunter2" not in str(exc.value)
    assert "keystone,x" not in str(exc.value)


def test_oc_logs_argv_shape_is_locked() -> None:
    argv = oc_logs_argv("nova-api-0", "nova-api-log", HOUR)
    assert argv == [
        "oc",
        "logs",
        "nova-api-0",
        "--namespace=openstack",
        "--container=nova-api-log",
        "--since=3600s",
        f"--tail={MAX_LOG_TAIL}",
    ]
    assert MAX_LOG_TAIL == 2000


@pytest.mark.parametrize("container", ALL_CONTAINERS)
def test_oc_logs_argv_guarded_for_every_container(container: str) -> None:
    argv = oc_logs_argv("pod-0.x", container, HOUR)
    check_oc_argv(argv[1:], namespace=NAMESPACE)


@pytest.mark.parametrize(
    ("since", "seconds"),
    [
        (datetime.timedelta(seconds=1), 1),
        (datetime.timedelta(microseconds=1), 1),
        (datetime.timedelta(seconds=90, microseconds=500000), 91),
        (datetime.timedelta(days=2, minutes=1), 2 * 86400 + 60),
        (MAX_SINCE, int(MAX_SINCE.total_seconds())),
    ],
)
def test_oc_logs_argv_since_rounded_up_to_seconds(since: datetime.timedelta, seconds: int) -> None:
    argv = oc_logs_argv("nova-api-0", "nova-api-log", since)
    assert argv[5] == f"--since={seconds}s"


@pytest.mark.parametrize(
    "pod",
    [
        "-x",
        "pod/../x",
        "pod/x",
        "nova api-0",
        "nova=api",
        "Nova-api-0",
        "nova-api-0\n",
        "x" * 254,
        "",
        "hunter2 --all-namespaces",
        None,
        1,
    ],
)
def test_oc_logs_argv_rejects_bad_pod_without_echo(pod) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError) as exc:
        oc_logs_argv(pod, "nova-api-log", HOUR)
    assert "hunter2" not in str(exc.value)


@pytest.mark.parametrize(
    "container", ["hunter2", "nova-compute", "Nova-api-log", "nova-api-log ", "", None, 1]
)
def test_oc_logs_argv_rejects_container_outside_table(container) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError) as exc:
        oc_logs_argv("nova-api-0", container, HOUR)
    assert "hunter2" not in str(exc.value)


@pytest.mark.parametrize(
    "since",
    [
        datetime.timedelta(0),
        datetime.timedelta(seconds=-1),
        datetime.timedelta(microseconds=-1),
        MAX_SINCE + datetime.timedelta(microseconds=1),
        datetime.timedelta(days=31),
        3600,
        "1h",
        None,
    ],
)
def test_oc_logs_argv_rejects_bad_since(since) -> None:  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError):
        oc_logs_argv("nova-api-0", "nova-api-log", since)


def test_log_argv_builders_never_run_oc(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):  # type: ignore[no-untyped-def]
        raise AssertionError("must not run")

    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(subprocess, "Popen", boom)
    oc_pods_argv("keystone")
    oc_logs_argv("keystone-0", "keystone-api", HOUR)


# --------------------------------------------------------------------------
# cr_status
# --------------------------------------------------------------------------


def test_cr_status_parses_both_kinds() -> None:
    fake = both_ok()
    result = RhosoAdapter(runner=fake).cr_status()
    assert isinstance(result, RhosoStatusResult)
    assert result.errors == ()
    assert result.controlplane is not None and result.controlplane.parsed
    assert result.nodesets is not None and result.nodesets.parsed
    assert verdict(result.controlplane) == "OK"
    assert verdict(result.nodesets) == "DEGRADED"
    assert fake.calls == [EXPECTED_ARGV[CONTROLPLANE_KIND], EXPECTED_ARGV[NODESET_KIND]]


def test_recorded_argv_never_contains_dangerous_tokens() -> None:
    fake = both_ok()
    RhosoAdapter(runner=fake).cr_status()
    forbidden = {"exec", "rsh", "secret", "secrets", "-A", "--all-namespaces"}
    for argv in fake.calls:
        assert not forbidden & set(argv)
        assert not any(a.startswith(("--kubeconfig", "--token", "--context")) for a in argv)


def test_result_is_frozen() -> None:
    result = RhosoAdapter(runner=both_ok()).cr_status()
    with pytest.raises(AttributeError):
        result.errors = ()  # type: ignore[misc]


def test_one_kind_failing_keeps_the_other() -> None:
    fake = FakeOc({CONTROLPLANE_KIND: RunResult(1, b"", b"forbidden"), NODESET_KIND: ok(NS_JSON)})
    result = RhosoAdapter(runner=fake).cr_status()
    assert result.controlplane is None
    assert result.nodesets is not None and verdict(result.nodesets) == "DEGRADED"
    assert len(result.errors) == 1
    err = result.errors[0]
    assert err.node == CONTROLPLANE_KIND
    assert err.message == "oc failed (exit 1): forbidden"
    assert f"{err.node}: {err.message}" == "openstackcontrolplane: oc failed (exit 1): forbidden"


def test_stderr_secrets_are_redacted_and_short() -> None:
    fake = FakeOc(
        {CONTROLPLANE_KIND: ok(CP_JSON), NODESET_KIND: RunResult(1, b"", SECRET_STDERR * 200)}
    )
    result = RhosoAdapter(runner=fake).cr_status()
    assert len(result.errors) == 1
    message = result.errors[0].message
    assert message.startswith("oc failed (exit 1): ")
    assert len(message) <= rhoso.MAX_ERROR_LEN
    for raw in ("abc", "xyzsecret", "hunter2", "\x1b", "\n"):
        assert raw not in message


def test_stderr_is_capped_before_cleaning(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def spy(text: str, limit: int) -> str:
        seen.append(text)
        return "x"

    monkeypatch.setattr(rhoso, "clean_line", spy)
    fake = FakeOc({CONTROLPLANE_KIND: ok(CP_JSON), NODESET_KIND: RunResult(2, b"", b"e" * 100000)})
    RhosoAdapter(runner=fake).cr_status()
    assert len(seen[0]) == rhoso.MAX_STDERR_BYTES


def test_exit_without_stderr() -> None:
    fake = FakeOc({CONTROLPLANE_KIND: RunResult(3, b"", b""), NODESET_KIND: ok(NS_JSON)})
    result = RhosoAdapter(runner=fake).cr_status()
    assert result.errors[0].message == "oc failed (exit 3)"


def test_both_failing_raises_platform_error_with_errors() -> None:
    fake = FakeOc(
        {CONTROLPLANE_KIND: RunResult(1, b"", SECRET_STDERR), NODESET_KIND: FileNotFoundError()}
    )
    with pytest.raises(PlatformError) as exc:
        RhosoAdapter(runner=fake).cr_status()
    errors = exc.value.errors
    assert [e.node for e in errors] == [CONTROLPLANE_KIND, NODESET_KIND]
    assert errors[1].message == "oc client not found"
    assert "abc" not in str(exc.value) and "abc" not in errors[0].message


@pytest.mark.parametrize(
    "exc, message",
    [
        (TimeoutError(), f"oc timed out after {OC_TIMEOUT}s"),
        (FileNotFoundError(), "oc client not found"),
        (PermissionError(), "oc could not be started"),
    ],
)
def test_runner_exceptions_become_short_errors(exc, message) -> None:  # type: ignore[no-untyped-def]
    fake = FakeOc({CONTROLPLANE_KIND: exc, NODESET_KIND: ok(NS_JSON)})
    result = RhosoAdapter(runner=fake).cr_status()
    assert result.errors[0].message == message


def test_output_too_large_is_not_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rhoso, "MAX_INPUT_CHARS", len(CP_JSON) - 1)
    parsed = []
    real_parse = rhoso.parse_cr_status

    def spy(text: str, kind: str):  # type: ignore[no-untyped-def]
        parsed.append(kind)
        return real_parse(text, kind)

    monkeypatch.setattr(rhoso, "parse_cr_status", spy)
    fake = FakeOc({CONTROLPLANE_KIND: ok(CP_JSON), NODESET_KIND: ok(b"{}")})
    result = RhosoAdapter(runner=fake).cr_status()
    assert parsed == [NODESET_KIND]
    assert result.controlplane is None
    assert result.errors[0].node == CONTROLPLANE_KIND
    assert result.errors[0].message == "output too large"


def test_output_cap_uses_parser_limit() -> None:
    assert rhoso.MAX_INPUT_CHARS == rhoso_status.MAX_INPUT_CHARS


def test_invalid_utf8_is_replaced_not_raised() -> None:
    fake = FakeOc({CONTROLPLANE_KIND: ok(b"\xff\xfe{"), NODESET_KIND: ok(NS_JSON)})
    result = RhosoAdapter(runner=fake).cr_status()
    assert result.controlplane is not None and not result.controlplane.parsed
    assert verdict(result.controlplane) == "UNKNOWN"


def test_guard_runs_before_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rhoso, "CR_KINDS", ("secrets",))
    fake = FakeOc({})
    with pytest.raises(ReadOnlyViolation):
        RhosoAdapter(runner=fake).cr_status()
    assert fake.calls == []


def test_guard_rejects_other_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    def other_ns(kind: str) -> List[str]:
        return ["oc", "get", kind, "--namespace=kube-system", "-o", "json"]

    monkeypatch.setattr(rhoso, "oc_get_argv", other_ns)
    fake = FakeOc({})
    with pytest.raises(ReadOnlyViolation):
        RhosoAdapter(runner=fake).cr_status()
    assert fake.calls == []


# --------------------------------------------------------------------------
# run_oc (default runner)
# --------------------------------------------------------------------------


class FakeProc:
    returncode = 0
    stdout = b"{}"
    stderr = b""


def test_run_oc_uses_argv_list_without_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        captured["argv"] = argv
        captured.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(subprocess, "run", fake_run)
    argv = oc_get_argv(CONTROLPLANE_KIND)
    assert run_oc(argv) == RunResult(0, b"{}", b"")
    assert captured["argv"] == argv
    assert captured["shell"] is False
    assert captured["stdin"] is subprocess.DEVNULL
    assert captured["timeout"] == OC_TIMEOUT
    assert captured["check"] is False


def test_run_oc_timeout_becomes_short_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(argv, OC_TIMEOUT)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(TimeoutError):
        run_oc(oc_get_argv(NODESET_KIND))
    with pytest.raises(PlatformError) as exc:
        RhosoAdapter(runner=run_oc).cr_status()
    assert [e.message for e in exc.value.errors] == [f"oc timed out after {OC_TIMEOUT}s"] * 2


def test_run_oc_missing_binary_becomes_short_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv, **kwargs):  # type: ignore[no-untyped-def]
        raise FileNotFoundError(2, "No such file", "oc")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(PlatformError) as exc:
        RhosoAdapter().cr_status()
    assert [e.message for e in exc.value.errors] == ["oc client not found"] * 2


@pytest.mark.parametrize(
    "argv",
    [
        ["oc", "exec", "pod/x", "--", "ls"],
        ["oc", "get", "secrets", "--namespace=openstack"],
        ["oc", "get", "pods"],
        ["oc", "get", "pods", "-n", "kube-system"],
        ["oc", "get", "pods", "-n", "openstack", "--kubeconfig=/tmp/x"],
        ["kubectl", "get", "pods", "-n", "openstack"],
        ["sh", "-c", "oc get pods"],
        [],
        "oc get pods -n openstack",
    ],
)
def test_run_oc_refuses_unguarded_argv(monkeypatch: pytest.MonkeyPatch, argv) -> None:  # type: ignore[no-untyped-def]
    def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise AssertionError("subprocess must not run")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises((ReadOnlyViolation, ValueError)):
        run_oc(argv)


# --------------------------------------------------------------------------
# surface and source checks
# --------------------------------------------------------------------------


def test_adapter_public_surface_is_cr_status_and_fetch_logs() -> None:
    public = [name for name in dir(RhosoAdapter) if not name.startswith("_")]
    assert public == ["cr_status", "fetch_logs"]
    adapter = RhosoAdapter(runner=both_ok())
    assert [name for name in dir(adapter) if not name.startswith("_")] == public
    assert list(inspect.signature(RhosoAdapter).parameters) == ["runner", "now"]


def test_run_result_is_shared_not_duplicated() -> None:
    assert rhoso.RunResult is base.RunResult
    assert rhosp.RunResult is base.RunResult


def test_subprocess_only_inside_run_oc() -> None:
    source = inspect.getsource(rhoso)
    tree = ast.parse(source)
    assert "shell=True" not in source
    run_oc_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_oc"
    )
    inside = {id(n) for n in ast.walk(run_oc_node)}
    for node in ast.walk(tree):
        is_import = isinstance(node, (ast.Import, ast.ImportFrom)) and any(
            alias.name == "subprocess" for alias in node.names
        )
        is_import = is_import or (isinstance(node, ast.ImportFrom) and node.module == "subprocess")
        is_name = isinstance(node, ast.Name) and node.id == "subprocess"
        if is_import or is_name:
            assert id(node) in inside
