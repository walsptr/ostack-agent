"""R4-e2c: the `openstack_cli` subprocess path is refused for an admin credential.

`run_openstack(role_check=...)` checks the token roles after the argv,
format and cloud checks and before the binary is resolved or run; a role
that cannot be verified fails closed. The in-process path never calls it.
R4-e2d: the role check gets the pinned clouds files, and the subprocess
path without a role check is refused.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from ostack_agent import osc
from ostack_agent.api.client import ApiError, CloudNotConfigured, Forbidden
from ostack_agent.config import Config
from ostack_agent.osc import (
    ADMIN_CLI_REFUSED_MESSAGE,
    FORMAT_OPTION_MESSAGE,
    NO_CLOUD_MESSAGE,
    ROLE_UNVERIFIED_MESSAGE,
    OscError,
    RunResult,
    run_openstack,
)
from ostack_agent.readonly import ReadOnlyViolation
from tests.osc_pin import use_clouds_home

BIN = "/opt/osc-venv/bin/openstack"
CLI_CFG = Config(cloud="lab-reader-LEAKMARK", region="region-LEAKMARK", openstack_cli=BIN)
DEFAULT_CFG = Config(cloud="lab-reader", region="regionOne")


@pytest.fixture(autouse=True)
def _clouds_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return use_clouds_home(tmp_path, monkeypatch, cloud=str(CLI_CFG.cloud))


def _never_resolve(cfg: Config) -> str:
    pytest.fail("resolve must not be called", pytrace=False)


def _never_run(argv: List[str], env: Dict[str, str]) -> RunResult:
    pytest.fail("runner must not be called", pytrace=False)


def _never_inprocess(args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
    pytest.fail("in-process runner must not be called", pytrace=False)


class Roles:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: List[Config] = []
        self.clouds: List[osc.CloudsFiles] = []

    def __call__(self, cfg: Config, clouds: osc.CloudsFiles) -> Sequence[str]:
        self.calls.append(cfg)
        self.clouds.append(clouds)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _refused(roles: Roles, cfg: Config = CLI_CFG) -> str:
    with pytest.raises(OscError) as info:
        run_openstack(
            cfg,
            ["server", "list"],
            runner=_never_run,
            resolve=_never_resolve,
            role_check=roles,
        )
    return str(info.value)


@pytest.mark.parametrize(
    "names",
    [
        ("admin",),
        ("admin", "member", "reader"),
        ["reader", "ADMIN"],
        (" Admin ",),
    ],
)
def test_admin_role_refuses_subprocess_path(names: Sequence[str]) -> None:
    roles = Roles(names)
    assert _refused(roles) == ADMIN_CLI_REFUSED_MESSAGE
    assert roles.calls == [CLI_CFG]


@pytest.mark.parametrize(
    "outcome",
    [
        ApiError("Unauthorized: password=FakeGatePw1 LEAKMARK"),
        Forbidden(),
        CloudNotConfigured("cloud LEAKMARK"),
        ReadOnlyViolation("http guard not installed LEAKMARK"),
        RuntimeError("https://keystone.example.invalid/v3 LEAKMARK"),
        ValueError("LEAKMARK"),
        KeyError("LEAKMARK"),
        OSError("/home/stack/clouds.yaml LEAKMARK"),
        (),
        [],
        ("", "  "),
        None,
        "admin",
        ("reader", None),
        ("reader", b"admin"),
        {"admin": 1},
    ],
)
def test_unverifiable_role_fails_closed(outcome: Any) -> None:
    assert _refused(Roles(outcome)) == ROLE_UNVERIFIED_MESSAGE


@pytest.mark.parametrize(
    "names",
    [("reader",), ("member",), ("member", "reader"), ["reader", "load-balancer_observer"]],
)
def test_non_admin_role_runs_subprocess_as_before(names: Sequence[str]) -> None:
    calls: List[List[str]] = []

    def runner(argv: List[str], env: Dict[str, str]) -> RunResult:
        calls.append(list(argv))
        return RunResult(0, b'[{"ID": "a"}]', b"")

    roles = Roles(names)
    data = run_openstack(
        CLI_CFG, ["server", "list"], runner=runner, resolve=lambda c: BIN, role_check=roles
    )
    assert data == [{"ID": "a"}]
    assert calls == [[BIN, "server", "list", "--limit", "501", "-f", "json"]]
    assert len(roles.calls) == 1


def test_role_checked_before_resolve_and_runner() -> None:
    order: List[str] = []

    def role_check(cfg: Config, clouds: osc.CloudsFiles) -> Sequence[str]:
        order.append("role")
        return ("reader",)

    def resolve(cfg: Config) -> str:
        order.append("resolve")
        return BIN

    def runner(argv: List[str], env: Dict[str, str]) -> RunResult:
        order.append("run")
        return RunResult(0, b"[]", b"")

    run_openstack(
        CLI_CFG, ["server", "list"], runner=runner, resolve=resolve, role_check=role_check
    )
    assert order == ["role", "resolve", "run"]


def test_no_inprocess_runner_also_checks_role(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_clouds_home(tmp_path, monkeypatch, cloud=str(DEFAULT_CFG.cloud))
    # Without an in-process runner the binary path is used even when
    # openstack_cli is not set; the role check applies there too.
    assert _refused(Roles(("admin",)), DEFAULT_CFG) == ADMIN_CLI_REFUSED_MESSAGE


def test_inprocess_path_never_calls_role_check() -> None:
    def role_check(cfg: Config, clouds: osc.CloudsFiles) -> Sequence[str]:
        pytest.fail("role_check must not run on the in-process path", pytrace=False)

    calls: List[Any] = []

    def inprocess(args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
        calls.append(args)
        return RunResult(0, b"[]", b"")

    data = run_openstack(
        DEFAULT_CFG,
        ["server", "list"],
        runner=_never_run,
        resolve=_never_resolve,
        inprocess=inprocess,
        role_check=role_check,
    )
    assert data == [] and calls == [["server", "list", "--limit", "501"]]


@pytest.mark.parametrize(
    "args, cfg, error",
    [
        (["server", "delete", "x"], CLI_CFG, ReadOnlyViolation),
        (["--os-cloud", "x", "server", "list"], CLI_CFG, ReadOnlyViolation),
        (["server", "list", "-f", "yaml"], CLI_CFG, OscError),
        (["server", "list"], Config(openstack_cli=BIN), OscError),
    ],
)
def test_argv_format_cloud_checks_run_before_role_check(
    args: List[str], cfg: Config, error: type
) -> None:
    roles = Roles(("admin",))
    with pytest.raises(error) as info:
        run_openstack(cfg, args, runner=_never_run, resolve=_never_resolve, role_check=roles)
    assert roles.calls == []
    assert str(info.value) != ADMIN_CLI_REFUSED_MESSAGE
    if error is OscError:
        assert str(info.value) in (FORMAT_OPTION_MESSAGE, NO_CLOUD_MESSAGE)


@pytest.mark.parametrize("cfg", [CLI_CFG, DEFAULT_CFG])
def test_without_role_check_subprocess_path_refused(cfg: Config) -> None:
    # R4-e2d (follow-up LOW e2c): no role check means no subprocess run.
    with pytest.raises(OscError) as info:
        run_openstack(cfg, ["server", "list"], runner=_never_run, resolve=_never_resolve)
    assert str(info.value) == ROLE_UNVERIFIED_MESSAGE


def test_refusal_messages_leak_nothing() -> None:
    for message in (ADMIN_CLI_REFUSED_MESSAGE, ROLE_UNVERIFIED_MESSAGE):
        assert "\n" not in message
        for banned in ("LEAKMARK", "lab-reader", "/", "http", "reader", "member", "token"):
            assert banned not in message
        assert len(message) <= osc.MAX_ERROR_LEN
