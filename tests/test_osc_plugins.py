"""Fixed "plugin not installed" line for plugin-backed `ostack os` commands (M5.5 R4-3a).

The in-process path asks a probe (injectable; default: entry points of the
``openstack.cli.extension`` group in the installed metadata) before the
shell is built. The subprocess path (``openstack_cli``) is unchanged.
"""

import ast
import json
import sys
from pathlib import Path
from typing import Any, List, Optional

import pytest
from typer.testing import CliRunner

from ostack_agent import cli, osc, osc_inprocess
from ostack_agent.agent.tools import ToolResult, run_ostack
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.osc import (
    PLUGIN_COMMANDS,
    PLUGIN_ENTRY_POINT_GROUP,
    PLUGIN_ENTRY_POINTS,
    OscError,
    RunResult,
    plugin_for,
    plugin_missing_message,
)
from ostack_agent.osc_inprocess import plugin_installed, run_inprocess
from ostack_agent.readonly import OPENSTACK_COMMANDS
from tests.osc_pin import use_clouds_home

runner = CliRunner()

PLUGIN_PREFIXES = ("resource provider", "trait", "loadbalancer", "stack")
PACKAGES = ("osc-placement", "python-octaviaclient", "python-heatclient")
CONFIG_DEFAULT = "platform: rhosp\ncloud: lab-reader\nregion: regionOne\n"
CONFIG_CLI = (
    "platform: rhosp\ncloud: lab-reader\nregion: regionOne\n"
    "openstack_cli: /opt/osc-venv/bin/openstack\n"
)


def _plugin_argv(resource: str, actions: tuple) -> List[str]:  # type: ignore[type-arg]
    action = actions[0]
    return [*resource.split(), action] + (["x1"] if action == "show" else [])


ALL_PLUGIN_COMMANDS = [
    _plugin_argv(resource, actions)
    for resource, actions in OPENSTACK_COMMANDS
    if resource.split()[0] in {"resource", "trait", "loadbalancer", "stack"}
]
CORE_COMMANDS = [
    _plugin_argv(resource, actions)
    for resource, actions in OPENSTACK_COMMANDS
    if resource.split()[0] not in {"resource", "trait", "loadbalancer", "stack"}
]


# --------------------------------------------------------------------------
# 1. Table and plugin_for (pure)
# --------------------------------------------------------------------------


def test_table_matches_task() -> None:
    assert dict(PLUGIN_COMMANDS) == {
        "resource provider": ("osc-placement", "placement"),
        "trait": ("osc-placement", "placement"),
        "loadbalancer": ("python-octaviaclient", "load_balancer"),
        "stack": ("python-heatclient", "orchestration"),
    }
    assert PLUGIN_ENTRY_POINT_GROUP == "openstack.cli.extension"
    assert PLUGIN_ENTRY_POINTS == {
        "osc-placement": "placement",
        "python-octaviaclient": "load_balancer",
        "python-heatclient": "orchestration",
    }


def test_drift_every_table_key_is_an_allowed_resource() -> None:
    resources = {resource for resource, _actions in OPENSTACK_COMMANDS}
    for prefix, _value in PLUGIN_COMMANDS:
        assert prefix in resources


def test_drift_every_plugin_resource_is_covered() -> None:
    covered = 0
    for resource, actions in OPENSTACK_COMMANDS:
        if resource.startswith(PLUGIN_PREFIXES):
            for action in actions:
                assert plugin_for([*resource.split(), action]) in PACKAGES, resource
            covered += 1
    # resource provider x4, trait, loadbalancer x5, stack x3
    assert covered == 13


@pytest.mark.parametrize(
    "argv,package",
    [
        (["resource", "provider", "list"], "osc-placement"),
        (["resource", "provider", "usage", "show", "x1"], "osc-placement"),
        (["resource", "provider", "inventory", "list", "x1"], "osc-placement"),
        (["resource", "provider", "trait", "list", "x1"], "osc-placement"),
        (["trait", "list"], "osc-placement"),
        (["loadbalancer", "list"], "python-octaviaclient"),
        (["loadbalancer", "pool", "show", "x1"], "python-octaviaclient"),
        (["stack", "list"], "python-heatclient"),
        (["stack", "event", "list", "s1"], "python-heatclient"),
    ],
)
def test_plugin_for_longest_prefix(argv: List[str], package: str) -> None:
    assert plugin_for(argv) == package
    assert plugin_for(tuple(argv)) == package


def test_longest_prefix_order() -> None:
    lengths = [len(prefix) for prefix, _package in osc._PLUGIN_MATCH_ORDER]
    assert lengths == sorted(lengths, reverse=True)


@pytest.mark.parametrize("argv", CORE_COMMANDS)
def test_core_commands_have_no_plugin(argv: List[str]) -> None:
    assert plugin_for(argv) is None


@pytest.mark.parametrize("argv", [["endpoint", "list"], ["catalog", "list"]])
def test_endpoint_and_catalog_list_are_core_commands(argv: List[str]) -> None:
    # R4-13: python-openstackclient core (identity v3), no plugin probe.
    assert argv in CORE_COMMANDS
    assert plugin_for(argv) is None
    assert plugin_for([*argv, "--long"]) is None


@pytest.mark.parametrize(
    "argv",
    [[], ["resource"], ["resource", "list"], ["stacks", "list"], ["server", "stack"], ["Stack"]],
)
def test_plugin_for_needs_whole_words(argv: List[str]) -> None:
    assert plugin_for(argv) is None


def test_message_only_for_table_packages() -> None:
    for package in PACKAGES:
        assert plugin_missing_message(package) == f"openstack plugin not installed: {package}"
    with pytest.raises(ValueError):
        plugin_missing_message("evil-pkg")


# --------------------------------------------------------------------------
# 2. run_inprocess: probe before the shell, only for plugin commands
# --------------------------------------------------------------------------


class Probe:
    def __init__(self, answer: Any = True) -> None:
        self.answer = answer
        self.calls: List[str] = []

    def __call__(self, package: str) -> Any:
        self.calls.append(package)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


def _no_shell() -> Any:
    pytest.fail("the shell was built")


@pytest.mark.parametrize("argv", ALL_PLUGIN_COMMANDS)
@pytest.mark.parametrize("answer", [False, None, 1, "yes"])
def test_missing_plugin_never_builds_shell(argv: List[str], answer: Any) -> None:
    probe = Probe(answer)
    with pytest.raises(OscError) as excinfo:
        run_inprocess(argv, "reader", None, shell_factory=_no_shell, plugin_available=probe)
    package = plugin_for(argv)
    assert probe.calls == [package]
    assert str(excinfo.value) == f"openstack plugin not installed: {package}"


def test_missing_plugin_message_never_echoes_argv() -> None:
    probe = Probe(False)
    argv = ["stack", "list", "--property", "LEAKMARK9"]
    with pytest.raises(OscError) as excinfo:
        run_inprocess(argv, "reader", "regionOne", shell_factory=_no_shell, plugin_available=probe)
    assert str(excinfo.value) == "openstack plugin not installed: python-heatclient"
    assert "LEAKMARK9" not in str(excinfo.value)


def test_missing_plugin_does_not_take_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    class Lock:
        def __enter__(self) -> None:
            pytest.fail("lock taken")

        def __exit__(self, *exc: Any) -> None:  # pragma: no cover
            return None

    monkeypatch.setattr(osc_inprocess, "_RUN_LOCK", Lock())
    with pytest.raises(OscError):
        run_inprocess(
            ["trait", "list"],
            "reader",
            None,
            shell_factory=_no_shell,
            plugin_available=Probe(False),
        )


def test_installed_plugin_runs_shell() -> None:
    probe = Probe(True)
    built: List[bool] = []

    class Shell:
        def __init__(self) -> None:
            built.append(True)

        def run(self, argv: List[str]) -> int:
            return 0

    result = run_inprocess(
        ["loadbalancer", "list"],
        "reader",
        None,
        shell_factory=lambda: Shell,
        plugin_available=probe,
    )
    assert result.returncode == 0
    assert probe.calls == ["python-octaviaclient"] and built == [True]


@pytest.mark.parametrize("argv", CORE_COMMANDS)
def test_core_commands_never_probe(argv: List[str]) -> None:
    probe = Probe(False)

    class Shell:
        def run(self, argv: List[str]) -> int:
            return 0

    result = run_inprocess(
        argv, "reader", None, shell_factory=lambda: Shell, plugin_available=probe
    )
    assert result.returncode == 0
    assert probe.calls == []


@pytest.mark.parametrize(
    "args,cloud,region",
    [
        (["stack", "create", "s1"], "reader", None),
        (["stack", "list", "-f", "table"], "reader", None),
        (["stack", "list"], None, None),
        (["stack", "list"], "reader", "-x"),
    ],
)
def test_guards_run_before_probe(args: List[str], cloud: Any, region: Any) -> None:
    probe = Probe(False)
    with pytest.raises(Exception) as excinfo:
        run_inprocess(args, cloud, region, shell_factory=_no_shell, plugin_available=probe)
    assert "plugin" not in str(excinfo.value)
    assert probe.calls == []


# --------------------------------------------------------------------------
# 3. Default probe: importlib.metadata only, fail closed
# --------------------------------------------------------------------------


class FakeEntryPoint:
    def __init__(self, name: str) -> None:
        self.name = name

    def load(self) -> Any:  # pragma: no cover - must never be called
        pytest.fail("plugin module imported")


class SelectableEntryPoints:
    """Python >= 3.10 shape: ``entry_points().select(group=...)``."""

    def __init__(self, groups: dict) -> None:  # type: ignore[type-arg]
        self.groups = groups
        self.selected: List[str] = []

    def select(self, *, group: str) -> List[FakeEntryPoint]:
        self.selected.append(group)
        return self.groups.get(group, [])


def _fake_metadata(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    def entry_points() -> Any:
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(osc_inprocess.importlib.metadata, "entry_points", entry_points)


GROUPS = {
    PLUGIN_ENTRY_POINT_GROUP: [FakeEntryPoint("placement"), FakeEntryPoint("orchestration")],
    "openstack.load_balancer.v2": [FakeEntryPoint("load_balancer")],
}


@pytest.mark.parametrize("shape", ["dict", "select"])
def test_default_probe_present_and_absent(monkeypatch: pytest.MonkeyPatch, shape: str) -> None:
    value = dict(GROUPS) if shape == "dict" else SelectableEntryPoints(GROUPS)
    _fake_metadata(monkeypatch, value)
    assert plugin_installed("osc-placement") is True
    assert plugin_installed("python-heatclient") is True
    # load_balancer only in another group: not installed as an OSC extension.
    assert plugin_installed("python-octaviaclient") is False
    assert plugin_installed("unknown-package") is False
    if shape == "select":
        assert set(value.selected) == {PLUGIN_ENTRY_POINT_GROUP}  # type: ignore[union-attr]


@pytest.mark.parametrize(
    "value",
    [
        RuntimeError("broken metadata"),
        ImportError("x"),
        {PLUGIN_ENTRY_POINT_GROUP: None},
        {PLUGIN_ENTRY_POINT_GROUP: [object()]},
        object(),
        None,
    ],
)
def test_default_probe_fails_closed(monkeypatch: pytest.MonkeyPatch, value: Any) -> None:
    _fake_metadata(monkeypatch, value)
    for package in PACKAGES:
        assert plugin_installed(package) is False


def test_default_probe_used_by_run_inprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_metadata(monkeypatch, {})
    with pytest.raises(OscError) as excinfo:
        run_inprocess(["resource", "provider", "list"], "reader", None, shell_factory=_no_shell)
    assert str(excinfo.value) == "openstack plugin not installed: osc-placement"


def test_default_probe_imports_no_plugin_module(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("osc_placement", "octaviaclient", "heatclient"):
        monkeypatch.setitem(sys.modules, name, None)
    # Real metadata of this environment: must not import any plugin module.
    for package in PACKAGES:
        assert plugin_installed(package) in (True, False)


def test_probe_source_uses_only_metadata() -> None:
    path = Path(osc_inprocess.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    assert "importlib.metadata" in names
    for forbidden in ("osc_placement", "octaviaclient", "heatclient", "stevedore", "subprocess"):
        assert not any(name.split(".")[0] == forbidden for name in names)


# --------------------------------------------------------------------------
# 4. CLI and agent tool: one fixed line, exit 1
# --------------------------------------------------------------------------


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(path))
    use_clouds_home(tmp_path, monkeypatch)


def _real_inprocess_no_plugins(monkeypatch: pytest.MonkeyPatch) -> Probe:
    probe = Probe(False)

    def inprocess(args: List[str], cloud: Optional[str], region: Optional[str]) -> RunResult:
        return run_inprocess(args, cloud, region, shell_factory=_no_shell, plugin_available=probe)

    monkeypatch.setattr(cli, "osc_inprocess_runner", inprocess)
    return probe


CLI_CASES = [
    (["resource", "provider", "list"], "osc-placement"),
    (["loadbalancer", "list"], "python-octaviaclient"),
    (["stack", "list"], "python-heatclient"),
]


@pytest.mark.parametrize("argv,package", CLI_CASES)
def test_cli_missing_plugin_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: List[str], package: str
) -> None:
    _config(tmp_path, monkeypatch, CONFIG_DEFAULT)
    probe = _real_inprocess_no_plugins(monkeypatch)
    result = runner.invoke(app, ["os", *argv])
    assert result.exit_code == ERROR_EXIT == 1
    assert result.stdout == ""
    assert result.stderr == f"ostack: openstack plugin not installed: {package}\n"
    assert probe.calls == [package]


@pytest.mark.parametrize("argv,package", CLI_CASES)
def test_agent_tool_missing_plugin_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, argv: List[str], package: str
) -> None:
    _config(tmp_path, monkeypatch, CONFIG_DEFAULT)
    _real_inprocess_no_plugins(monkeypatch)
    result = run_ostack(["os", *argv])
    assert result == ToolResult(
        exit_code=1, output=f"ostack: openstack plugin not installed: {package}"
    )


def test_openstack_cli_path_never_probes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, CONFIG_CLI)
    probe = _real_inprocess_no_plugins(monkeypatch)
    calls: List[List[str]] = []

    def fake_runner(argv: List[str], env: Any) -> RunResult:
        calls.append(list(argv))
        return RunResult(0, json.dumps([{"ID": "s1"}]).encode(), b"")

    def default_probe(package: str) -> bool:
        pytest.fail("default probe called")

    monkeypatch.setattr(osc_inprocess, "plugin_installed", default_probe)
    monkeypatch.setattr(cli, "osc_runner", fake_runner)
    monkeypatch.setattr(cli, "osc_resolve", lambda cfg: "/opt/osc-venv/bin/openstack")
    monkeypatch.setattr(cli, "osc_role_check", lambda cfg, clouds=None: ("reader",))
    result = runner.invoke(app, ["os", "stack", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert probe.calls == []
    assert len(calls) == 1 and calls[0][1:3] == ["stack", "list"]
