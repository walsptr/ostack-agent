"""Tests for platform detection and `ostack detect`.

The host /etc is never read: ``detect`` gets injected ``read_file``/``exists``
callables, and the CLI gets ``cli.platform_detector`` replaced (see
tests/conftest.py for the default "unknown" detector).
"""

import json
import os
from pathlib import Path
from typing import Any, List, Optional

import pytest
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent import detect as platform_detect
from ostack_agent.cli import ERROR_EXIT, NOT_IMPLEMENTED_EXIT, app
from ostack_agent.config import Config
from ostack_agent.detect import (
    MAX_RELEASE_BYTES,
    RHOSP_RELEASE_PATH,
    Detection,
    detect,
    major_version,
    parse_rhosp_release,
    read_release,
)

runner = CliRunner()

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhosp"
RELEASE_17 = (FIXTURES / "rhosp-release").read_bytes()
RELEASE_16 = (FIXTURES / "rhosp-release-16.2").read_bytes()
AUTO = Config()


class FakeFs:
    """Records every path asked for; serves ``data`` or raises ``error``."""

    def __init__(self, data: Optional[bytes] = None, error: Optional[BaseException] = None):
        self.data = data
        self.error = error
        self.read_calls: List[str] = []
        self.exists_calls: List[str] = []

    def exists(self, path: str) -> bool:
        self.exists_calls.append(path)
        return self.data is not None or self.error is not None

    def read(self, path: str) -> Optional[bytes]:
        self.read_calls.append(path)
        if self.error is not None:
            raise self.error
        return self.data


def _detect(data: Optional[bytes] = None, error: Optional[BaseException] = None) -> Detection:
    fs = FakeFs(data, error)
    found = detect(AUTO, read_file=fs.read, exists=fs.exists)
    assert set(fs.read_calls) <= {RHOSP_RELEASE_PATH}
    assert set(fs.exists_calls) <= {RHOSP_RELEASE_PATH}
    return found


def _must_not_be_called(*_: Any) -> Any:
    raise AssertionError("no file may be touched when config sets the platform")


# ---------------------------------------------------------------------------
# detect()
# ---------------------------------------------------------------------------


def test_rhosp_17_detected() -> None:
    found = _detect(RELEASE_17)
    assert found == Detection(
        platform="rhosp", source="detected", version="17.1", evidence=(RHOSP_RELEASE_PATH,)
    )


def test_rhosp_16_detected_with_version() -> None:
    found = _detect(RELEASE_16)
    assert found.platform == "rhosp"
    assert found.version == "16.2"


def test_reads_only_the_constant_path() -> None:
    fs = FakeFs(RELEASE_17)
    detect(AUTO, read_file=fs.read, exists=fs.exists)
    assert fs.read_calls == [RHOSP_RELEASE_PATH]
    assert RHOSP_RELEASE_PATH == "/etc/rhosp-release"


def test_path_not_overridable_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSTACK_RHOSP_RELEASE", "/nonexistent/evil")
    fs = FakeFs(RELEASE_17)
    detect(AUTO, read_file=fs.read, exists=fs.exists)
    assert fs.read_calls == [RHOSP_RELEASE_PATH]


@pytest.mark.parametrize("platform", ["rhosp", "rhoso", "kolla"])
def test_config_wins_without_reading(platform: str) -> None:
    found = detect(
        Config(platform=platform), read_file=_must_not_be_called, exists=_must_not_be_called
    )
    assert found == Detection(platform=platform, source="config")


def test_no_marker_is_unknown() -> None:
    assert _detect(None) == Detection(platform="unknown", source="none")


@pytest.mark.parametrize(
    "error", [FileNotFoundError(), PermissionError(), IsADirectoryError(), OSError(5, "EIO")]
)
def test_read_errors_are_not_evidence(error: BaseException) -> None:
    assert _detect(error=error) == Detection(platform="unknown", source="none")


def test_exists_error_is_not_evidence() -> None:
    def exists(_: str) -> bool:
        raise PermissionError()

    found = detect(AUTO, read_file=_must_not_be_called, exists=exists)
    assert found.platform == "unknown"


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"garbage\n",
        b"\x00\x01\x02\xff\xfe binary",
        b"Red Hat Enterprise Linux release 9.2 (Plow)\n",
        b"Red Hat OpenStack Platform release seventeen\n",
        b"Red Hat OpenStack Platform release 117.1\n",
        b"Red Hat OpenStack Platform release 17.123\n",
        b"prefix Red Hat OpenStack Platform release 17.1\n",
        b"\nRed Hat OpenStack Platform release 17.1\n",
        b"Red Hat OpenStack Platform release 17.1\x00\n",
        b"Red Hat OpenStack Platform release 17.1 \x1b[31m\n",
        "Red Hat OpenStack Platform release 17.1 é\n".encode(),
        b"Red Hat OpenStack Platform release 17.1 " + b"x" * 300,
    ],
)
def test_unrecognized_content_is_not_evidence(data: bytes) -> None:
    found = _detect(data)
    assert found == Detection(platform="unknown", source="none")


def test_non_bytes_from_reader_is_ignored() -> None:
    fs = FakeFs()
    found = detect(AUTO, read_file=lambda _: "text", exists=fs.exists)  # type: ignore[arg-type,return-value]
    assert found.platform == "unknown"


def test_only_first_line_and_only_version_reported() -> None:
    data = b"Red Hat OpenStack Platform release 17.1.4 (Wallaby) SECRET-ish\nsecond line\n"
    found = _detect(data)
    assert found.version == "17.1"
    assert "Wallaby" not in repr(found)
    assert "second" not in repr(found)


def test_crlf_line_accepted() -> None:
    assert _detect(b"Red Hat OpenStack Platform release 17.1\r\n").version == "17.1"


def test_line_just_under_limit_accepted() -> None:
    line = b"Red Hat OpenStack Platform release 17.1 "
    data = line + b"x" * (MAX_RELEASE_BYTES - len(line) - 1) + b"\n"
    assert len(data) == MAX_RELEASE_BYTES
    assert _detect(data).version == "17.1"


def test_parse_ignores_bytes_past_limit() -> None:
    data = b"x" * MAX_RELEASE_BYTES + b"\nRed Hat OpenStack Platform release 17.1\n"
    assert parse_rhosp_release(data) is None


@pytest.mark.parametrize(
    "version, major", [("17.1", "17"), ("16.2", "16"), ("9.0", "9"), (None, None), ("", None)]
)
def test_major_version(version: Optional[str], major: Optional[str]) -> None:
    assert major_version(version) == major


# ---------------------------------------------------------------------------
# read_release() on real temporary files
# ---------------------------------------------------------------------------


def test_read_release_regular_file(tmp_path: Path) -> None:
    path = tmp_path / "rhosp-release"
    path.write_bytes(RELEASE_17)
    assert read_release(str(path)) == RELEASE_17


def test_read_release_caps_bytes(tmp_path: Path) -> None:
    path = tmp_path / "big"
    path.write_bytes(b"y" * 10000)
    assert read_release(str(path)) == b"y" * MAX_RELEASE_BYTES


def test_read_release_missing(tmp_path: Path) -> None:
    assert read_release(str(tmp_path / "missing")) is None


def test_read_release_directory(tmp_path: Path) -> None:
    assert read_release(str(tmp_path)) is None


def test_read_release_symlink_followed(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(RELEASE_17)
    link = tmp_path / "link"
    link.symlink_to(target)
    assert parse_rhosp_release(read_release(str(link))) == "17.1"


def test_read_release_symlink_content_still_validated(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"root:x:0:0:root:/root:/bin/bash\n")
    link = tmp_path / "link"
    link.symlink_to(target)
    assert parse_rhosp_release(read_release(str(link))) is None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs on this platform")
def test_read_release_fifo_does_not_block(tmp_path: Path) -> None:
    fifo = tmp_path / "fifo"
    os.mkfifo(str(fifo))
    assert read_release(str(fifo)) is None


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root can read any file"
)
def test_read_release_permission_denied(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.write_bytes(RELEASE_17)
    path.chmod(0)
    try:
        assert read_release(str(path)) is None
    finally:
        path.chmod(0o600)


# ---------------------------------------------------------------------------
# `ostack detect`
# ---------------------------------------------------------------------------


def _config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))


def _use_marker(monkeypatch: pytest.MonkeyPatch, data: Optional[bytes]) -> FakeFs:
    fs = FakeFs(data)
    monkeypatch.setattr(
        cli, "platform_detector", lambda cfg: detect(cfg, read_file=fs.read, exists=fs.exists)
    )
    return fs


def test_default_detector_is_detect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.undo()  # drop the conftest replacement
    assert cli.platform_detector is platform_detect.detect


def test_cli_detected_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_marker(monkeypatch, RELEASE_17)
    result = runner.invoke(app, ["detect"])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [
        "platform: rhosp | source: detected | version: 17.1",
        "evidence: /etc/rhosp-release",
    ]
    assert "Wallaby" not in result.output


def test_cli_detected_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_marker(monkeypatch, RELEASE_17)
    result = runner.invoke(app, ["detect", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "platform": "rhosp",
        "source": "detected",
        "version": "17.1",
        "evidence": ["/etc/rhosp-release"],
    }


def test_cli_detected_16_still_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_marker(monkeypatch, RELEASE_16)
    result = runner.invoke(app, ["detect"])
    assert result.exit_code == 0
    assert "version: 16.2" in result.stdout


@pytest.mark.parametrize("platform", ["rhosp", "rhoso", "kolla"])
def test_cli_config_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    _config(tmp_path, monkeypatch, f"platform: {platform}\n")
    fs = _use_marker(monkeypatch, RELEASE_17)
    result = runner.invoke(app, ["detect"])
    assert result.exit_code == 0
    assert result.stdout.splitlines() == [f"platform: {platform} | source: config"]
    assert fs.read_calls == [] and fs.exists_calls == []
    result = runner.invoke(app, ["detect", "--json"])
    assert json.loads(result.stdout) == {
        "platform": platform,
        "source": "config",
        "version": None,
        "evidence": [],
    }


@pytest.mark.parametrize("json_out", [False, True])
def test_cli_unknown_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, json_out: bool
) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    _use_marker(monkeypatch, None)
    result = runner.invoke(app, ["detect", "--json"] if json_out else ["detect"])
    assert result.exit_code == ERROR_EXIT
    assert result.exit_code != NOT_IMPLEMENTED_EXIT
    assert "set 'platform'" in result.stderr
    assert "config.yaml" in result.stderr
    if json_out:
        assert json.loads(result.stdout)["platform"] == "unknown"
    else:
        assert result.stdout.splitlines() == ["platform: unknown | source: none"]


def test_cli_unknown_with_default_conftest_detector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OSTACK_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["detect"])
    assert result.exit_code == ERROR_EXIT
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    "text",
    ["platform: evil-VALUE-zz9\n", "platform: [x\n", "platform: rhosp\npassword: hunter2-zz9\n"],
)
def test_cli_invalid_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    _config(tmp_path, monkeypatch, text)
    fs = _use_marker(monkeypatch, RELEASE_17)
    result = runner.invoke(app, ["detect"])
    assert result.exit_code == ERROR_EXIT
    assert "evil-VALUE" not in result.output
    assert "hunter2" not in result.output
    assert fs.read_calls == []
    assert "Traceback" not in result.output


def test_cli_output_redacted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _config(tmp_path, monkeypatch, "platform: auto\n")
    monkeypatch.setattr(
        cli,
        "platform_detector",
        lambda cfg: Detection(
            platform="rhosp",
            source="detected",
            version="17.1",
            evidence=("transport_url=rabbit://u:FAKEpass123@h",),
        ),
    )
    for args in (["detect"], ["detect", "--json"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0
        assert "FAKEpass123" not in result.output
