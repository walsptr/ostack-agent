"""Tests for the `ostack os` list limit (R4-e4b): fake runners only, no real openstack."""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from typer.testing import CliRunner

from ostack_agent import cli, osc
from ostack_agent.cli import ERROR_EXIT, OS_LIST_NOT_READ_LINE, OS_MAX_ROWS, app, os_commands_help
from ostack_agent.config import Config
from ostack_agent.osc import (
    LIMIT_LIST_COMMANDS,
    LIMIT_MESSAGE,
    OS_LIST_LIMIT,
    OscError,
    RunResult,
    run_openstack,
)
from ostack_agent.readonly import OPENSTACK_ALLOWED
from tests.osc_pin import reader_roles, use_clouds_home

BIN = "/opt/osc-venv/bin/openstack"
SID = "3f2a1c4e-5b6d-4e7f-8a9b-0c1d2e3f4a5b"
MARK = "LIMITMARK-77z"
CLI_CFG = Config(cloud="lab-reader", region="regionOne", openstack_cli=BIN)
DEFAULT_CFG = Config(cloud="lab-reader", region="regionOne")
ADDED = ["--limit", str(OS_LIST_LIMIT + 1)]
EXPECTED_LIMIT_COMMANDS = {
    ("server", "list"),
    ("flavor", "list"),
    ("image", "list"),
    ("volume", "list"),
    ("volume", "snapshot", "list"),
    ("volume", "backup", "list"),
}

runner = CliRunner()


@pytest.fixture(autouse=True)
def _clouds_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return use_clouds_home(tmp_path, monkeypatch)


class Recorder:
    """Records the subprocess, in-process, resolve and role check calls."""

    def __init__(self, stdout: bytes = b"[]") -> None:
        self.result = RunResult(0, stdout, b"")
        self.sub: List[List[str]] = []
        self.inproc: List[Tuple[List[str], Optional[str], Optional[str]]] = []
        self.resolves = 0
        self.role_checks = 0

    def runner(self, argv: List[str], env: Dict[str, str]) -> RunResult:
        self.sub.append(list(argv))
        return self.result

    def resolve(self, cfg: Config) -> str:
        self.resolves += 1
        return BIN

    def inprocess(self, args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
        self.inproc.append((list(args), cloud, region))
        return self.result

    def role_check(self, cfg: Config, clouds: Any) -> Any:
        self.role_checks += 1
        return reader_roles(cfg, clouds)

    def run(self, cfg: Config, args: List[str]) -> Any:
        return run_openstack(
            cfg,
            args,
            runner=self.runner,
            resolve=self.resolve,
            inprocess=self.inprocess,
            role_check=self.role_check,
        )

    def nothing_ran(self) -> bool:
        return (self.sub, self.inproc, self.resolves, self.role_checks) == ([], [], 0, 0)


# --------------------------------------------------------------------------
# 1. Constants
# --------------------------------------------------------------------------


def test_limit_equals_info_list_fetch() -> None:
    assert OS_LIST_LIMIT == 500 == cli.MAX_LIST_FETCH


def test_limit_commands_table_is_fixed_and_allowed() -> None:
    assert set(LIMIT_LIST_COMMANDS) == EXPECTED_LIMIT_COMMANDS
    assert LIMIT_LIST_COMMANDS <= OPENSTACK_ALLOWED


def test_no_limit_command_is_a_prefix_of_another_allowed_command() -> None:
    for command in LIMIT_LIST_COMMANDS:
        longer = [c for c in OPENSTACK_ALLOWED if c != command and c[: len(command)] == command]
        assert longer == []


def test_osc_does_not_import_cli() -> None:
    source = Path(osc.__file__).read_text(encoding="utf-8")
    assert "ostack_agent.cli" not in source
    assert "from ostack_agent import cli" not in source


# --------------------------------------------------------------------------
# 2. User limit option
# --------------------------------------------------------------------------

VALID = [
    ["--limit", "1"],
    ["--limit", "500"],
    ["--limit=37"],
    ["--li", "5"],
    ["--lim=5"],
    ["--limi", "500"],
    ["--LIMIT", "10"],
]


@pytest.mark.parametrize("cfg", [CLI_CFG, DEFAULT_CFG], ids=["subprocess", "inprocess"])
@pytest.mark.parametrize("opt", VALID, ids=" ".join)
def test_valid_user_limit_is_kept_and_nothing_added(cfg: Config, opt: List[str]) -> None:
    rec = Recorder()
    rec.run(cfg, ["server", "list", *opt])
    if cfg.openstack_cli:
        assert rec.sub == [[BIN, "server", "list", *opt, "-f", "json"]]
    else:
        assert rec.inproc == [(["server", "list", *opt], "lab-reader", "regionOne")]


INVALID = [
    ["--limit", "-1"],
    ["--limit", "0"],
    ["--limit", "501"],
    ["--limit", "9999999"],
    ["--limit", MARK],
    ["--limit", "5.0"],
    ["--limit", " 5"],
    ["--limit", "+5"],
    ["--limit", "٥"],
    ["--limit", ""],
    ["--limit"],
    ["--limit="],
    [f"--limit={MARK}"],
    ["--li=0"],
    ["--limit", "5", "--limit", "5"],
    ["--limit=5", "--li", "6"],
]


@pytest.mark.parametrize("cfg", [CLI_CFG, DEFAULT_CFG], ids=["subprocess", "inprocess"])
@pytest.mark.parametrize("command", [["server", "list"], ["network", "list"]], ids=" ".join)
@pytest.mark.parametrize("opt", INVALID, ids=repr)
def test_invalid_user_limit_refused_before_anything_runs(
    cfg: Config, command: List[str], opt: List[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def pin(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("no pin before the limit check", pytrace=False)

    monkeypatch.setattr(osc, "pin_clouds_files", pin)
    rec = Recorder()
    with pytest.raises(OscError) as exc:
        rec.run(cfg, [*command, *opt])
    assert str(exc.value) == LIMIT_MESSAGE == "--limit must be between 1 and 500"
    assert MARK not in str(exc.value)
    assert rec.nothing_ran()


@pytest.mark.parametrize("opt", [["--l", "9"], ["--limits", "9"], ["--lime", "9"], ["-l", "9"]])
def test_other_options_are_not_limit_options(opt: List[str]) -> None:
    assert not any(osc._is_limit_option(arg) for arg in opt)


def test_limit_check_runs_after_guard_format_and_cloud() -> None:
    rec = Recorder()
    with pytest.raises(OscError) as exc:
        rec.run(Config(openstack_cli=BIN), ["server", "list", "--limit", "0"])
    assert str(exc.value) == osc.NO_CLOUD_MESSAGE
    with pytest.raises(OscError) as exc:
        rec.run(CLI_CFG, ["server", "list", "--limit", "0", "-f", "yaml"])
    assert str(exc.value) == osc.FORMAT_OPTION_MESSAGE
    assert rec.nothing_ran()


# --------------------------------------------------------------------------
# 3. Default limit added
# --------------------------------------------------------------------------


def _allowed_args() -> List[List[str]]:
    out = []
    for command in sorted(OPENSTACK_ALLOWED):
        args = list(command)
        if command[-1] == "show":
            args.append(SID)
        out.append(args)
    return out


@pytest.mark.parametrize("cfg", [CLI_CFG, DEFAULT_CFG], ids=["subprocess", "inprocess"])
@pytest.mark.parametrize("args", _allowed_args(), ids=" ".join)
def test_limit_added_only_to_the_fixed_table(cfg: Config, args: List[str]) -> None:
    rec = Recorder()
    rec.run(cfg, args)
    command = tuple(args[:-1]) if args[-1] == SID else tuple(args)
    expected = [*args, *ADDED] if command in LIMIT_LIST_COMMANDS else args
    if cfg.openstack_cli:
        assert rec.sub == [[BIN, *expected, "-f", "json"]]
    else:
        assert rec.inproc == [(expected, "lab-reader", "regionOne")]


@pytest.mark.parametrize("cfg", [CLI_CFG, DEFAULT_CFG], ids=["subprocess", "inprocess"])
@pytest.mark.parametrize("resource", ["server", "volume"])
def test_all_projects_reaches_runner_with_limit(cfg: Config, resource: str) -> None:
    rec = Recorder()
    rec.run(cfg, [resource, "list", "--all-projects", "--long"])
    expected = [resource, "list", "--all-projects", "--long", *ADDED]
    if cfg.openstack_cli:
        assert rec.sub == [[BIN, *expected, "-f", "json"]]
    else:
        assert rec.inproc == [(expected, "lab-reader", "regionOne")]


def test_paging_marker_passes_through_with_limit() -> None:
    rec = Recorder()
    rec.run(DEFAULT_CFG, ["image", "list", "--marker", SID, "--limit", "50"])
    assert rec.inproc == [
        (["image", "list", "--marker", SID, "--limit", "50"], "lab-reader", "regionOne")
    ]


def test_run_argv_is_guarded_again(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[List[str]] = []
    real = osc.check_openstack_argv

    def spy(argv: Any) -> None:
        seen.append(list(argv))
        real(argv)

    monkeypatch.setattr(osc, "check_openstack_argv", spy)
    Recorder().run(DEFAULT_CFG, ["server", "list"])
    assert seen[-1] == ["server", "list", *ADDED]


# --------------------------------------------------------------------------
# 4. Bounded result in `ostack os`
# --------------------------------------------------------------------------

CONFIGS = {
    "subprocess": f"platform: rhosp\ncloud: lab-reader\nregion: regionOne\nopenstack_cli: {BIN}\n",
    "inprocess": "platform: rhosp\ncloud: lab-reader\nregion: regionOne\n",
}


def _items(count: int) -> List[Dict[str, str]]:
    return [{"ID": f"id-{i:05d}", "Name": f"vm-{i}"} for i in range(count)]


def _cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, data: Any, *args: str
) -> Tuple[Any, Recorder]:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(CONFIGS[path], encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    rec = Recorder(json.dumps(data).encode("utf-8"))
    monkeypatch.setattr(cli, "osc_runner", rec.runner)
    monkeypatch.setattr(cli, "osc_resolve", rec.resolve)
    monkeypatch.setattr(cli, "osc_inprocess_runner", rec.inprocess)
    monkeypatch.setattr(cli, "osc_role_check", rec.role_check)
    return runner.invoke(app, ["os", *args]), rec


@pytest.mark.parametrize("path", sorted(CONFIGS))
@pytest.mark.parametrize("count", [0, 1, 499, 500])
def test_list_up_to_limit_json_is_plain_array(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, count: int
) -> None:
    result, _ = _cli(tmp_path, monkeypatch, path, _items(count), "server", "list", "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == _items(count)


@pytest.mark.parametrize("path", sorted(CONFIGS))
@pytest.mark.parametrize("count", [501, 1200])
def test_list_over_limit_json_is_cut_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, count: int
) -> None:
    result, _ = _cli(tmp_path, monkeypatch, path, _items(count), "server", "list", "--json")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data == {"items": _items(500), "truncated": True, "limit": 500}


@pytest.mark.parametrize("path", sorted(CONFIGS))
def test_list_over_limit_text_adds_fixed_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    result, _ = _cli(tmp_path, monkeypatch, path, _items(501), "network", "list")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert (
        lines[-1]
        == OS_LIST_NOT_READ_LINE
        == (
            "... more items not read (limit 500); narrow the query (--limit, --marker, filters)"
            " or show one by ID or name"
        )
    )
    # Header + at most OS_MAX_ROWS rows (marker included) + the fixed line.
    assert len(lines) <= 1 + OS_MAX_ROWS + 1
    assert OS_LIST_NOT_READ_LINE not in result.stdout.splitlines()[:-1]


@pytest.mark.parametrize("path", sorted(CONFIGS))
def test_list_at_limit_text_has_no_fixed_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    result, _ = _cli(tmp_path, monkeypatch, path, _items(500), "server", "list")
    assert result.exit_code == 0, result.output
    assert OS_LIST_NOT_READ_LINE not in result.stdout


@pytest.mark.parametrize("path", sorted(CONFIGS))
def test_show_mapping_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    record = {f"k{i}": i for i in range(600)}
    result, _ = _cli(tmp_path, monkeypatch, path, record, "server", "show", SID, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == record


@pytest.mark.parametrize("path", sorted(CONFIGS))
def test_cli_invalid_limit_exit_1_nothing_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    result, rec = _cli(tmp_path, monkeypatch, path, [], "server", "list", "--limit", MARK)
    assert result.exit_code == ERROR_EXIT == 1
    assert MARK not in result.output
    assert LIMIT_MESSAGE in result.stderr
    assert rec.nothing_ran()


# --------------------------------------------------------------------------
# 5. Help
# --------------------------------------------------------------------------


def test_help_mentions_limit_marker_and_all_projects() -> None:
    text = os_commands_help()
    assert "--limit N must be 1..500" in text
    assert "--limit 501 is added" in text
    for command in LIMIT_LIST_COMMANDS:
        assert " ".join(command) in text
    assert "--marker" in text
    assert "server list and volume list take" in text
    assert "--all-projects" in text
    assert '{"items": [...], "truncated": true, "limit": 500}' in text
