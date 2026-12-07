import json
from typing import Any, List

import pytest
from keystoneauth1 import exceptions as ksa_exc
from openstack import exceptions as sdk_exc
from typer.testing import CliRunner

from ostack_agent import cli
from ostack_agent.api import flavors as fl
from ostack_agent.cli import ERROR_EXIT, app
from ostack_agent.output import DEFAULT_MAX_LINES
from tests.fake_cloud import FakeConnection, expected_error_prefix

runner = CliRunner()

SMALL_ID = "1a2b3c4d-0000-4000-8000-000000000001"
GPU_ID = "1a2b3c4d-0000-4000-8000-000000000002"
TINY_ID = "1a2b3c4d-0000-4000-8000-000000000003"


@pytest.fixture
def conn(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    return fake


def _invoke(args: List[str]) -> Any:
    return runner.invoke(app, args)


def _clean(result: Any, conn: FakeConnection) -> None:
    assert "FakeFixture" not in result.output
    assert conn.compute.write_calls == []
    assert conn.network.write_calls == []
    assert conn.block_storage.write_calls == []


def test_flavor_is_info_resource() -> None:
    assert "flavor" in cli.INFO_RESOURCES


def test_flavor_list_text(conn: FakeConnection) -> None:
    result = _invoke(["info", "flavor"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split() == list(fl.LIST_COLUMNS)
    assert len(lines) == 4
    assert lines[1].split() == [SMALL_ID, "m1.small", "1", "2048", "20", "0", "true"]
    assert lines[2].split() == [GPU_ID, "gpu.large", "8", "32768", "80", "10", "false"]
    assert "extra_spec" not in result.stdout and "trait:" not in result.stdout
    # No per-flavor extra spec calls for the list.
    assert conn.compute.calls == ["flavors"]
    assert result.stderr == ""
    _clean(result, conn)


def test_flavor_list_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "flavor", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.stdout)
    assert len(rows) == 3 and all(list(r) == list(fl.LIST_COLUMNS) for r in rows)
    assert rows[1]["is_public"] is False and rows[1]["ram_mb"] == 32768
    assert conn.compute.calls == ["flavors"]
    _clean(result, conn)


def test_flavor_list_empty(conn: FakeConnection) -> None:
    conn.compute._flavors = []
    result = _invoke(["info", "flavor"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "(no flavors)"


def test_flavor_list_truncated(conn: FakeConnection) -> None:
    base = conn.compute._flavors[0]
    conn.compute._flavors = [dict(base, id=f"fl-{i:03d}", name=f"f-{i:03d}") for i in range(45)]
    lines = _invoke(["info", "flavor"]).stdout.splitlines()
    assert len(lines) == DEFAULT_MAX_LINES
    assert lines[-1] == f"... {45 - (DEFAULT_MAX_LINES - 2)} more"
    assert len(json.loads(_invoke(["info", "flavor", "--json"]).stdout)) == 45


@pytest.mark.parametrize("ref", [GPU_ID, "gpu.large"])
def test_flavor_show_inline_extra_specs(conn: FakeConnection, ref: str) -> None:
    result = _invoke(["info", "flavor", ref])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines[: len(fl.DETAIL_FIELDS)]] == list(
        fl.DETAIL_FIELDS
    )
    assert lines == [
        f"id: {GPU_ID}",
        "name: gpu.large",
        "vcpus: 8",
        "ram_mb: 32768",
        "disk_gb: 80",
        "ephemeral_gb: 10",
        "is_public: false",
        "swap: 1024",
        "rxtx_factor: 1.0",
        "description: GPU nodes in the gpu aggregate",
        "extra_spec: aggregate_instance_extra_specs:gpu=true",
        "extra_spec: hw:cpu_policy=dedicated",
        "extra_spec: resources:VGPU=1",
        "extra_spec: trait:CUSTOM_GPU_A=required",
    ]
    # Inline extra specs (microversion >= 2.61): no extra GET.
    assert conn.compute.calls == ["find_flavor", "get_flavor"]
    _clean(result, conn)


def test_flavor_show_fetches_missing_extra_specs(conn: FakeConnection) -> None:
    result = _invoke(["info", "flavor", "m1.small"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "swap: 0" in lines and "description: -" in lines
    assert lines[-2:] == [
        "extra_spec: hw:mem_page_size=large",
        "extra_spec: quota:cpu_shares=1024",
    ]
    assert conn.compute.calls == ["find_flavor", "get_flavor", "fetch_flavor_extra_specs"]
    _clean(result, conn)


def test_flavor_show_no_extra_specs(conn: FakeConnection) -> None:
    result = _invoke(["info", "flavor", "m1.tiny"])
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[-1] == "extra_specs: -"
    data = json.loads(_invoke(["info", "flavor", "m1.tiny", "--json"]).stdout)
    assert data["extra_specs"] == {} and data["extra_specs_omitted"] == 0


def test_flavor_show_json(conn: FakeConnection) -> None:
    result = _invoke(["info", "flavor", "gpu.large", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert list(data) == list(fl.DETAIL_FIELDS) + ["extra_specs", "extra_specs_omitted"]
    assert data["extra_specs"] == {
        "aggregate_instance_extra_specs:gpu": "true",
        "hw:cpu_policy": "dedicated",
        "resources:VGPU": "1",
        "trait:CUSTOM_GPU_A": "required",
    }
    assert data["extra_specs_omitted"] == 0
    assert "extra_specs_error" not in data
    _clean(result, conn)


def test_flavor_show_many_extra_specs_capped(conn: FakeConnection) -> None:
    specs = {f"trait:CUSTOM_T{i:02d}": "required" for i in range(34)}
    conn.compute._flavors[1]["extra_specs"] = specs
    lines = _invoke(["info", "flavor", GPU_ID]).stdout.splitlines()
    spec_lines = [line for line in lines if line.startswith("extra_spec: ")]
    assert len(spec_lines) == fl.MAX_EXTRA_SPECS
    assert spec_lines[0] == "extra_spec: trait:CUSTOM_T00=required"
    assert lines[-1] == "... 4 more extra specs omitted"
    data = json.loads(_invoke(["info", "flavor", GPU_ID, "--json"]).stdout)
    assert len(data["extra_specs"]) == fl.MAX_EXTRA_SPECS
    assert data["extra_specs_omitted"] == 4


def test_flavor_show_extra_specs_redacted_and_cleaned(conn: FakeConnection) -> None:
    conn.compute._flavors[1]["extra_specs"] = {
        "custom:password": "FakeFixtureSecret1",
        "custom:note": "x\ny token=FakeFixtureSecret2",
        "custom:long": "v" * 500,
    }
    result = _invoke(["info", "flavor", GPU_ID])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert "extra_spec: custom:password=***" in lines
    assert "extra_spec: custom:note=x y token=***" in lines
    long_line = next(line for line in lines if line.startswith("extra_spec: custom:long="))
    assert len(long_line.split("=", 1)[1]) == fl.MAX_EXTRA_SPEC_VALUE_LEN
    data = json.loads(_invoke(["info", "flavor", GPU_ID, "--json"]).stdout)
    assert data["extra_specs"]["custom:password"] == "***"
    assert len(data["extra_specs"]["custom:long"]) == fl.MAX_EXTRA_SPEC_VALUE_LEN
    _clean(result, conn)


@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException(
            "Policy doesn't allow os_compute_api:os-flavor-extra-specs:index. token=FakeFixtureTok4"
        ),
        ksa_exc.ConnectFailure("unable to connect password=FakeFixtureTok4"),
    ],
)
def test_flavor_extra_specs_error_does_not_fail(conn: FakeConnection, error: Exception) -> None:
    conn.compute.extra_specs_error = error
    result = _invoke(["info", "flavor", "m1.small"])
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0] == f"id: {SMALL_ID}"
    assert lines[-1].startswith(f"extra_specs: (unavailable: {expected_error_prefix(error)}")
    assert len(lines) == len(fl.DETAIL_FIELDS) + 1
    assert "FakeFixtureTok4" not in result.output
    data = json.loads(_invoke(["info", "flavor", "m1.small", "--json"]).stdout)
    assert data["extra_specs"] is None
    assert data["extra_specs_error"].startswith(expected_error_prefix(error))
    assert "FakeFixtureTok4" not in data["extra_specs_error"]
    assert len(data["extra_specs_error"]) <= fl.MAX_EXTRA_SPEC_VALUE_LEN
    _clean(result, conn)


def test_flavor_show_uses_found_id(conn: FakeConnection) -> None:
    conn.compute.find_result = {"id": TINY_ID, "name": "other"}
    result = _invoke(["info", "flavor", "gpu.large"])
    assert result.exit_code == 0, result.output
    assert f"id: {TINY_ID}" in result.stdout.splitlines()


def test_flavor_not_found(conn: FakeConnection) -> None:
    result = _invoke(["info", "flavor", "nope"])
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert result.stderr.strip() == "ostack: flavor not found"
    assert conn.compute.calls == ["find_flavor"]


@pytest.mark.parametrize("found", [{"name": "x"}, {"id": "", "name": "x"}, {"id": None}])
def test_flavor_find_without_id_is_not_found(conn: FakeConnection, found: Any) -> None:
    conn.compute.find_result = found
    result = _invoke(["info", "flavor", "m1.small"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == "ostack: flavor not found"
    assert "get_flavor" not in conn.compute.calls


def test_flavor_get_not_found(conn: FakeConnection) -> None:
    conn.compute.find_result = {"id": "00000000-0000-0000-0000-00000000dead"}
    result = _invoke(["info", "flavor", "m1.small"])
    assert result.exit_code == ERROR_EXIT
    assert result.stderr.strip() == "ostack: flavor not found"


@pytest.mark.parametrize("bad_id", ["-x", "a/b", "..", "a b", " ", "a?b", "a%2f", "a\tb"])
def test_invalid_id_rejected_before_connection(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, bad_id: str
) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    opened: List[int] = []

    def factory(_cfg: Any) -> Any:
        opened.append(1)
        return lambda: FakeConnection()

    monkeypatch.setattr(cli, "connection_factory", factory)
    result = _invoke(["info", "flavor", "--", bad_id])
    assert result.exit_code == ERROR_EXIT
    assert "invalid ID" in result.stderr
    if len(bad_id.strip()) > 2:
        assert bad_id not in result.stderr
    assert opened == []


@pytest.mark.parametrize("args", [["flavor"], ["flavor", GPU_ID]])
@pytest.mark.parametrize(
    "error",
    [
        sdk_exc.ForbiddenException("Policy doesn't allow flavor. token=FakeFixtureTok5"),
        ksa_exc.ConnectFailure("unable to connect password=FakeFixtureTok5"),
    ],
)
def test_errors_are_short_and_redacted(
    conn: FakeConnection, args: List[str], error: Exception
) -> None:
    conn.compute.error = error
    result = _invoke(["info"] + args)
    assert result.exit_code == ERROR_EXIT
    assert result.stdout == ""
    assert "FakeFixtureTok5" not in result.output
    assert result.stderr.startswith(f"ostack: {expected_error_prefix(error)}")
    assert len(result.stderr.splitlines()) == 1
