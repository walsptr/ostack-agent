"""Tests for RHOSO detection (`detect` + `ostack detect`) via the oc probe.

No real oc and no host /etc: ``detect`` gets injected ``read_file``/``exists``
and either a fake ``rhoso_probe`` or :func:`probe_controlplane` on a fake
runner and ``which``. tests/conftest.py also replaces the default probe.
"""

import json
from pathlib import Path
from typing import Any, List, Optional

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent import detect as platform_detect
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.config import Config
from ostack_agent.detect import RHOSP_RELEASE_PATH, Detection, detect
from ostack_agent.platform import rhoso
from ostack_agent.platform.base import RunResult
from ostack_agent.platform.rhoso import (
    PROBE_EVIDENCE,
    RhosoProbe,
    oc_get_argv,
    probe_controlplane,
)
from ostack_agent.readonly import ReadOnlyViolation
from ostack_agent.rhoso_status import CONTROLPLANE_KIND

runner = CliRunner()

ROOT = Path(__file__).resolve().parent.parent
RELEASE_17 = (ROOT / "tests" / "fixtures" / "rhosp" / "rhosp-release").read_bytes()
CP_READY = (ROOT / "tests" / "fixtures" / "rhoso" / "controlplane_ready.json").read_bytes()
AUTO = Config()
SECRET_STDERR = b"error: password=FAKEpass123 token=FAKEtok456 on ctl-0.example.invalid"


def _cp_json(version: str = "18.0.3") -> bytes:
    doc = {
        "kind": "List",
        "items": [
            {
                "kind": "OpenStackControlPlane",
                "metadata": {"name": "openstack", "generation": 1},
                "status": {"deployedVersion": version, "observedGeneration": 1},
            }
        ],
    }
    return json.dumps(doc).encode()


class Fs:
    def __init__(self, data: Optional[bytes]) -> None:
        self.data = data

    def exists(self, path: str) -> bool:
        assert path == RHOSP_RELEASE_PATH
        return self.data is not None

    def read(self, path: str) -> Optional[bytes]:
        assert path == RHOSP_RELEASE_PATH
        return self.data


class CountingProbe:
    def __init__(self, result: Optional[RhosoProbe]) -> None:
        self.result = result
        self.calls = 0

    def __call__(self) -> Optional[RhosoProbe]:
        self.calls += 1
        return self.result


class FakeOc:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        self.calls.append(list(argv))
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def _must_not_be_called(*_: Any) -> Any:
    raise AssertionError("must not be called")


def _oc_probe(result: Any, found: bool = True):  # type: ignore[no-untyped-def]
    fake = FakeOc(result)

    def probe() -> Optional[RhosoProbe]:
        return probe_controlplane(runner=fake, which=lambda _: "/usr/bin/oc" if found else None)

    return probe, fake


# ---------------------------------------------------------------------------
# detect()
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform", ["rhosp", "rhoso", "kolla"])
def test_config_wins_without_probe(platform: str) -> None:
    found = detect(
        Config(platform=platform),
        read_file=_must_not_be_called,
        exists=_must_not_be_called,
        rhoso_probe=_must_not_be_called,
    )
    assert found == Detection(platform=platform, source="config")


def test_rhosp_marker_wins_without_probe() -> None:
    fs = Fs(RELEASE_17)
    found = detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=_must_not_be_called)
    assert found.platform == "rhosp"


def test_probe_called_once_without_rhosp_marker() -> None:
    fs = Fs(None)
    probe = CountingProbe(RhosoProbe(version="18.0.3"))
    found = detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=probe)
    assert probe.calls == 1
    assert found == Detection(
        platform="rhoso",
        source="detected",
        version="18.0.3",
        evidence=("oc get openstackcontrolplane",),
    )
    assert PROBE_EVIDENCE == "oc get openstackcontrolplane"


def test_probe_called_when_rhosp_marker_unrecognized() -> None:
    fs = Fs(b"something else\n")
    probe = CountingProbe(RhosoProbe())
    found = detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=probe)
    assert probe.calls == 1
    assert found == Detection(
        platform="rhoso", source="detected", version=None, evidence=(PROBE_EVIDENCE,)
    )


@pytest.mark.parametrize("result", [None, "rhoso", object(), True])
def test_probe_without_result_is_unknown(result: Any) -> None:
    fs = Fs(None)
    probe = CountingProbe(result)
    found = detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=probe)
    assert probe.calls == 1
    assert found == Detection(platform="unknown", source="none")


def test_default_probe_is_probe_controlplane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()  # drop the conftest replacement
    assert platform_detect.default_rhoso_probe is probe_controlplane


def test_conftest_default_probe_finds_nothing() -> None:
    fs = Fs(None)
    assert detect(AUTO, read_file=fs.read, exists=fs.exists) == Detection(
        platform="unknown", source="none"
    )


def test_detect_without_probe_argument_uses_module_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe = CountingProbe(RhosoProbe(version="18.0.3"))
    monkeypatch.setattr(platform_detect, "default_rhoso_probe", probe)
    fs = Fs(None)
    assert detect(AUTO, read_file=fs.read, exists=fs.exists).platform == "rhoso"
    assert probe.calls == 1


def test_real_probe_on_fake_runner_detects_rhoso() -> None:
    probe, fake = _oc_probe(RunResult(0, _cp_json("18.0.3"), b""))
    fs = Fs(None)
    found = detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=probe)
    assert found.platform == "rhoso" and found.version == "18.0.3"
    assert fake.calls == [oc_get_argv(CONTROLPLANE_KIND)]


def test_real_probe_without_oc_is_unknown() -> None:
    probe, fake = _oc_probe(RunResult(0, _cp_json(), b""), found=False)
    fs = Fs(None)
    found = detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=probe)
    assert found == Detection(platform="unknown", source="none")
    assert fake.calls == []


@pytest.mark.parametrize(
    "result",
    [
        RunResult(1, b"", SECRET_STDERR),
        TimeoutError(),
        FileNotFoundError(),
        OSError(),
        RunResult(0, b"{broken", b""),
        RunResult(0, b'{"kind": "List", "items": []}', b""),
    ],
)
def test_real_probe_failures_are_unknown(result: Any) -> None:
    probe, fake = _oc_probe(result)
    fs = Fs(None)
    found = detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=probe)
    assert found == Detection(platform="unknown", source="none")
    assert len(fake.calls) == 1


def test_readonly_violation_propagates_through_detect() -> None:
    probe, _ = _oc_probe(ReadOnlyViolation("refused"))
    fs = Fs(None)
    with pytest.raises(ReadOnlyViolation):
        detect(AUTO, read_file=fs.read, exists=fs.exists, rhoso_probe=probe)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))


def _use_oc(monkeypatch: pytest.MonkeyPatch, result: Any) -> FakeOc:
    probe, fake = _oc_probe(result)
    fs = Fs(None)
    monkeypatch.setattr(
        cli,
        "platform_detector",
        lambda cfg: detect(cfg, read_file=fs.read, exists=fs.exists, rhoso_probe=probe),
    )
    return fake


def test_cli_detected_rhoso_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    fake = _use_oc(monkeypatch, RunResult(0, _cp_json("18.0.3"), b""))
    result = runner.invoke(app, ["detect"])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "platform: rhoso | source: detected | version: 18.0.3",
        "evidence: oc get openstackcontrolplane",
    ]
    assert len(fake.calls) == 1


def test_cli_detected_rhoso_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_oc(monkeypatch, RunResult(0, _cp_json("18.0.3"), b""))
    result = runner.invoke(app, ["detect", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "platform": "rhoso",
        "source": "detected",
        "version": "18.0.3",
        "evidence": ["oc get openstackcontrolplane"],
    }


def test_cli_fixture_shows_nothing_from_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_oc(monkeypatch, RunResult(0, CP_READY, SECRET_STDERR))
    for args in (["detect"], ["detect", "--json"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0
        assert "platform: rhoso" in result.output or '"rhoso"' in result.output
        for marker in ("MARKER", "openstack-", "FAKE", "example.invalid", "Setup complete"):
            assert marker not in result.output


@pytest.mark.parametrize("json_out", [False, True])
def test_cli_oc_failure_hides_stderr_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_out: bool
) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_oc(monkeypatch, RunResult(1, b"", SECRET_STDERR))
    result = runner.invoke(app, ["detect", "--json"] if json_out else ["detect"])
    assert result.exit_code == ERROR_EXIT
    assert "set 'platform' (rhosp, rhoso or kolla) in config.yaml" in result.stderr
    for marker in ("FAKE", "example.invalid", "password", "token"):
        assert marker not in result.output
    if json_out:
        assert json.loads(result.stdout)["platform"] == "unknown"
    else:
        assert result.stdout.splitlines() == ["platform: unknown | source: none"]


def test_cli_secret_in_version_is_not_shown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_oc(monkeypatch, RunResult(0, _cp_json("password=FAKEpass123"), b""))
    for args in (["detect"], ["detect", "--json"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0
        assert "FAKE" not in result.output


# ---------------------------------------------------------------------------
# Routing: auto + RHOSO found by the real oc probe goes to the RHOSO path
# ---------------------------------------------------------------------------

AUTO_WITH_NODES = "platform: auto\nnodes:\n  - name: c0\n    address: 192.0.2.1\n"


class _Routed(Exception):
    """Raised by the fake RHOSO factory to prove the command was routed."""


@pytest.mark.parametrize(
    "args",
    [["logs", "nova-api", "--since", "1h"], ["cp-health"]],
)
def test_auto_detected_rhoso_routes_to_rhoso(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str]
) -> None:
    _config(tmp_path, monkeypatch, AUTO_WITH_NODES)
    fake = _use_oc(monkeypatch, RunResult(0, _cp_json("18.0.3"), b""))
    built: List[Any] = []

    def factory(cfg: Any) -> Any:
        built.append(cfg)
        raise _Routed()

    monkeypatch.setattr(cli, "rhosp_adapter_factory", _must_not_be_called)
    monkeypatch.setattr(cli, "rhoso_adapter_factory", factory)
    result = runner.invoke(app, args)
    assert len(built) == 1
    assert isinstance(result.exception, _Routed)
    assert fake.calls == [oc_get_argv(CONTROLPLANE_KIND)]  # one probe, nothing more


def test_auto_detected_rhoso_node_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, AUTO_WITH_NODES)
    _use_oc(monkeypatch, RunResult(0, _cp_json("18.0.3"), b""))
    monkeypatch.setattr(cli, "rhosp_adapter_factory", _must_not_be_called)
    monkeypatch.setattr(cli, "rhoso_adapter_factory", _must_not_be_called)
    result = runner.invoke(app, ["node", "c0", "uptime"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr == f"ostack: {cli.NODE_RHOSO_NOT_SUPPORTED}\n"
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    "args, command",
    [
        (["logs", "nova-api", "--since", "1h"], "logs"),
        (["logs", "nova-api", "--json"], "logs"),
        (["cp-health"], "cp-health"),
        (["cp-health", "--json"], "cp-health"),
        (["node", "c0", "uptime"], "node"),
    ],
)
def test_auto_detector_guard_violation_fixed_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: List[str], command: str
) -> None:
    def refuse(argv: List[str], namespace: str) -> None:
        raise ReadOnlyViolation("refused " + " ".join(argv) + " EVIL-ARGV")

    _config(tmp_path, monkeypatch, AUTO_WITH_NODES)
    fake = _use_oc(monkeypatch, RunResult(0, _cp_json("18.0.3"), b""))
    monkeypatch.setattr(rhoso, "check_oc_argv", refuse)
    monkeypatch.setattr(cli, "rhosp_adapter_factory", _must_not_be_called)
    monkeypatch.setattr(cli, "rhoso_adapter_factory", _must_not_be_called)
    result = runner.invoke(app, args)
    assert result.exit_code == ERROR_EXIT
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert result.stdout == ""
    assert result.stderr == f"ostack: ostack {command}: {cli.DETECT_GUARD_REFUSED}\n"
    assert "EVIL-ARGV" not in result.output
    assert "openstackcontrolplane" not in result.output
    assert "Traceback" not in result.output
    assert fake.calls == []


def test_probe_module_has_no_new_oc_argv() -> None:
    source = Path(rhoso.__file__).read_text(encoding="utf-8")
    probe_src = source[source.index("def probe_controlplane") :]
    probe_src = probe_src[: probe_src.index("\ndef ", 1)]
    assert "oc_get_argv(CONTROLPLANE_KIND)" in probe_src
    assert '"get"' not in probe_src and "OC_BINARY," not in probe_src
