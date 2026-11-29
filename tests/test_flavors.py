from openstack.compute.v2.flavor import Flavor

from ostack_agent.api import flavors as fl
from ostack_agent.api.client import to_dict
from tests.fake_cloud import load_fixture

GPU_ID = "1a2b3c4d-0000-4000-8000-000000000002"


def _flavors() -> list:
    return load_fixture("flavors_list.json")


def test_summary_from_raw_api_keys() -> None:
    row = fl.flavor_summary(_flavors()[1])
    assert row == {
        "id": GPU_ID,
        "name": "gpu.large",
        "vcpus": 8,
        "ram_mb": 32768,
        "disk_gb": 80,
        "ephemeral_gb": 10,
        "is_public": False,
    }


def test_detail_from_raw_api_keys() -> None:
    detail = fl.flavor_detail(_flavors()[1])
    assert list(detail) == list(fl.DETAIL_FIELDS)
    assert detail["swap"] == 1024
    assert detail["rxtx_factor"] == 1.0
    assert detail["description"] == "GPU nodes in the gpu aggregate"
    assert "extra_specs" not in detail


def test_empty_swap_string_is_zero() -> None:
    detail = fl.flavor_detail(_flavors()[0])
    assert detail["swap"] == 0
    assert detail["ephemeral_gb"] == 0
    assert detail["description"] is None


def test_detail_from_sdk_resource() -> None:
    resource = Flavor(
        id=GPU_ID,
        name="gpu.large",
        vcpus=8,
        ram=32768,
        disk=80,
        ephemeral=10,
        swap=0,
        is_public=False,
        rxtx_factor=1.0,
    )
    detail = fl.flavor_detail(to_dict(resource))
    assert detail["ephemeral_gb"] == 10
    assert detail["is_public"] is False
    assert detail["swap"] == 0
    assert detail["vcpus"] == 8


def test_non_bool_is_public_is_none() -> None:
    assert fl.flavor_summary({"id": "x", "is_public": "maybe"})["is_public"] is None


def test_inline_extra_specs() -> None:
    assert fl.inline_extra_specs(_flavors()[1]) == _flavors()[1]["extra_specs"]
    assert fl.inline_extra_specs(_flavors()[0]) is None  # empty: must be fetched
    assert fl.inline_extra_specs(_flavors()[2]) is None  # missing
    assert fl.inline_extra_specs({"extra_specs": "x"}) is None


def test_extra_spec_items_sorted() -> None:
    items, omitted = fl.extra_spec_items(_flavors()[1]["extra_specs"])
    assert items == [
        ("aggregate_instance_extra_specs:gpu", "true"),
        ("hw:cpu_policy", "dedicated"),
        ("resources:VGPU", "1"),
        ("trait:CUSTOM_GPU_A", "required"),
    ]
    assert omitted == 0


def test_extra_spec_items_capped() -> None:
    specs = {f"hw:k{i:02d}": str(i) for i in range(35)}
    items, omitted = fl.extra_spec_items(specs)
    assert len(items) == fl.MAX_EXTRA_SPECS == 30
    assert omitted == 5
    assert items[0] == ("hw:k00", "0") and items[-1] == ("hw:k29", "29")
    lines = fl.extra_spec_lines(specs)
    assert len(lines) == 31
    assert lines[-1] == "... 5 more extra specs omitted"


def test_extra_spec_value_truncated_and_cleaned() -> None:
    specs = {"hw:x\nfake": "a" * 500, "hw:y": "line1\nline2\x1b[31m"}
    items, _ = fl.extra_spec_items(specs)
    values = dict(items)
    assert len(values["hw:x fake"]) == fl.MAX_EXTRA_SPEC_VALUE_LEN
    assert values["hw:x fake"].endswith("...")
    assert values["hw:y"] == "line1 line2 [31m"
    for line in fl.extra_spec_lines(specs):
        assert "\n" not in line and "\x1b" not in line


def test_extra_spec_key_truncated() -> None:
    items, _ = fl.extra_spec_items({"k" * 400: "v"})
    assert len(items[0][0]) == fl.MAX_EXTRA_SPEC_KEY_LEN
    assert len(fl.extra_spec_lines({"k" * 400: "v" * 400})[0]) <= len("extra_spec: ") + 300


def test_extra_spec_values_redacted() -> None:
    specs = {
        "custom:password": "FakeFixtureSecret1",
        "custom:note": "transport_url=rabbit://u:FakeFixtureSecret2@rabbit.example.com:5672/",
        "custom:inline": "token=FakeFixtureSecret3",
    }
    items, _ = fl.extra_spec_items(specs)
    text = " ".join(f"{k}={v}" for k, v in items)
    lines = "\n".join(fl.extra_spec_lines(specs))
    for secret in ("FakeFixtureSecret1", "FakeFixtureSecret2", "FakeFixtureSecret3"):
        assert secret not in text
        assert secret not in lines
    assert ("custom:password", "***") in items


def test_redact_before_truncate() -> None:
    value = "x" * 190 + " password=FakeFixtureSecretLong123456"
    items, _ = fl.extra_spec_items({"hw:x": value})
    assert "FakeFixture" not in items[0][1]


def test_no_extra_specs_line() -> None:
    assert fl.extra_spec_lines({}) == ["extra_specs: -"]


def test_unavailable_line_short_and_redacted() -> None:
    line = fl.unavailable_line("ForbiddenException: denied token=FakeFixtureTok1\n" + "x" * 400)
    assert line.startswith("extra_specs: (unavailable: ForbiddenException: denied token=***")
    assert "FakeFixtureTok1" not in line and "\n" not in line
    assert len(line) <= len("extra_specs: (unavailable: )") + fl.MAX_EXTRA_SPEC_VALUE_LEN
