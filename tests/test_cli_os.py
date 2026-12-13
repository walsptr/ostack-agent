"""Tests for `ostack os` (R3-17 part 2c, R4-e2b): fake runners/resolver, no real openstack.

Most tests use the subprocess path (``openstack_cli`` set in the config);
the in-process path (the default) has its own section at the end.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api.client import HTTP_GUARD_NOT_INSTALLED, ApiError
from ostack_agent.cli import (
    ERROR_EXIT,
    OS_MAX_RECORD_LINES,
    OS_MAX_ROWS,
    OS_UNEXPECTED_OUTPUT,
    USAGE_EXIT,
    app,
    os_commands_help,
)
from ostack_agent.osc import (
    ADMIN_CLI_REFUSED_MESSAGE,
    FORBIDDEN_MESSAGE,
    FORMAT_OPTION_MESSAGE,
    MAX_STDOUT_BYTES,
    NO_CLOUD_MESSAGE,
    NOT_FOUND_MESSAGE,
    ROLE_UNVERIFIED_MESSAGE,
    TIMEOUT_MESSAGE,
    UNAVAILABLE_MESSAGE,
    OscError,
    OscUnavailable,
    RunResult,
)
from ostack_agent.osc_inprocess import BAD_REGION_MESSAGE, UNEXPECTED_MESSAGE, run_inprocess
from ostack_agent.output import MAX_CELL_LEN, MAX_VALUE_LEN
from ostack_agent.readonly import HTTP_GUARD_REFUSED, OPENSTACK_COMMANDS, ReadOnlyViolation
from tests.osc_pin import use_clouds_home
from tests.test_http_guard import KEYSTONE, NOVA, TOKEN_URL, FakeTransport
from tests.test_osc_inprocess import SERVERS_JSON, make_base
from tests.test_osc_inprocess import Recorder as InprocRecorder

runner = CliRunner()

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "osc"
BIN = "/opt/osc-venv/bin/openstack"
SID = "3f2a1c4e-5b6d-4e7f-8a9b-0c1d2e3f4a5b"
# Subprocess path: openstack_cli is set (the fake resolver returns BIN).
CONFIG = f"platform: rhosp\ncloud: lab-reader\nregion: regionOne\nopenstack_cli: {BIN}\n"
# Default path: no openstack_cli, the command runs in-process.
CONFIG_DEFAULT = "platform: rhosp\ncloud: lab-reader\nregion: regionOne\n"
SECRETS = (
    "FakeOscAdminPass1",
    "FakeOscPropPass2",
    "FakeOscRabbitPw3",
    "FakeOscToken4",
    "FakeOscFaultTok5",
    "FakeOscKeyMaterial6",
)


class Fake:
    """Recording runners/resolver installed as cli.osc_runner / cli.osc_resolve /
    cli.osc_inprocess_runner."""

    def __init__(self, result: Optional[RunResult] = None, exc: Optional[BaseException] = None):
        self.result = result or RunResult(0, b"[]", b"")
        self.exc = exc
        self.calls: List[Tuple[List[str], Dict[str, str]]] = []
        self.resolves = 0
        self.inproc_calls: List[Tuple[List[str], Optional[str], Optional[str]]] = []
        self.roles: Any = ("member", "reader")
        self.role_checks = 0

    def inprocess(self, args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
        self.inproc_calls.append((list(args), cloud, region))
        if self.exc is not None:
            raise self.exc
        return self.result

    def runner(self, argv: List[str], env: Dict[str, str]) -> RunResult:
        self.calls.append((list(argv), dict(env)))
        if self.exc is not None:
            raise self.exc
        return self.result

    def resolve(self, cfg: Any) -> str:
        self.resolves += 1
        return BIN

    def role_check(self, cfg: Any, clouds: Any) -> Tuple[str, ...]:
        self.role_checks += 1
        if isinstance(self.roles, BaseException):
            raise self.roles
        return self.roles


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: Any = None,
    *,
    config: str = CONFIG,
    result: Optional[RunResult] = None,
    exc: Optional[BaseException] = None,
) -> Fake:
    path = tmp_path / "config.yaml"
    path.write_text(config, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(path))
    use_clouds_home(tmp_path, monkeypatch)
    if result is None and stdout is not None:
        raw = stdout if isinstance(stdout, bytes) else json.dumps(stdout).encode("utf-8")
        result = RunResult(0, raw, b"")
    fake = Fake(result, exc)
    monkeypatch.setattr(cli, "osc_runner", fake.runner)
    monkeypatch.setattr(cli, "osc_resolve", fake.resolve)
    monkeypatch.setattr(cli, "osc_inprocess_runner", fake.inprocess)
    monkeypatch.setattr(cli, "osc_role_check", fake.role_check)
    return fake


def _invoke(*args: str) -> Any:
    return runner.invoke(app, ["os", *args])


def _single_stderr_line(result: Any) -> str:
    lines = result.stderr.splitlines()
    assert len(lines) == 1, result.stderr
    assert "Traceback" not in result.output
    return lines[0]


# --------------------------------------------------------------------------
# argv passed to openstack
# --------------------------------------------------------------------------


def test_show_argv_exact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _setup(tmp_path, monkeypatch, {"id": SID, "name": "web-01"})
    result = _invoke("server", "show", "web-01")
    assert result.exit_code == 0, result.output
    assert len(fake.calls) == 1
    argv, env = fake.calls[0]
    assert argv == [BIN, "server", "show", "web-01", "-f", "json"]
    assert env["OS_CLOUD"] == "lab-reader"
    assert env["OS_REGION_NAME"] == "regionOne"


def test_json_consumed_long_passed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _setup(tmp_path, monkeypatch, [{"ID": SID}])
    result = _invoke("server", "list", "--long", "--json")
    assert result.exit_code == 0, result.output
    assert fake.calls[0][0] == [BIN, "server", "list", "--long", "--limit", "501", "-f", "json"]
    assert json.loads(result.stdout) == [{"ID": SID}]


def test_json_anywhere_is_consumed_and_order_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _setup(tmp_path, monkeypatch, [])
    result = _invoke("--json", "port", "list", "--server", SID, "--json")
    assert result.exit_code == 0, result.output
    assert fake.calls[0][0] == [BIN, "port", "list", "--server", SID, "-f", "json"]
    assert "--json" not in fake.calls[0][0]


# --------------------------------------------------------------------------
# Text rendering
# --------------------------------------------------------------------------


def test_show_renders_all_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, monkeypatch, {"id": SID, "status": "ACTIVE", "locked": False, "name": None})
    result = _invoke("server", "show", SID)
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines() == [
        f"id: {SID}",
        "status: ACTIVE",
        "locked: false",
        "name: -",
    ]


def test_show_capped_at_80_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = {f"k{i:03d}": i for i in range(100)}
    _setup(tmp_path, monkeypatch, record)
    lines = _invoke("server", "show", SID).stdout.splitlines()
    assert len(lines) == OS_MAX_RECORD_LINES == 80
    assert lines[0] == "k000: 0"
    assert lines[-1] == f"... {100 - (OS_MAX_RECORD_LINES - 1)} more"


def test_show_exactly_80_lines_not_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, monkeypatch, {f"k{i:03d}": i for i in range(80)})
    lines = _invoke("server", "show", SID).stdout.splitlines()
    assert len(lines) == 80
    assert lines[-1] == "k079: 79"


def test_list_renders_table_columns_from_first_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"ID": "a1", "Name": "web-01", "Status": "ACTIVE"},
        {"ID": "b2", "Name": "db-01", "Extra": "ignored"},
    ]
    _setup(tmp_path, monkeypatch, rows)
    result = _invoke("server", "list")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == ["ID", "Name", "Status"]
    assert lines[1].split() == ["a1", "web-01", "ACTIVE"]
    assert lines[2].split() == ["b2", "db-01", "-"]
    assert "ignored" not in result.stdout


def test_list_capped_at_40_rows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, monkeypatch, [{"ID": f"id-{i:03d}"} for i in range(100)])
    lines = _invoke("server", "list").stdout.splitlines()
    assert lines[0] == "ID"
    assert len(lines) == OS_MAX_ROWS + 1 == 41
    assert lines[1] == "id-000"
    assert lines[-1] == f"... {100 - (OS_MAX_ROWS - 1)} more"


def test_list_exactly_40_rows_not_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, monkeypatch, [{"ID": f"id-{i:03d}"} for i in range(40)])
    lines = _invoke("server", "list").stdout.splitlines()
    assert len(lines) == 41
    assert lines[-1] == "id-039"


def test_long_values_truncated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    long = "x" * 1000
    _setup(tmp_path, monkeypatch, [{"ID": long}])
    row = _invoke("server", "list").stdout.splitlines()[1]
    assert len(row) == MAX_CELL_LEN
    assert row.endswith("...")
    _setup(tmp_path, monkeypatch, {"description": long})
    line = _invoke("server", "show", SID).stdout.splitlines()[0]
    assert len(line) == len("description: ") + MAX_VALUE_LEN


def test_keys_cannot_inject_lines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, monkeypatch, {"a\nfake: line": "v\nw", "b\x1b[31m": 1})
    lines = _invoke("server", "show", SID).stdout.splitlines()
    assert lines == ["a fake: line: v w", "b [31m: 1"]


@pytest.mark.parametrize("data", [[], {}])
def test_empty_result_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: Any) -> None:
    _setup(tmp_path, monkeypatch, data)
    result = _invoke("server", "list")
    assert result.exit_code == 0
    assert result.stdout.strip() == "(none)"


@pytest.mark.parametrize("data", [["a", "b"], [{"ID": "x"}, 1], [[1]], [{}]])
def test_unexpected_shape_is_static_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: Any
) -> None:
    _setup(tmp_path, monkeypatch, data)
    result = _invoke("server", "list")
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert _single_stderr_line(result) == f"ostack: {OS_UNEXPECTED_OUTPUT}"


def test_unexpected_shape_still_ok_with_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, ["a", "b"])
    result = _invoke("server", "list", "--json")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == ["a", "b"]


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------


@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_secrets_never_printed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: List[str]
) -> None:
    raw = (FIXTURES / "server_show_secrets.json").read_bytes()
    _setup(tmp_path, monkeypatch, raw)
    result = _invoke("server", "show", SID, *extra)
    assert result.exit_code == 0, result.output
    for secret in SECRETS:
        assert secret not in result.output
    assert "vm-demo-1" in result.stdout
    if extra:
        assert json.loads(result.stdout)["status"] == "ACTIVE"


def test_list_secrets_never_printed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"ID": "a1", "password": "FakeOscPropPass2", "Note": "token=FakeOscToken4"}]
    _setup(tmp_path, monkeypatch, rows)
    for extra in ([], ["--json"]):
        result = _invoke("server", "list", *extra)
        assert result.exit_code == 0, result.output
        assert "FakeOscPropPass2" not in result.output
        assert "FakeOscToken4" not in result.output


# --------------------------------------------------------------------------
# Rejections and errors
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["server", "delete", "x"],
        ["console", "log", "show", SID],
        ["server", "ssh", SID],
        ["stack", "show", "x"],
        ["credential", "list"],
        ["secret", "list"],
        ["token", "issue"],
        ["--os-cloud", "x", "server", "list"],
        ["server", "list", "--os-cloud=x"],
        ["--debug", "server", "list"],
        ["server", "list", "--", "x"],
        ["server", "list", "-f", "yaml"],
        ["server", "list", "--format=table"],
        ["server", "create", "evil-INPUT-zz9"],
    ],
)
def test_rejected_without_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    fake = _setup(tmp_path, monkeypatch, [])
    result = _invoke(*args)
    assert result.exit_code == ERROR_EXIT
    assert fake.calls == []
    assert result.stdout == ""
    line = _single_stderr_line(result)
    assert line.startswith("ostack: ")
    assert "evil-INPUT-zz9" not in line
    assert "yaml" not in line and "table" not in line
    if "-f" in args or "--format=table" in args:
        assert line == f"ostack: {FORMAT_OPTION_MESSAGE}"


@pytest.mark.parametrize(
    "stderr, message",
    [
        (b"ERROR: Policy doesn't allow os_compute_api:servers:show (HTTP 403)", FORBIDDEN_MESSAGE),
        (b"No server with a name or ID of 'web-99' exists.", NOT_FOUND_MESSAGE),
    ],
)
def test_api_errors_are_static(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: bytes, message: str
) -> None:
    _setup(tmp_path, monkeypatch, result=RunResult(1, b"", stderr))
    result = _invoke("server", "show", "web-99")
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert _single_stderr_line(result) == f"ostack: {message}"


@pytest.mark.parametrize(
    "exc, message",
    [(TimeoutError("t"), TIMEOUT_MESSAGE), (OscUnavailable(), UNAVAILABLE_MESSAGE)],
)
def test_run_failures_are_static(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException, message: str
) -> None:
    fake = _setup(tmp_path, monkeypatch, exc=exc)
    if isinstance(exc, OscUnavailable):

        def unavailable(cfg: Any) -> str:
            raise OscUnavailable()

        monkeypatch.setattr(cli, "osc_resolve", unavailable)
    result = _invoke("server", "list")
    assert result.exit_code == ERROR_EXIT
    assert _single_stderr_line(result) == f"ostack: {message}"
    if isinstance(exc, OscUnavailable):
        assert fake.calls == []


def test_missing_cloud_is_static(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _setup(tmp_path, monkeypatch, [], config="platform: rhosp\n")
    result = _invoke("server", "list")
    assert result.exit_code == ERROR_EXIT
    assert fake.calls == []
    assert _single_stderr_line(result) == f"ostack: {NO_CLOUD_MESSAGE}"


# --------------------------------------------------------------------------
# Help from the guard table
# --------------------------------------------------------------------------


def _help_pairs(text: str) -> List[str]:
    lines = text.splitlines()
    start = lines.index("Allowed commands (RESOURCE ACTION):") + 1
    pairs = []
    for line in lines[start:]:
        if not line.strip():
            break
        assert line.startswith("  ")
        pairs.append(line.strip())
    return pairs


def test_help_lists_every_pair_exactly_once() -> None:
    expected = [
        f"{resource} {action}" for resource, actions in OPENSTACK_COMMANDS for action in actions
    ]
    pairs = _help_pairs(os_commands_help())
    assert pairs == expected
    assert len(set(pairs)) == len(pairs)


@pytest.mark.parametrize(
    "args", [["--help"], ["-h"], ["server", "list", "--help"], ["server", "show", "x", "-h"]]
)
def test_help_flag_not_passed_to_openstack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    fake = _setup(tmp_path, monkeypatch, [])
    result = _invoke(*args)
    assert result.exit_code == 0
    assert fake.calls == []
    assert result.stdout.strip() == os_commands_help()


def test_no_args_prints_help_with_usage_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _setup(tmp_path, monkeypatch, [])
    result = _invoke()
    assert result.exit_code == USAGE_EXIT
    assert fake.calls == []
    assert _help_pairs(result.stdout) == _help_pairs(os_commands_help())


def test_os_listed_in_top_level_help() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert " os " in result.stdout


# --------------------------------------------------------------------------
# Default path: in-process python-openstackclient (R4-e2b)
# --------------------------------------------------------------------------


def _setup_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: Any = None,
    *,
    result: Optional[RunResult] = None,
    exc: Optional[BaseException] = None,
) -> Fake:
    return _setup(tmp_path, monkeypatch, stdout, config=CONFIG_DEFAULT, result=result, exc=exc)


def test_default_path_runs_inprocess_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _setup_default(tmp_path, monkeypatch, [{"ID": SID}])
    result = _invoke("--json", "port", "list", "--server", SID, "--long")
    assert result.exit_code == 0, result.output
    assert fake.inproc_calls == [
        (["port", "list", "--server", SID, "--long"], "lab-reader", "regionOne")
    ]
    assert fake.calls == []
    assert fake.resolves == 0
    assert json.loads(result.stdout) == [{"ID": SID}]


def test_default_path_without_region(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _setup(tmp_path, monkeypatch, [], config="platform: rhosp\ncloud: lab-reader\n")
    assert _invoke("server", "list").exit_code == 0
    assert fake.inproc_calls == [(["server", "list", "--limit", "501"], "lab-reader", None)]
    assert fake.calls == [] and fake.resolves == 0


def test_openstack_cli_path_never_runs_inprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _setup(tmp_path, monkeypatch, [])
    assert _invoke("server", "list").exit_code == 0
    assert fake.inproc_calls == []
    assert fake.resolves == 1
    assert fake.calls[0][0] == [BIN, "server", "list", "--limit", "501", "-f", "json"]


@pytest.mark.parametrize(
    "args",
    [
        ["server", "delete", "x"],
        ["server", "create", "evil-INPUT-zz9"],
        ["--os-cloud", "x", "server", "list"],
        ["server", "list", "--os-cloud=x"],
        ["--debug", "server", "list"],
        ["credential", "list"],
        ["server", "list", "--", "x"],
        ["server", "list", "-f", "yaml"],
        ["server", "list", "--format=table"],
    ],
)
def test_default_path_rejected_before_inprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    fake = _setup_default(tmp_path, monkeypatch, [])
    result = _invoke(*args)
    assert result.exit_code == ERROR_EXIT
    assert fake.inproc_calls == [] and fake.calls == []
    line = _single_stderr_line(result)
    assert line.startswith("ostack: ")
    assert "evil-INPUT-zz9" not in line
    if "-f" in args or "--format=table" in args:
        assert line == f"ostack: {FORMAT_OPTION_MESSAGE}"


def test_default_path_missing_cloud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _setup(tmp_path, monkeypatch, [], config="platform: rhosp\n")
    result = _invoke("server", "list")
    assert result.exit_code == ERROR_EXIT
    assert fake.inproc_calls == [] and fake.calls == []
    assert _single_stderr_line(result) == f"ostack: {NO_CLOUD_MESSAGE}"


_SECRET_SHOW = (FIXTURES / "server_show_secrets.json").read_bytes()
_TOO_LARGE = b"[" + b'"x",' * (MAX_STDOUT_BYTES // 4) + b'"x"]'


@pytest.mark.parametrize(
    "run_result",
    [
        RunResult(0, _SECRET_SHOW, b""),
        RunResult(1, b"", b"ERROR: Policy doesn't allow os_compute_api:servers:show (HTTP 403)"),
        RunResult(1, b"", b"No server with a name or ID of 'web-99' exists."),
        RunResult(1, b"", b"Not Found (HTTP 404)"),
        RunResult(2, b"", b"use the admin cloud --os-cloud=admin password=FakeOscAdminPass1"),
        RunResult(1, b"", b"Missing value --os-auth-url token=FakeOscToken4"),
        RunResult(0, b"not json FakeOscToken4", b""),
        RunResult(0, b'{"a": NaN}', b""),
        RunResult(0, _TOO_LARGE, b""),
    ],
    ids=[
        "secrets",
        "403",
        "404-name",
        "404-http",
        "admin-hint",
        "os-option",
        "bad-json",
        "nan",
        "too-large",
    ],
)
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_both_paths_give_identical_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run_result: RunResult, extra: List[str]
) -> None:
    outputs = []
    for config in (CONFIG, CONFIG_DEFAULT):
        fake = _setup(tmp_path, monkeypatch, config=config, result=run_result)
        result = _invoke("server", "show", SID, *extra)
        assert len(fake.calls) + len(fake.inproc_calls) == 1
        outputs.append((result.exit_code, result.stdout, result.stderr))
    assert outputs[0] == outputs[1]
    exit_code, stdout, stderr = outputs[1]
    for secret in SECRETS:
        assert secret not in stdout and secret not in stderr
    assert "Traceback" not in stderr
    if exit_code != 0:
        assert stdout == ""
        assert len(stderr.splitlines()) == 1
        assert "--os-" not in stderr and "clouds.yaml" not in stderr


@pytest.mark.parametrize(
    "exc, message",
    [
        (ReadOnlyViolation(HTTP_GUARD_REFUSED), HTTP_GUARD_REFUSED),
        (ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED), HTTP_GUARD_NOT_INSTALLED),
        (OscUnavailable(), UNAVAILABLE_MESSAGE),
        (OscError(UNEXPECTED_MESSAGE), UNEXPECTED_MESSAGE),
        (OscError(BAD_REGION_MESSAGE), BAD_REGION_MESSAGE),
    ],
)
def test_inprocess_errors_are_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: BaseException, message: str
) -> None:
    fake = _setup_default(tmp_path, monkeypatch, exc=exc)
    result = _invoke("server", "list")
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert _single_stderr_line(result) == f"ostack: {message}"
    assert len(fake.inproc_calls) == 1 and fake.calls == []


# End to end: the real run_inprocess with a fake OpenStackShell (no network).

E2E_WARNINGS = pytest.mark.filterwarnings("ignore:Support for InfluxDB")


def _real_inprocess(monkeypatch: pytest.MonkeyPatch, base: type) -> None:
    def runner(args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
        return run_inprocess(args, cloud, region, shell_factory=lambda: base)

    monkeypatch.setattr(cli, "osc_inprocess_runner", runner)


@E2E_WARNINGS
def test_e2e_real_inprocess_server_list_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _setup_default(tmp_path, monkeypatch)
    transport, rec = FakeTransport(), InprocRecorder()

    class Shell(make_base(transport, rec)):  # type: ignore[misc]
        def take_action(self, argv: List[str]) -> int:
            rec.took_action = True
            self.client_manager.session.request(NOVA + "/servers/detail", "GET")
            self.stdout.write(SERVERS_JSON)
            return 0

    _real_inprocess(monkeypatch, Shell)
    result = _invoke("server", "list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == json.loads(SERVERS_JSON)
    assert rec.argv == [
        "--os-cloud",
        "lab-reader",
        "--os-region-name",
        "regionOne",
        "server",
        "list",
        "--limit",
        "501",
        "-f",
        "json",
    ]
    assert transport.seen[0] == ("POST", TOKEN_URL)
    assert ("GET", NOVA + "/servers/detail") in transport.seen
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert fake.calls == [] and fake.resolves == 0


@E2E_WARNINGS
@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_e2e_real_inprocess_write_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    _setup_default(tmp_path, monkeypatch)
    transport, rec = FakeTransport(), InprocRecorder()
    url = NOVA + "/servers/abc" + ("/action" if method == "POST" else "")
    base = make_base(transport, rec, requests=(("GET", NOVA + "/servers/detail"), (method, url)))
    _real_inprocess(monkeypatch, base)
    result = _invoke("server", "list")
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert _single_stderr_line(result) == f"ostack: {HTTP_GUARD_REFUSED}"
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert all(u != url for _m, u in transport.seen)


def test_help_describes_both_paths() -> None:
    text = os_commands_help()
    flat = " ".join(text.split())
    assert "runs in-process with the [osc] extra" in flat
    assert "HTTP guard" in flat
    assert "openstack_cli set in config.yaml" in flat
    assert "child process" in flat
    assert "not covered by the HTTP guard" in flat
    assert "Needs the [osc] extra or openstack_cli" not in flat


# --------------------------------------------------------------------------
# R4-e2c: openstack_cli refused for an admin credential
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "roles, message",
    [
        (("admin", "member", "reader"), ADMIN_CLI_REFUSED_MESSAGE),
        (ApiError("Unauthorized: token=FakeOscToken4 LEAKMARK"), ROLE_UNVERIFIED_MESSAGE),
        (ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED + " LEAKMARK"), ROLE_UNVERIFIED_MESSAGE),
        ((), ROLE_UNVERIFIED_MESSAGE),
    ],
)
def test_openstack_cli_refused_for_admin_or_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, roles: Any, message: str
) -> None:
    config = (
        "platform: rhosp\ncloud: lab-reader-LEAKMARK\nregion: region-LEAKMARK\n"
        f"openstack_cli: {BIN}\n"
    )
    fake = _setup(tmp_path, monkeypatch, [{"ID": SID}], config=config)
    use_clouds_home(tmp_path, monkeypatch, cloud="lab-reader-LEAKMARK")
    fake.roles = roles
    result = _invoke("server", "list")
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert _single_stderr_line(result) == f"ostack: {message}"
    assert fake.role_checks == 1
    assert fake.resolves == 0 and fake.calls == [] and fake.inproc_calls == []
    for leak in ("LEAKMARK", "FakeOscToken4", BIN, "lab-reader"):
        assert leak not in result.output


def test_openstack_cli_reader_role_output_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"ID": SID, "Name": "web-01"}]
    fake = _setup(tmp_path, monkeypatch, rows)
    baseline = _invoke("server", "list")
    fake.roles = ("reader",)
    reader = _invoke("server", "list")
    assert baseline.exit_code == reader.exit_code == 0
    assert reader.stdout == baseline.stdout and "web-01" in reader.stdout
    assert fake.role_checks == 2 and fake.resolves == 2 and len(fake.calls) == 2


def test_default_path_never_checks_role(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _setup(tmp_path, monkeypatch, [], config=CONFIG_DEFAULT)
    fake.roles = ("admin",)
    assert _invoke("server", "list").exit_code == 0
    assert fake.role_checks == 0 and len(fake.inproc_calls) == 1


def test_help_mentions_admin_refusal() -> None:
    flat = " ".join(os_commands_help().split())
    assert "refused when the token of the reader cloud has the admin role" in flat


def test_help_403_line_is_role_neutral() -> None:
    # R4-e7a: the credential may hold any role; the 403 note names none.
    tail = " ".join(os_commands_help().split("Allowed commands (RESOURCE ACTION):", 1)[1].split())
    assert "A 403 means the cloud policy denies this to the current credential;" in tail
    assert "it is not retried." in tail
    assert "reader role" not in " ".join(os_commands_help().split())


# --------------------------------------------------------------------------
# endpoint list / catalog list (R4-13): map an API VIP to its service
# --------------------------------------------------------------------------

_ENDPOINTS = (FIXTURES / "endpoint_list.json").read_bytes()
_CATALOG = (FIXTURES / "catalog_list.json").read_bytes()
_EP_SECRETS = ("FakeEpPass7", "FakeEpTok8", "FakeEpPass9")
_LONG_URL = (
    "http://overcloud.internalapi.example.test:8776/v3/%(tenant_id)s/with/a/long/path/segment"
)


def _assert_no_ep_secret(result: Any) -> None:
    for secret in _EP_SECRETS:
        assert secret not in result.output, secret


@pytest.mark.parametrize("config", [CONFIG, CONFIG_DEFAULT], ids=["openstack_cli", "inprocess"])
def test_endpoint_list_text_shows_urls_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    fake = _setup(tmp_path, monkeypatch, _ENDPOINTS, config=config)
    result = _invoke("endpoint", "list")
    assert result.exit_code == 0, result.output
    if config == CONFIG:
        assert fake.calls[0][0] == [BIN, "endpoint", "list", "-f", "json"]
    else:
        assert fake.inproc_calls[0][0] == ["endpoint", "list"]
    lines = result.stdout.splitlines()
    assert lines[0].split() == [
        "ID",
        "Region",
        "Service",
        "Name",
        "Service",
        "Type",
        "Enabled",
        "Interface",
        "URL",
    ]
    assert len(lines) == 6
    assert "http://192.0.2.10:8774/v2.1" in lines[1]
    assert "https://overcloud.example.test:13774/v2.1" in lines[2]
    # A URL longer than the cell limit is shown whole (URL is a full column).
    assert len(_LONG_URL) > MAX_CELL_LEN
    assert _LONG_URL in lines[3]
    assert "http://ops:***@192.0.2.11:8080/v1" in lines[4]
    assert "?token=***&password=***" in lines[5]
    _assert_no_ep_secret(result)


def test_endpoint_list_json_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup(tmp_path, monkeypatch, _ENDPOINTS)
    result = _invoke("endpoint", "list", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert [row["URL"] for row in data] == [
        "http://192.0.2.10:8774/v2.1",
        "https://overcloud.example.test:13774/v2.1",
        _LONG_URL,
        "http://ops:***@192.0.2.11:8080/v1",
        "https://overcloud.example.test:13004/v1?token=***&password=***",
    ]
    assert data[0]["Service Type"] == "compute"
    _assert_no_ep_secret(result)


@pytest.mark.parametrize("config", [CONFIG, CONFIG_DEFAULT], ids=["openstack_cli", "inprocess"])
def test_catalog_list_text_one_row_per_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str
) -> None:
    fake = _setup(tmp_path, monkeypatch, _CATALOG, config=config)
    result = _invoke("catalog", "list")
    assert result.exit_code == 0, result.output
    if config == CONFIG:
        assert fake.calls[0][0] == [BIN, "catalog", "list", "-f", "json"]
    else:
        assert fake.inproc_calls[0][0] == ["catalog", "list"]
    lines = result.stdout.splitlines()
    assert lines[0].split() == ["Name", "Type", "Endpoints"]
    assert lines[1].split() == [
        "nova",
        "compute",
        "public=https://overcloud.example.test:13774/v2.1",
        "internal=http://192.0.2.10:8774/v2.1",
        "admin=http://192.0.2.12:8774/v2.1",
    ]
    assert lines[2].split() == ["swift", "object-store", "admin=http://ops:***@192.0.2.11:8080/v1"]
    assert lines[3].split() == [
        "heat",
        "orchestration",
        "public=https://overcloud.example.test:13004/v1?token=***&password=***",
    ]
    assert len(lines) == 4
    # The endpoint and region IDs are only in --json.
    assert "0a1b2c3d4e5f40718293a4b5c6d7e8f0" not in result.stdout
    _assert_no_ep_secret(result)


def test_catalog_list_json_keeps_every_field_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, _CATALOG)
    result = _invoke("catalog", "list", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert [item["Name"] for item in data] == ["nova", "swift", "heat"]
    nova = data[0]["Endpoints"]
    assert {e["interface"]: e["url"] for e in nova} == {
        "internal": "http://192.0.2.10:8774/v2.1",
        "admin": "http://192.0.2.12:8774/v2.1",
        "public": "https://overcloud.example.test:13774/v2.1",
    }
    assert set(nova[0]) == {"id", "interface", "region", "region_id", "url"}
    assert data[1]["Endpoints"][0]["url"] == "http://ops:***@192.0.2.11:8080/v1"
    assert data[2]["Endpoints"][0]["url"].endswith("?token=***&password=***")
    _assert_no_ep_secret(result)


def test_catalog_list_other_interface_names_sorted_after_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    endpoints = [
        {"interface": name, "url": f"https://{name}.example.test"}
        for name in ("zeta", "admin", "alpha", "public", "internal")
    ]
    _setup(tmp_path, monkeypatch, [{"Name": "x", "Type": "y", "Endpoints": endpoints}])
    row = _invoke("catalog", "list").stdout.splitlines()[1]
    assert [cell.split("=", 1)[0] for cell in row.split()[2:]] == [
        "public",
        "internal",
        "admin",
        "alpha",
        "zeta",
    ]


@pytest.mark.parametrize(
    "data",
    [
        [{"Name": "nova", "Type": "compute", "Endpoints": "not-a-list"}],
        [{"Name": "nova", "Type": "compute", "Endpoints": [{"interface": "public"}]}],
        [{"Name": "nova", "Type": "compute", "Endpoints": [{"interface": 1, "url": "u"}]}],
        [{"Name": "nova", "Type": "compute", "Endpoints": ["x"]}],
        [{"Name": "nova", "Type": "compute"}],
    ],
)
def test_catalog_list_unexpected_endpoints_use_generic_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: Any
) -> None:
    _setup(tmp_path, monkeypatch, data)
    result = _invoke("catalog", "list")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0].split() == list(data[0])


def test_catalog_flattening_only_for_catalog_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(tmp_path, monkeypatch, _CATALOG)
    lines = _invoke("server", "list").stdout.splitlines()
    assert lines[0].split() == ["Name", "Type", "Endpoints"]
    assert "id=0a1b2c3d4e5f40718293a4b5c6d7e8f0" in lines[1]


def test_endpoint_and_catalog_lists_stay_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [{"ID": f"e{i:03d}", "URL": f"https://192.0.2.{i % 250}:13000/v3"} for i in range(100)]
    _setup(tmp_path, monkeypatch, rows)
    lines = _invoke("endpoint", "list").stdout.splitlines()
    assert len(lines) == OS_MAX_ROWS + 1
    assert lines[-1] == f"... {100 - (OS_MAX_ROWS - 1)} more"
    services = [
        {"Name": f"s{i:03d}", "Type": "t", "Endpoints": [{"interface": "public", "url": "u"}]}
        for i in range(600)
    ]
    _setup(tmp_path, monkeypatch, services)
    lines = _invoke("catalog", "list").stdout.splitlines()
    assert lines[0].split() == ["Name", "Type", "Endpoints"]
    assert lines[-1] == cli.OS_LIST_NOT_READ_LINE
    data = json.loads(_invoke("catalog", "list", "--json").stdout)
    assert data["truncated"] is True and len(data["items"]) == 500
    url = "https://overcloud.example.test:13000/" + "p" * 1000
    _setup(tmp_path, monkeypatch, [{"ID": "e1", "URL": url}])
    row = _invoke("endpoint", "list").stdout.splitlines()[1]
    assert row.endswith("...")
    assert len(row.split()[1]) == MAX_VALUE_LEN


@pytest.mark.parametrize(
    "args",
    [
        ["endpoint", "show", "EchoMarkerZq7"],
        ["catalog", "show", "EchoMarkerZq7"],
        ["endpoint", "delete", "EchoMarkerZq7"],
        ["endpoint", "set", "--url", "https://x.example.test", "EchoMarkerZq7"],
        ["endpoint", "create", "EchoMarkerZq7", "public", "https://x.example.test"],
        ["service", "list"],
        ["region", "list"],
        ["catalog", "list", "--os-token", "EchoMarkerZq7"],
    ],
)
def test_endpoint_catalog_other_actions_refused_before_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    fake = _setup_default(tmp_path, monkeypatch, [])
    result = _invoke(*args)
    assert result.exit_code == ERROR_EXIT
    assert fake.inproc_calls == [] and fake.calls == []
    assert "EchoMarkerZq7" not in _single_stderr_line(result)


ENDPOINTS_URL = KEYSTONE + "/v3/endpoints"
SERVICE_URL = KEYSTONE + "/v3/services/s1"


def _reading_shell(
    transport: FakeTransport, rec: InprocRecorder, urls: Tuple[str, ...], output: bytes
) -> type:
    """Fake OpenStackShell: GET each of ``urls`` on its session, print ``output``."""

    class Shell(make_base(transport, rec)):  # type: ignore[misc]
        def take_action(self, argv: List[str]) -> int:
            rec.took_action = True
            for url in urls:
                self.client_manager.session.request(url, "GET")
            self.stdout.write(output.decode("utf-8"))
            return 0

    return Shell


@E2E_WARNINGS
@pytest.mark.parametrize("extra", [[], ["--json"]])
def test_e2e_real_inprocess_endpoint_list_reads_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: List[str]
) -> None:
    fake = _setup_default(tmp_path, monkeypatch)
    transport, rec = FakeTransport(), InprocRecorder()
    base = _reading_shell(transport, rec, (ENDPOINTS_URL, SERVICE_URL), _ENDPOINTS)
    _real_inprocess(monkeypatch, base)
    result = _invoke("endpoint", "list", *extra)
    assert result.exit_code == 0, result.output
    assert rec.argv == [
        "--os-cloud",
        "lab-reader",
        "--os-region-name",
        "regionOne",
        "endpoint",
        "list",
        "-f",
        "json",
    ]
    assert transport.seen[0] == ("POST", TOKEN_URL)
    assert ("GET", ENDPOINTS_URL) in transport.seen
    assert ("GET", SERVICE_URL) in transport.seen
    assert {method for method, _url in transport.seen} <= {"GET", "HEAD", "POST"}
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert "http://192.0.2.10:8774/v2.1" in result.stdout
    _assert_no_ep_secret(result)
    assert fake.calls == [] and fake.resolves == 0


@E2E_WARNINGS
def test_e2e_real_inprocess_catalog_list_needs_only_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_default(tmp_path, monkeypatch)
    transport, rec = FakeTransport(), InprocRecorder()
    base = _reading_shell(transport, rec, (), _CATALOG)
    _real_inprocess(monkeypatch, base)
    result = _invoke("catalog", "list")
    assert result.exit_code == 0, result.output
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert all(method in ("GET", "HEAD") for method, url in transport.seen if url != TOKEN_URL)
    assert "public=https://overcloud.example.test:13774/v2.1" in result.stdout
    _assert_no_ep_secret(result)


@E2E_WARNINGS
@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
def test_e2e_real_inprocess_endpoint_write_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    _setup_default(tmp_path, monkeypatch)
    transport, rec = FakeTransport(), InprocRecorder()
    url = ENDPOINTS_URL + ("" if method == "POST" else "/e1")
    base = make_base(transport, rec, requests=(("GET", ENDPOINTS_URL), (method, url)))
    _real_inprocess(monkeypatch, base)
    result = _invoke("endpoint", "list")
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert _single_stderr_line(result) == f"ostack: {HTTP_GUARD_REFUSED}"
    assert transport.writes() == [("POST", TOKEN_URL)]
    assert all(u != url for m, u in transport.seen if m == method)
