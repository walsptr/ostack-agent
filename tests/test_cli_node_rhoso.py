"""Tests for `ostack node` on RHOSO (EDPM nodes) with fake ssh and oc runners.

No real ssh or oc: ``cli.rhoso_adapter_factory`` is replaced by a
RhosoAdapter whose ssh runner returns tests/fixtures/rhosp/checks/ output
and whose oc runner must never run.
"""

from pathlib import Path
from typing import Any, List

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import ERROR_EXIT, NODE_RHOSO_NOT_EDPM, app
from ostack_agent.detect import Detection
from ostack_agent.platform.rhoso import RhosoAdapter
from ostack_agent.platform.rhosp import NODE_CHECKS, RhospAdapter, RunResult

runner = CliRunner()

CHECKS = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "checks"
EDPM = "edpm-compute-0"
OCP = "ocp-EVIL-master-7"

NODES = f"""\
ssh_user: ostack-ro
nodes:
  - name: {EDPM}
    address: 192.0.2.31
    roles: [edpm]
  - name: {OCP}
    address: 192.0.2.41
    roles: [controller]
"""


class FakeSsh:
    def __init__(self) -> None:
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        self.calls.append(argv)
        name = argv[-1].split(" ")[1]
        return RunResult(0, (CHECKS / f"{name}.txt").read_bytes(), b"")


def _no_oc(argv: List[str]) -> RunResult:
    raise AssertionError("oc must not run for ostack node")


def _must_not_be_called(cfg: Any) -> Any:
    raise AssertionError("adapter factory must not be called")


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))


def _setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> FakeSsh:
    """Config for ``mode`` (explicit rhoso, or auto detected as rhoso); fake runners."""
    if mode == "explicit":
        _config(tmp_path, monkeypatch, "platform: rhoso\n" + NODES)
        found = Detection(platform="rhosp", source="detected", version="17.1")
    else:
        _config(tmp_path, monkeypatch, "platform: auto\n" + NODES)
        found = Detection(platform="rhoso", source="detected", version="18.0.3")
    monkeypatch.setattr(cli, "platform_detector", lambda cfg: found)
    fake = FakeSsh()
    monkeypatch.setattr(
        cli,
        "rhoso_adapter_factory",
        lambda cfg: RhosoAdapter(runner=_no_oc, config=cfg, ssh_runner=fake),
    )
    monkeypatch.setattr(cli, "rhosp_adapter_factory", _must_not_be_called)
    return fake


def _rhosp_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, check: str, flags: List[str]
) -> str:
    _config(tmp_path, monkeypatch, "platform: rhosp\n" + NODES)
    fake = FakeSsh()
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    result = runner.invoke(app, ["node", EDPM, check, *flags])
    assert result.exit_code == 0, result.output
    return result.stdout


@pytest.mark.parametrize("mode", ["explicit", "auto"])
@pytest.mark.parametrize("check", NODE_CHECKS)
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_edpm_node_check_routed_to_rhoso(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, check: str, flags: List[str]
) -> None:
    fake = _setup(tmp_path, monkeypatch, mode)
    result = runner.invoke(app, ["node", EDPM, check, *flags])
    assert result.exit_code == 0, result.output
    assert [argv[-3:] for argv in fake.calls] == [["--", "192.0.2.31", f"check {check}"]]
    if not flags:
        assert result.stdout.startswith(f"node: {EDPM} | check: {check}\n")
    # Same text / JSON format as RHOSP for the same node and output.
    monkeypatch.undo()
    assert result.stdout == _rhosp_output(tmp_path, monkeypatch, check, flags)


@pytest.mark.parametrize("mode", ["explicit", "auto"])
@pytest.mark.parametrize("flags", [[], ["--json"]])
def test_non_edpm_node_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, flags: List[str]
) -> None:
    fake = _setup(tmp_path, monkeypatch, mode)
    result = runner.invoke(app, ["node", OCP, "uptime", *flags])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {NODE_RHOSO_NOT_EDPM}\n"
    assert NODE_RHOSO_NOT_EDPM == "ostack node: node is not an EDPM node (role 'edpm') for rhoso"
    assert OCP not in result.output
    assert fake.calls == []


@pytest.mark.parametrize("mode", ["explicit", "auto"])
def test_unknown_node_not_echoed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    fake = _setup(tmp_path, monkeypatch, mode)
    monkeypatch.setattr(cli, "rhoso_adapter_factory", _must_not_be_called)
    result = runner.invoke(app, ["node", "evil-INPUT-zz9", "df"])
    assert result.exit_code == ERROR_EXIT
    assert "unknown node" in result.stderr
    assert "evil-INPUT-zz9" not in result.output
    assert fake.calls == []


def test_no_nodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: rhoso\n")
    monkeypatch.setattr(cli, "rhoso_adapter_factory", _must_not_be_called)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", _must_not_be_called)
    result = runner.invoke(app, ["node", EDPM, "df"])
    assert result.exit_code == ERROR_EXIT
    assert "no nodes configured" in result.stderr


def test_unknown_check_rejected_before_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    monkeypatch.setattr(cli, "rhoso_adapter_factory", _must_not_be_called)
    result = runner.invoke(app, ["node", EDPM, "evil-CHECK-zz9"])
    assert result.exit_code == ERROR_EXIT
    assert "unknown check" in result.stderr
    assert "evil-CHECK-zz9" not in result.output
    assert "missing.yaml" not in result.output


def test_default_factory_passes_config() -> None:
    cfg = cli.Config(platform="rhoso")
    adapter = cli._default_rhoso_adapter(cfg)
    assert isinstance(adapter, RhosoAdapter)
    assert adapter._config is cfg


def test_help_no_longer_says_unsupported() -> None:
    result = runner.invoke(app, ["node", "--help"])
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "not supported" not in text.lower()
    assert "edpm" in text.lower()


def test_readme_documents_edpm_node_checks() -> None:
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    start = readme.index("### `ostack node` on RHOSO (EDPM)")
    section = readme[start : readme.index("\n### ", start + 1)]
    text = " ".join(section.split())
    assert "roles: [edpm]" in section
    assert "Not verified in a lab" in text
    assert "node-wrapper/INSTALL.md" in text
    assert NODE_RHOSO_NOT_EDPM in text
    assert "ostack node: not supported for rhoso" not in readme
    # Only documentation addresses and names (RFC 5737 / example.test).
    for address in ("192.0.2.31", "edpm-compute-1.example.test"):
        assert address in section
