from typing import List

import pytest
from typer.testing import CliRunner

from ostack_agent import __version__
from ostack_agent.cli import NOT_IMPLEMENTED_EXIT, app

runner = CliRunner()

COMMANDS = ["detect", "info", "events", "logs", "cp-health", "node"]

STUB_INVOCATIONS = [
    ["detect"],
    ["info", "hypervisor"],
    ["info", "port", "00000000-0000-0000-0000-000000000001"],
    ["events", "server", "00000000-0000-0000-0000-000000000001"],
    ["logs", "nova-compute"],
    ["logs", "nova-compute", "--req-id", "req-1234", "--since", "2h", "--node", "compute-0"],
    ["cp-health"],
    ["node", "controller-0", "pcs-status"],
]


def test_help_lists_all_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    for cmd in COMMANDS:
        assert cmd in result.output


def test_no_args_shows_help() -> None:
    result = runner.invoke(app, [])
    assert "Usage" in result.output


def test_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


@pytest.mark.parametrize("args", STUB_INVOCATIONS)
def test_stub_not_implemented(args: List[str]) -> None:
    result = runner.invoke(app, args)
    assert result.exit_code == NOT_IMPLEMENTED_EXIT
    assert result.exit_code != 0
    assert "not implemented yet" in result.output


@pytest.mark.parametrize("args", STUB_INVOCATIONS)
def test_stub_accepts_json(args: List[str]) -> None:
    result = runner.invoke(app, args + ["--json"])
    assert result.exit_code == NOT_IMPLEMENTED_EXIT
    assert "not implemented yet" in result.output


def test_events_rejects_unknown_kind() -> None:
    result = runner.invoke(app, ["events", "network", "some-id"])
    assert result.exit_code != 0
    assert "not implemented yet" not in result.output


def test_node_requires_check() -> None:
    result = runner.invoke(app, ["node", "controller-0"])
    assert result.exit_code != 0
    assert "not implemented yet" not in result.output
