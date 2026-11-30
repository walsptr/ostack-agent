"""Tests for platform/rhoso.py (CR status over a guarded oc) with a fake runner.

No real oc or cluster: the runner is injected and returns fictional fixture
bytes from tests/fixtures/rhoso/.
"""

import ast
import inspect
import subprocess  # nosec B404 - only to fake TimeoutExpired / patch run
from pathlib import Path
from typing import List

import pytest
import yaml

from ostack_agent import rhoso_status
from ostack_agent.platform import base, rhoso, rhosp
from ostack_agent.platform.base import PlatformError, RunResult
from ostack_agent.platform.rhoso import (
    CR_KINDS,
    NAMESPACE,
    OC_TIMEOUT,
    RhosoAdapter,
    RhosoStatusResult,
    oc_get_argv,
    run_oc,
)
from ostack_agent.readonly import ReadOnlyViolation, check_oc_argv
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


def test_adapter_public_surface_is_only_cr_status() -> None:
    public = [name for name in dir(RhosoAdapter) if not name.startswith("_")]
    assert public == ["cr_status"]
    adapter = RhosoAdapter(runner=both_ok())
    assert [name for name in dir(adapter) if not name.startswith("_")] == ["cr_status"]
    assert list(inspect.signature(RhosoAdapter).parameters) == ["runner"]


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
