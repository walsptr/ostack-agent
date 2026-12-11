"""Tests for osc.run_openstack (R3-17 part 2b): no real openstack is run."""

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest

from ostack_agent import osc
from ostack_agent.config import Config
from ostack_agent.osc import (
    BAD_JSON_MESSAGE,
    FORBIDDEN_MESSAGE,
    FORMAT_OPTION_MESSAGE,
    MAX_STDOUT_BYTES,
    NO_CLOUD_MESSAGE,
    NOT_FOUND_MESSAGE,
    OscError,
    OscUnavailable,
    RunResult,
    child_env,
    run_openstack,
)
from ostack_agent.readonly import OPENSTACK_COMMANDS, ReadOnlyViolation
from tests.osc_pin import reader_roles, use_clouds_home

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "osc"
BIN = "/opt/osc-venv/bin/openstack"
SID = "3f2a1c4e-5b6d-4e7f-8a9b-0c1d2e3f4a5b"
CFG = Config(cloud="lab-reader", region="regionOne")


@pytest.fixture(autouse=True)
def _clouds_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The subprocess path needs a pinned clouds.yaml (R4-e2d)."""
    return use_clouds_home(tmp_path, monkeypatch)


class Recorder:
    """Fake runner/resolver pair that records every call."""

    def __init__(self, result: Optional[RunResult] = None, exc: Optional[BaseException] = None):
        self.result = result or RunResult(0, b"[]", b"")
        self.exc = exc
        self.calls: List[Tuple[List[str], Dict[str, str]]] = []
        self.resolves = 0

    def runner(self, argv: List[str], env: Dict[str, str]) -> RunResult:
        self.calls.append((list(argv), dict(env)))
        if self.exc is not None:
            raise self.exc
        return self.result

    def resolve(self, cfg: Config) -> str:
        self.resolves += 1
        return BIN

    def run(self, args: List[str], cfg: Config = CFG) -> Any:
        return run_openstack(
            cfg, args, runner=self.runner, resolve=self.resolve, role_check=reader_roles
        )


def _fail(stderr: str, code: int = 1) -> str:
    rec = Recorder(RunResult(code, b"", stderr.encode("utf-8")))
    with pytest.raises(OscError) as exc:
        rec.run(["server", "list"])
    message = str(exc.value)
    assert "\n" not in message
    return message


# --------------------------------------------------------------------------
# Guard first
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["server", "delete", SID],
        ["server", "list", "-nh"],
        ["server", "list", "--os-cloud=admin"],
        ["--debug", "server", "list"],
        ["secret", "list"],
        [],
    ],
)
def test_guard_runs_first_and_violation_propagates(args: List[str]) -> None:
    rec = Recorder()
    with pytest.raises(ReadOnlyViolation):
        rec.run(args)
    assert rec.resolves == 0
    assert rec.calls == []


def test_guard_runs_before_cloud_check() -> None:
    rec = Recorder()
    with pytest.raises(ReadOnlyViolation):
        rec.run(["server", "delete", SID], cfg=Config())


def test_one_shot_iterable_is_guarded_as_run() -> None:
    rec = Recorder()
    with pytest.raises(ReadOnlyViolation):
        run_openstack(CFG, iter(["server", "list"]), runner=rec.runner, resolve=rec.resolve)  # type: ignore[arg-type]
    assert rec.calls == []


# --------------------------------------------------------------------------
# Output format is pinned
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fmt",
    [
        ["-f", "json"],
        ["-f", "yaml"],
        ["-fjson"],
        ["-f=value"],
        ["-qfjson"],
        ["--f", "json"],
        ["--fo", "json"],
        ["--for=json"],
        ["--form", "table"],
        ["--format", "json"],
        ["--format=shell"],
        ["--FORMAT=json"],
        ["--Fo", "csv"],
    ],
)
def test_format_option_rejected_with_static_message(fmt: List[str]) -> None:
    rec = Recorder()
    with pytest.raises(OscError) as exc:
        rec.run(["server", "list", *fmt])
    assert str(exc.value) == FORMAT_OPTION_MESSAGE
    assert rec.resolves == 0
    assert rec.calls == []


@pytest.mark.parametrize("extra", [["-c", "ID"], ["-cflavor"], ["--fit-width"], ["--long"]])
def test_non_format_options_pass_through(extra: List[str]) -> None:
    rec = Recorder()
    rec.run(["server", "list", *extra])
    assert rec.calls[0][0] == [BIN, "server", "list", *extra, "--limit", "501", "-f", "json"]


def _all_commands() -> List[List[str]]:
    commands = []
    for resource, actions in OPENSTACK_COMMANDS:
        for action in actions:
            args = [*resource.split(), action]
            if action == "show":
                args.append(SID)
            commands.append(args)
    return commands


@pytest.mark.parametrize("args", _all_commands(), ids=" ".join)
def test_every_allowed_command_runs_exact_argv(args: List[str]) -> None:
    rec = Recorder()
    assert rec.run(args) == []
    assert len(rec.calls) == 1
    limit = ["--limit", "501"] if tuple(args) in osc.LIMIT_LIST_COMMANDS else []
    assert rec.calls[0][0] == [BIN, *args, *limit, "-f", "json"]


def test_binary_resolved_again_on_every_call() -> None:
    paths = iter(["/opt/a/bin/openstack", "/opt/b/bin/openstack"])
    seen: List[str] = []

    def resolve(cfg: Config) -> str:
        return next(paths)

    def runner(argv: List[str], env: Dict[str, str]) -> RunResult:
        seen.append(argv[0])
        return RunResult(0, b"{}", b"")

    run_openstack(CFG, ["server", "list"], runner=runner, resolve=resolve, role_check=reader_roles)
    run_openstack(CFG, ["server", "list"], runner=runner, resolve=resolve, role_check=reader_roles)
    assert seen == ["/opt/a/bin/openstack", "/opt/b/bin/openstack"]


def test_resolve_failure_propagates_without_running() -> None:
    rec = Recorder()

    def resolve(cfg: Config) -> str:
        raise OscUnavailable()

    with pytest.raises(OscUnavailable):
        run_openstack(
            CFG, ["server", "list"], runner=rec.runner, resolve=resolve, role_check=reader_roles
        )
    assert rec.calls == []


def test_defaults_are_real_resolver_and_subprocess_runner() -> None:
    assert run_openstack.__kwdefaults__["resolve"] is osc.resolve_openstack
    assert run_openstack.__kwdefaults__["runner"] is osc.run_subprocess


@pytest.mark.parametrize("cloud", [None, ""])
def test_missing_cloud_is_static_error(cloud: Optional[str]) -> None:
    rec = Recorder()
    with pytest.raises(OscError) as exc:
        rec.run(["server", "list"], cfg=Config(cloud=cloud))
    assert str(exc.value) == NO_CLOUD_MESSAGE
    assert "\n" not in NO_CLOUD_MESSAGE
    assert rec.calls == []
    assert rec.resolves == 0


# --------------------------------------------------------------------------
# Child environment
# --------------------------------------------------------------------------

PLANTED = {
    "OS_PASSWORD": "FakeEnvPass1",
    "OS_TOKEN": "FakeEnvTok2",
    "OS_AUTH_URL": "https://keystone.example.test:5000/v3",
    "OS_CLOUD": "admin-cloud",
    "OS_CLIENT_CONFIG_FILE": "/var/lib/planted/admin-clouds.yaml",
    "OS_REGION_NAME": "otherRegion",
    "PYTHONPATH": "/var/lib/planted",
    "LD_PRELOAD": "/var/lib/planted/evil.so",
    "OS_CLIENT_SECURE_FILE": "/var/lib/planted/secure.yaml",
    "XDG_CONFIG_HOME": "/var/lib/planted",
    "PATH": "/var/lib/planted:/usr/bin",
}


def test_child_env_is_allowlist_only(monkeypatch: pytest.MonkeyPatch, _clouds_home: Path) -> None:
    for name, value in PLANTED.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("https_proxy", "http://proxy.example.test:3128")
    monkeypatch.setenv("NO_PROXY", ".example.test")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("http_proxy", raising=False)
    rec = Recorder()
    rec.run(["server", "list"])
    env = rec.calls[0][1]
    assert env == {
        "HOME": str(_clouds_home),
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "OS_CLOUD": "lab-reader",
        "OS_REGION_NAME": "regionOne",
        "OS_CLIENT_CONFIG_FILE": str(_clouds_home / ".config" / "openstack" / "clouds.yaml"),
        "OS_CLIENT_SECURE_FILE": osc.NO_SECURE_FILE,
        "https_proxy": "http://proxy.example.test:3128",
        "NO_PROXY": ".example.test",
    }
    for name in ("OS_PASSWORD", "OS_TOKEN", "OS_AUTH_URL", "XDG_CONFIG_HOME"):
        assert name not in env
    assert "planted" not in repr(env)


def test_child_env_without_region_or_home() -> None:
    env = child_env(Config(cloud="lab-reader"), environ={"OS_REGION_NAME": "x"})
    assert env == {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "OS_CLOUD": "lab-reader"}


def test_child_env_copies_all_four_proxy_names() -> None:
    parent = {
        "https_proxy": "a",
        "HTTPS_PROXY": "b",
        "no_proxy": "c",
        "NO_PROXY": "d",
        "http_proxy": "e",
        "HTTP_PROXY": "f",
        "all_proxy": "g",
    }
    env = child_env(CFG, environ=parent)
    assert {k: env[k] for k in osc.PROXY_ENV} == {
        "https_proxy": "a",
        "HTTPS_PROXY": "b",
        "no_proxy": "c",
        "NO_PROXY": "d",
    }
    for name in ("http_proxy", "HTTP_PROXY", "all_proxy"):
        assert name not in env


# --------------------------------------------------------------------------
# Default runner (subprocess faked)
# --------------------------------------------------------------------------


class _Proc:
    def __init__(self, returncode: int = 0, stdout: bytes = b"[]", stderr: bytes = b"") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_default_runner_subprocess_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Dict[str, Any] = {}

    def fake_run(argv: List[str], **kwargs: Any) -> _Proc:
        seen["argv"] = argv
        seen.update(kwargs)
        return _Proc(stdout=b'[{"ID": "x"}]')

    monkeypatch.setattr(subprocess, "run", fake_run)
    data = run_openstack(CFG, ["server", "list"], resolve=lambda cfg: BIN, role_check=reader_roles)
    assert data == [{"ID": "x"}]
    assert seen["argv"] == [BIN, "server", "list", "--limit", "501", "-f", "json"]
    assert seen["shell"] is False
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["capture_output"] is True
    assert seen["timeout"] == 60 == osc.OSC_TIMEOUT
    assert seen["check"] is False
    assert seen["env"]["OS_CLOUD"] == "lab-reader"
    assert seen["env"] == child_env(CFG, clouds=osc.pin_clouds_files("lab-reader"))
    # Pinned so ./clouds.yaml or ./secure.yaml of the caller's cwd is never read.
    assert seen["cwd"] == "/"


def test_default_runner_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run(argv: List[str], **kwargs: Any) -> _Proc:
        raise subprocess.TimeoutExpired(argv, 60, output=b"FakeOut", stderr=b"FakeErr")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(OscError) as exc:
        run_openstack(CFG, ["server", "list"], resolve=lambda cfg: BIN, role_check=reader_roles)
    assert str(exc.value) == "openstack timed out after 60s"


@pytest.mark.parametrize(
    "error, message",
    [
        (FileNotFoundError("/opt/s3cr3t/openstack"), "openstack CLI could not be found"),
        (PermissionError("/opt/s3cr3t/openstack"), "openstack CLI could not be started"),
        (OSError("/opt/s3cr3t/openstack"), "openstack CLI could not be started"),
        (ValueError("embedded null byte"), "openstack CLI could not be started"),
    ],
)
def test_start_errors_are_static(error: BaseException, message: str) -> None:
    rec = Recorder(exc=error)
    with pytest.raises(OscError) as exc:
        rec.run(["server", "list"])
    assert str(exc.value) == message
    assert exc.value.__cause__ is None


def test_runner_timeout_error_is_static() -> None:
    rec = Recorder(exc=TimeoutError("x"))
    with pytest.raises(OscError) as exc:
        rec.run(["server", "list"])
    assert str(exc.value) == "openstack timed out after 60s"


# --------------------------------------------------------------------------
# Exit 0: strict JSON, redacted
# --------------------------------------------------------------------------

FIXTURE_SECRETS = (
    "FakeOscAdminPass1",
    "FakeOscPropPass2",
    "FakeOscRabbitPw3",
    "gAAAAAFakeOscToken4",
    "FakeOscFaultTok5",
    "FakeOscKeyMaterial6",
)


def test_fixture_output_is_redacted() -> None:
    raw = (FIXTURES / "server_show_secrets.json").read_bytes()
    for secret in FIXTURE_SECRETS:
        assert secret.encode() in raw
    rec = Recorder(RunResult(0, raw, b""))
    data = rec.run(["server", "show", SID])
    assert isinstance(data, dict)
    assert data["status"] == "ACTIVE"
    assert data["id"] == SID
    dumped = json.dumps(data)
    for secret in FIXTURE_SECRETS:
        assert secret not in dumped


def test_list_output_is_returned_as_list() -> None:
    rec = Recorder(RunResult(0, b'[{"ID": "a", "Status": "ACTIVE"}]', b""))
    assert rec.run(["server", "list"]) == [{"ID": "a", "Status": "ACTIVE"}]


def test_output_over_limit_rejected() -> None:
    big = b"[" + b'"x",' * (MAX_STDOUT_BYTES // 4) + b'"x"]'
    assert len(big) > MAX_STDOUT_BYTES
    rec = Recorder(RunResult(0, big, b""))
    with pytest.raises(OscError) as exc:
        rec.run(["server", "list"])
    assert str(exc.value) == "openstack output is too large (over 4 MiB)"


@pytest.mark.parametrize(
    "stdout",
    [
        b"",
        b"not json FakeOscLeak9",
        b'{"a": NaN}',
        b"[Infinity]",
        b'"just a string"',
        b"42",
        b"null",
        b'{"a": "\xff\xfe"}',
        b"[" * 100000 + b"]" * 100000,
        b"[1e999]",
        b'{"a": -1E400}',
    ],
)
def test_bad_json_is_static_error(stdout: bytes) -> None:
    rec = Recorder(RunResult(0, stdout, b""))
    with pytest.raises(OscError) as exc:
        rec.run(["server", "list"])
    assert str(exc.value) == BAD_JSON_MESSAGE
    assert "FakeOscLeak9" not in str(exc.value)


# --------------------------------------------------------------------------
# Exit != 0: classified, redacted, one line
# --------------------------------------------------------------------------

BANNED = ("--os-", "admin credential", "clouds.yaml")


@pytest.mark.parametrize(
    "stderr",
    [
        "Policy doesn't allow os_compute_api:os-hypervisors:list to be performed. "
        "(HTTP 403) (Request-ID: req-11111111-2222-3333-4444-555555555555)",
        "Forbidden: you are not authorized",
        "ForbiddenException: 403",
        "HTTP 403 password=FakeStderrPw1",
    ],
)
def test_forbidden_is_static_reader_message(stderr: str) -> None:
    message = _fail(stderr)
    assert message == FORBIDDEN_MESSAGE
    assert message == (
        "403: policy denies this for the reader role — ask an operator with admin to run it"
    )
    for banned in BANNED:
        assert banned not in message
    assert "FakeStderrPw1" not in message


@pytest.mark.parametrize(
    "stderr",
    [
        f"No server with a name or ID of '{SID}' exists.",
        "No Flavor found for m1.huge",
        "Could not find resource vm-missing",
        "Not Found (HTTP 404) (Request-ID: req-aaaa) token=FakeStderrTok2",
    ],
)
def test_not_found_is_static_message(stderr: str) -> None:
    message = _fail(stderr)
    assert message == NOT_FOUND_MESSAGE
    assert "FakeStderrTok2" not in message
    for banned in BANNED:
        assert banned not in message


def test_other_failure_is_redacted_truncated_last_line() -> None:
    stderr = (
        "some warning line\n"
        "Missing value auth-url required for auth plugin password "
        "--os-auth-url password=FakeStderrPw3 "
        "transport_url=rabbit://nova:FakeStderrRabbit4@ctrl-0.example.test:5672/ " + "x" * 400
    )
    message = _fail(stderr, code=2)
    assert message.startswith("openstack failed (exit 2): Missing value auth-url")
    assert len(message) <= osc.MAX_ERROR_LEN
    assert "FakeStderrPw3" not in message
    assert "FakeStderrRabbit4" not in message
    assert "--os-" not in message
    assert "some warning line" not in message


def test_other_failure_masks_os_options_and_control_chars() -> None:
    message = _fail("Set a cloud with --os-cloud or OS_CLOUD\x1b[31m bad\r")
    assert "--os-" not in message
    assert "\x1b" not in message and "\r" not in message
    assert message.startswith("openstack failed (exit 1): ")


@pytest.mark.parametrize(
    "stderr",
    [
        "Error: use your admin credential in /etc/openstack/clouds.yaml",
        "Error: retry with an Admin Credential",
        "Error: retry with admin-credentials",
        "hint: switch to the admin_cloud entry",
        "see ~/.config/openstack/clouds.yaml",
        "see /etc/openstack/CLOUDS.YML",
        "Error: try --os-cloud admin --os-password FakeStderrPw6 from clouds.yaml",
        "x" * 300 + " clouds.yaml at the end",
        "warning\nuse the admin cloud --os-cloud=admin password=FakeStderrPw7",
    ],
)
def test_generic_failure_drops_admin_and_clouds_yaml_hints(stderr: str) -> None:
    message = _fail(stderr, code=1)
    assert message == "openstack failed (exit 1)"
    for banned in BANNED:
        assert banned not in message.lower()
    assert "FakeStderrPw" not in message


def test_generic_failure_keeps_harmless_hint() -> None:
    message = _fail("Unable to establish connection to https://keystone.example.test:5000/v3")
    assert message.startswith("openstack failed (exit 1): Unable to establish connection")


def test_empty_stderr_failure() -> None:
    assert _fail("", code=3) == "openstack failed (exit 3)"


def test_stderr_is_bounded_to_tail() -> None:
    stderr = "Forbidden early\n" + "y" * (osc.MAX_STDERR_BYTES * 2) + "\nlast line"
    message = _fail(stderr)
    assert message != FORBIDDEN_MESSAGE
    assert message.endswith("last line")


def test_static_messages_have_no_banned_hints() -> None:
    for message in (
        osc.NO_CLOUD_MESSAGE,
        osc.FORMAT_OPTION_MESSAGE,
        osc.TIMEOUT_MESSAGE,
        osc.NOT_FOUND_BINARY_MESSAGE,
        osc.START_FAILED_MESSAGE,
        osc.TOO_LARGE_MESSAGE,
        osc.BAD_JSON_MESSAGE,
        osc.FORBIDDEN_MESSAGE,
        osc.NOT_FOUND_MESSAGE,
    ):
        assert "\n" not in message
        for banned in BANNED:
            assert banned not in message


# --------------------------------------------------------------------------
# In-process path (R4-e2b): chosen when openstack_cli is not set
# --------------------------------------------------------------------------


class Inproc:
    """Recording in-process runner."""

    def __init__(self, result: Optional[RunResult] = None, exc: Optional[BaseException] = None):
        self.result = result or RunResult(0, b"[]", b"")
        self.exc = exc
        self.calls: List[Tuple[List[str], Optional[str], Optional[str]]] = []

    def __call__(self, args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
        self.calls.append((list(args), cloud, region))
        if self.exc is not None:
            raise self.exc
        return self.result


def _both(cfg: Config, args: List[str], rec: Recorder, inproc: Inproc) -> Any:
    return run_openstack(
        cfg,
        args,
        runner=rec.runner,
        resolve=rec.resolve,
        inprocess=inproc,
        role_check=reader_roles,
    )


def test_inprocess_used_without_openstack_cli() -> None:
    rec, inproc = Recorder(), Inproc(RunResult(0, b'[{"ID": "a"}]', b""))
    assert _both(CFG, ["server", "list", "--long"], rec, inproc) == [{"ID": "a"}]
    assert inproc.calls == [
        (["server", "list", "--long", "--limit", "501"], "lab-reader", "regionOne")
    ]
    assert rec.calls == [] and rec.resolves == 0


def test_openstack_cli_set_uses_subprocess_not_inprocess() -> None:
    cfg = Config(cloud="lab-reader", region="regionOne", openstack_cli=BIN)
    rec, inproc = Recorder(), Inproc()
    _both(cfg, ["server", "list"], rec, inproc)
    assert inproc.calls == []
    assert rec.resolves == 1
    assert rec.calls[0][0] == [BIN, "server", "list", "--limit", "501", "-f", "json"]


def test_no_inprocess_runner_keeps_subprocess_path() -> None:
    rec = Recorder()
    rec.run(["server", "list"])
    assert rec.resolves == 1 and len(rec.calls) == 1


@pytest.mark.parametrize(
    "args, cfg",
    [
        (["server", "delete", SID], CFG),
        (["--os-cloud", "x", "server", "list"], CFG),
        (["--debug", "server", "list"], CFG),
        (["server", "list", "-f", "yaml"], CFG),
        (["server", "list"], Config()),
    ],
)
def test_checks_run_before_inprocess(args: List[str], cfg: Config) -> None:
    rec, inproc = Recorder(), Inproc()
    with pytest.raises((ReadOnlyViolation, OscError)):
        _both(cfg, args, rec, inproc)
    assert inproc.calls == [] and rec.calls == [] and rec.resolves == 0


@pytest.mark.parametrize(
    "exc",
    [
        ReadOnlyViolation("refused"),
        OscUnavailable(),
        OscError("openstack client failed unexpectedly"),
        KeyboardInterrupt(),
    ],
)
def test_inprocess_exceptions_propagate_unchanged(exc: BaseException) -> None:
    rec, inproc = Recorder(), Inproc(exc=exc)
    with pytest.raises(type(exc)) as raised:
        _both(CFG, ["server", "list"], rec, inproc)
    assert raised.value is exc
    assert rec.calls == []


@pytest.mark.parametrize(
    "result",
    [
        RunResult(0, b'{"id": "x", "password": "FakeRunPw1"}', b""),
        RunResult(1, b"", b"HTTP 403 Forbidden"),
        RunResult(1, b"", b"No server with a name or ID of 'x' exists."),
        RunResult(3, b"", b"try --os-cloud admin from clouds.yaml"),
        RunResult(1, b"", b"Unable to connect token=FakeRunTok2"),
        RunResult(0, b"nope", b""),
        RunResult(0, b"[" + b'"x",' * (MAX_STDOUT_BYTES // 4) + b'"x"]', b""),
    ],
)
def test_same_result_same_outcome_on_both_paths(result: RunResult) -> None:
    outcomes = []
    for cfg in (Config(cloud="lab-reader", openstack_cli=BIN), Config(cloud="lab-reader")):
        try:
            outcomes.append(
                ("ok", _both(cfg, ["server", "show", "x"], Recorder(result), Inproc(result)))
            )
        except OscError as exc:
            outcomes.append(("error", str(exc)))
    assert outcomes[0] == outcomes[1]
    dumped = json.dumps(outcomes)
    assert "FakeRunPw1" not in dumped and "FakeRunTok2" not in dumped
