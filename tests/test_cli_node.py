"""Tests for `ostack node` with a fake ssh runner and fixture check output.

No real ssh: ``cli.rhosp_adapter_factory`` is replaced by an adapter whose
runner returns bytes from tests/fixtures/rhosp/checks/ and records every argv.
"""

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.cli import ERROR_EXIT, NODE_MAX_LINES, NODE_RHOSO_NOT_EDPM, app
from ostack_agent.detect import Detection
from ostack_agent.output import MAX_VALUE_LEN
from ostack_agent.platform.rhosp import NODE_CHECKS, RhospAdapter, RunResult

runner = CliRunner()

CHECKS = Path(__file__).resolve().parent / "fixtures" / "rhosp" / "checks"
ADDR0 = "compute-0.example.test"
ADDR1 = "192.0.2.21"
EVIL = "evil-INPUT-zz9"

CONFIG = f"""\
platform: rhosp
ssh_user: ostack-ro
nodes:
  - name: compute-0
    address: {ADDR0}
  - name: compute-1
    address: {ADDR1}
"""


class FakeRunner:
    """Answers ``check <name>`` from the fixture files; records every argv."""

    def __init__(self, override: Any = None) -> None:
        self.override = override
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        assert isinstance(argv, list)
        assert all(isinstance(arg, str) for arg in argv)
        self.calls.append(argv)
        if isinstance(self.override, BaseException):
            raise self.override
        if self.override is not None:
            return self.override
        word, name = argv[-1].split(" ")
        assert word == "check"
        return RunResult(0, (CHECKS / f"{name}.txt").read_bytes(), b"")


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str = CONFIG) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))


def _fake(monkeypatch: pytest.MonkeyPatch, override: Any = None) -> FakeRunner:
    fake = FakeRunner(override)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: RhospAdapter(cfg, runner=fake))
    return fake


@pytest.fixture
def nodes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeRunner:
    _config(tmp_path, monkeypatch)
    return _fake(monkeypatch)


def _invoke(args: List[str]) -> Any:
    return runner.invoke(app, ["node", *args])


def _fixture_lines(check: str) -> List[str]:
    text = (CHECKS / f"{check}.txt").read_text(encoding="utf-8")
    return [" ".join(line.split()) for line in text.splitlines()]


# --------------------------------------------------------------------------
# Success: text and JSON
# --------------------------------------------------------------------------


@pytest.mark.parametrize("check", NODE_CHECKS)
def test_text_output(nodes: FakeRunner, check: str) -> None:
    result = _invoke(["compute-1", check])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    assert lines[0] == f"node: compute-1 | check: {check}"
    assert lines[1:] == _fixture_lines(check)
    assert len(nodes.calls) == 1
    assert nodes.calls[0][-2:] == [ADDR1, f"check {check}"]
    assert nodes.calls[0][0] == "ssh"


@pytest.mark.parametrize("check", NODE_CHECKS)
def test_json_output(nodes: FakeRunner, check: str) -> None:
    result = _invoke(["compute-0", check, "--json"])
    assert result.exit_code == 0, result.output
    data: Dict[str, Any] = json.loads(result.stdout)
    assert data == {"node": "compute-0", "check": check, "lines": _fixture_lines(check)}
    assert nodes.calls[0][-2:] == [ADDR0, f"check {check}"]


def test_df_fixture_content(nodes: FakeRunner) -> None:
    result = _invoke(["compute-0", "df"])
    assert "Filesystem Size Used Avail Use% Mounted on" in result.stdout
    assert "/dev/vda4 96G 61G 36G 63% /" in result.stdout


def test_output_redacted_and_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    data = b"\x1b[31mred\x1b[0m\na\x0bpassword=FAKEpass123 x\ntransport_url=rabbit://u:FAKEpw@h\n"
    _fake(monkeypatch, RunResult(0, data, b""))
    for flag in ([], ["--json"]):
        result = _invoke(["compute-0", "df", *flag])
        assert result.exit_code == 0, result.output
        for secret in ("FAKEpass123", "FAKEpw"):
            assert secret not in result.output
        assert "\x1b" not in result.output and "\x0b" not in result.output
        assert "***" in result.output


def test_text_output_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    data = "".join(f"line {i}\n" for i in range(150)).encode()
    _fake(monkeypatch, RunResult(0, data, b""))
    lines = _invoke(["compute-0", "df"]).stdout.splitlines()
    assert len(lines) == NODE_MAX_LINES
    assert lines[0] == "node: compute-0 | check: df"
    assert lines[1] == "line 0"
    keep = NODE_MAX_LINES - 2
    assert lines[-2] == f"line {keep - 1}"
    assert lines[-1] == f"... {150 - keep} more lines omitted"
    # JSON keeps every line the adapter kept.
    data_json = json.loads(_invoke(["compute-0", "df", "--json"]).stdout)
    assert len(data_json["lines"]) == 150


def test_text_output_exactly_at_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    count = NODE_MAX_LINES - 1
    data = "".join(f"line {i}\n" for i in range(count)).encode()
    _fake(monkeypatch, RunResult(0, data, b""))
    lines = _invoke(["compute-0", "df"]).stdout.splitlines()
    assert len(lines) == NODE_MAX_LINES
    assert "omitted" not in lines[-1]


def test_empty_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, RunResult(0, b"", b""))
    result = _invoke(["compute-0", "uptime"])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == ["node: compute-0 | check: uptime", "(no output)"]
    assert json.loads(_invoke(["compute-0", "uptime", "--json"]).stdout)["lines"] == []


def test_help_lists_checks() -> None:
    result = runner.invoke(app, ["node", "--help"])
    assert result.exit_code == 0
    assert "uptime, df, free" in result.output


# --------------------------------------------------------------------------
# Rejected input and failures
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["compute-0", EVIL],
        ["compute-0", "Uptime"],
        ["compute-0", "df -h"],
        ["compute-0", "../x"],
        ["compute-0", ""],
        ["compute-0", "pcs-status"],
        [EVIL, "df"],
        ["compute-9", "df"],
        ["-", "df"],
    ],
)
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_invalid_input_rejected_before_runner(
    nodes: FakeRunner, args: List[str], json_flag: List[str]
) -> None:
    result = _invoke(args + json_flag)
    assert result.exit_code == ERROR_EXIT
    assert nodes.calls == []
    assert result.stdout == ""
    assert result.stderr.startswith("ostack: ")
    assert EVIL not in result.stderr
    assert "compute-9" not in result.stderr
    assert "pcs-status" not in result.stderr
    assert "Traceback" not in result.output


def test_unknown_check_lists_supported(nodes: FakeRunner) -> None:
    result = _invoke(["compute-0", EVIL])
    assert "unknown check" in result.stderr
    assert "uptime, df, free" in result.stderr


def test_unknown_node_message(nodes: FakeRunner) -> None:
    result = _invoke(["compute-9", "df"])
    assert "unknown node" in result.stderr


def test_option_like_node_is_usage_error(nodes: FakeRunner) -> None:
    result = _invoke(["-oProxyCommand=x", "df"])
    assert result.exit_code == 2
    assert nodes.calls == []
    assert "ProxyCommand" not in result.stdout


def test_missing_check_is_usage_error(nodes: FakeRunner) -> None:
    result = _invoke(["compute-0"])
    assert result.exit_code == 2
    assert nodes.calls == []


def test_check_validated_before_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSTACK_CONFIG", str(tmp_path / "missing.yaml"))
    result = _invoke(["compute-0", EVIL])
    assert result.exit_code == ERROR_EXIT
    assert "unknown check" in result.stderr
    assert "missing.yaml" not in result.stderr


def _factory_must_not_run(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    called: List[Any] = []
    monkeypatch.setattr(cli, "rhosp_adapter_factory", lambda cfg: called.append(cfg))
    return called


@pytest.mark.parametrize(
    "text, message",
    [
        (
            "platform: auto\nnodes:\n  - name: compute-0\n    address: 192.0.2.1\n",
            "set 'platform: rhosp'",
        ),
        (
            "platform: rhoso\nnodes:\n  - name: compute-0\n    address: 192.0.2.1\n",
            "ostack node: node is not an EDPM node (role 'edpm') for rhoso",
        ),
        (
            "platform: kolla\nnodes:\n  - name: compute-0\n    address: 192.0.2.1\n",
            "ostack node: platform not supported yet",
        ),
        ("platform: rhosp\n", "no nodes configured"),
    ],
)
def test_platform_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str, message: str
) -> None:
    _config(tmp_path, monkeypatch, text)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke(["compute-0", "df"])
    assert result.exit_code == ERROR_EXIT
    assert message in result.stderr
    assert called == []


# ---------------------------------------------------------------------------
# RHOSO (explicit or detected), node without role edpm: fixed refusal, no
# ssh, nothing echoed (EDPM nodes: tests/test_cli_node_rhoso.py)
# ---------------------------------------------------------------------------

RHOSO_NODE = "ctl-EVIL-node-7"


def _counting_detector(monkeypatch: pytest.MonkeyPatch, found: Detection) -> List[Any]:
    calls: List[Any] = []

    def detector(cfg: Any) -> Detection:
        calls.append(cfg.platform)
        return found

    monkeypatch.setattr(cli, "platform_detector", detector)
    return calls


@pytest.mark.parametrize(
    "platform, version",
    [("rhoso", None), ("rhoso", "18.0.3"), ("explicit", None)],
)
@pytest.mark.parametrize("check", ["uptime", "df"])
@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_rhoso_non_edpm_refused_without_ssh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    version: Any,
    check: str,
    json_flag: List[str],
) -> None:
    text = f"nodes:\n  - name: {RHOSO_NODE}\n    address: 192.0.2.1\n    roles: [controller]\n"
    if platform == "explicit":
        _config(tmp_path, monkeypatch, "platform: rhoso\n" + text)
        found = Detection(platform="rhosp", source="detected", version="17.1")
    else:
        _config(tmp_path, monkeypatch, "platform: auto\n" + text)
        found = Detection(platform="rhoso", source="detected", version=version)
    calls = _counting_detector(monkeypatch, found)
    called = _factory_must_not_run(monkeypatch)
    monkeypatch.setattr(cli, "rhoso_adapter_factory", lambda cfg: called.append(cfg))
    result = _invoke([RHOSO_NODE, check, *json_flag])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr == f"ostack: {NODE_RHOSO_NOT_EDPM}\n"
    assert RHOSO_NODE not in result.output
    assert check not in result.output
    assert called == []
    assert calls == ([] if platform == "explicit" else ["auto"])


def test_auto_detected_rhosp_17_detector_called_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, CONFIG.replace("platform: rhosp", "platform: auto"))
    calls = _counting_detector(
        monkeypatch, Detection(platform="rhosp", source="detected", version="17.1")
    )
    fake = _fake(monkeypatch)
    result = _invoke(["compute-0", "uptime"])
    assert result.exit_code == 0
    assert calls == ["auto"]
    assert len(fake.calls) == 1


@pytest.mark.parametrize(
    "found, message",
    [
        (Detection(platform="kolla", source="detected"), "ostack node: platform not supported yet"),
        (
            Detection(platform="unknown", source="none"),
            "set 'platform: rhosp' or 'platform: rhoso'",
        ),
        (
            Detection(platform="rhosp", source="detected", version="16.2"),
            "ostack node: detected RHOSP release is not supported",
        ),
    ],
)
def test_auto_other_detections_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: Detection, message: str
) -> None:
    _config(tmp_path, monkeypatch, CONFIG.replace("platform: rhosp", "platform: auto"))
    calls = _counting_detector(monkeypatch, found)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke(["compute-0", "uptime"])
    assert result.exit_code == ERROR_EXIT
    assert message in result.stderr
    assert called == []
    assert calls == ["auto"]


@pytest.mark.parametrize("platform", ["rhosp", "rhoso", "kolla"])
def test_explicit_platform_skips_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    _config(tmp_path, monkeypatch, CONFIG.replace("platform: rhosp", f"platform: {platform}"))
    calls = _counting_detector(monkeypatch, Detection(platform="unknown", source="none"))
    _fake(monkeypatch)
    _invoke(["compute-0", "uptime"])
    assert calls == []


def test_unknown_node_rejected_before_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch)
    called = _factory_must_not_run(monkeypatch)
    result = _invoke(["compute-9", "df"])
    assert result.exit_code == ERROR_EXIT
    assert "unknown node" in result.stderr
    assert called == []


def test_ssh_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    stderr = b"Host key verification failed. password=FAKEpass123\n"
    fake = _fake(monkeypatch, RunResult(255, b"", stderr))
    result = _invoke(["compute-0", "df"])
    assert result.exit_code == ERROR_EXIT
    assert len(fake.calls) == 1
    assert result.stdout == ""
    assert "ssh failed: Host key verification failed." in result.stderr
    assert "FAKEpass123" not in result.stderr


def test_wrapper_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, RunResult(2, b"", b"ostack-node-wrapper: request rejected: unknown check\n"))
    result = _invoke(["compute-0", "free", "--json"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack: request rejected by node wrapper"


def test_check_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, RunResult(1, b"partial\n", b"ostack-node-wrapper: check failed\n"))
    result = _invoke(["compute-0", "df"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack: check failed (exit 1)"


def test_ssh_not_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch)
    _fake(monkeypatch, FileNotFoundError("ssh"))
    result = _invoke(["compute-0", "df"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == "ostack: ssh client not found"


def test_long_line_keeps_old_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The larger log message limit (N-5) does not apply to node checks.
    _config(tmp_path, monkeypatch)
    data = ("w" * 400 + " TAILMARK\n").encode()
    _fake(monkeypatch, RunResult(0, data, b""))
    lines = _invoke(["compute-0", "df"]).stdout.splitlines()
    assert len(lines[1]) <= MAX_VALUE_LEN and lines[1].endswith("...")
    assert " ... " not in lines[1] and "TAILMARK" not in lines[1]
    [line] = json.loads(_invoke(["compute-0", "df", "--json"]).stdout)["lines"]
    assert len(line) <= MAX_VALUE_LEN and "TAILMARK" not in line
