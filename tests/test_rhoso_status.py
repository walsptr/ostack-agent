"""Tests for the RHOSO CR status parser (fictional fixtures, not lab-verified)."""

import ast
import copy
import dataclasses
import json
import re
from pathlib import Path

import pytest

from ostack_agent import rhoso_status
from ostack_agent.rhoso_status import (
    MAX_CONDITIONS,
    MAX_INPUT_CHARS,
    MAX_ITEMS,
    NAME_PLACEHOLDER,
    Condition,
    CrReport,
    CrStatus,
    parse_cr_status,
    verdict,
)
from tests.test_scenario_no_valid_host import DOC_NETS, IPV4_RE, SECRET_RE

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhoso"
CP = "openstackcontrolplane"
NS = "openstackdataplanenodeset"
MARKERS = ("SPEC-MARKER", "ANNOTATION-MARKER", "MANAGED-MARKER", "192.0.2.", "node-0")
# Kubernetes API groups are the only dotted domain names allowed in fixtures.
API_GROUPS = ("core.openstack.org", "dataplane.openstack.org", "kubectl.kubernetes.io")
FQDN_RE = re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|local|localdomain|lan)\b")


def _text(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def _doc(name):
    return json.loads(_text(name))


def _parse(doc, kind=CP):
    return parse_cr_status(json.dumps(doc), kind)


def _cp(**status):
    """A minimal ready control plane with ``status`` fields overridden."""
    doc = _doc("controlplane_ready.json")
    doc["status"].update(status)
    return doc


def _strings(obj):
    if isinstance(obj, str):
        yield obj
    elif dataclasses.is_dataclass(obj):
        for field in dataclasses.fields(obj):
            yield from _strings(getattr(obj, field.name))
    elif isinstance(obj, (tuple, list)):
        for item in obj:
            yield from _strings(item)


# --------------------------------------------------------------------------
# module shape
# --------------------------------------------------------------------------


def test_module_is_pure_and_documents_fictional_fixtures():
    source = Path(rhoso_status.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"json", "dataclasses", "typing", "ostack_agent"}
    for word in ("open(", "subprocess", "socket", "os.", "shell"):
        assert word not in source
    assert "fixtures" in rhoso_status.__doc__
    assert "fictional, not\nverified in a lab" in rhoso_status.__doc__


def test_results_are_frozen():
    for value in (Condition("a", "False"), CrStatus("x", None, True), CrReport(CP, False)):
        with pytest.raises(dataclasses.FrozenInstanceError):
            value.kind = "y"  # type: ignore[misc]


@pytest.mark.parametrize(
    "kind",
    ["pods", "OpenStackControlPlane", "openstackcontrolplanes", "", "x\x1b[31mpassword=s3cr"],
)
def test_unknown_kind_rejected_without_echo(kind):
    with pytest.raises(ValueError) as err:
        parse_cr_status("{}", kind)
    assert str(err.value) == "unsupported custom resource kind"


def test_non_str_kind_rejected():
    with pytest.raises(ValueError):
        parse_cr_status("{}", None)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------


def test_controlplane_ready():
    report = parse_cr_status(_text("controlplane_ready.json"), CP)
    assert report.parsed and report.kind == CP and report.items_omitted == 0
    (cr,) = report.items
    assert cr == CrStatus(
        name="openstack", ready=True, stale=False, deployed_version="18.0.0-fictional.1"
    )
    assert verdict(report) == "OK"


def test_controlplane_not_ready():
    report = parse_cr_status(_text("controlplane_not_ready.json"), CP)
    (cr,) = report.items
    assert cr.ready is False and not cr.stale
    assert [c.type for c in cr.conditions_not_true] == [
        "Ready",
        "OpenStackControlPlaneNovaReady",
        "OpenStackControlPlaneTelemetryReady",
    ]
    assert cr.conditions_not_true[0] == Condition(
        type="Ready",
        status="False",
        reason="Error",
        message="OpenStackControlPlane Nova error occurred NovaAPI deployment not ready",
        severity="Warning",
    )
    assert cr.conditions_not_true[2].line() == (
        "OpenStackControlPlaneTelemetryReady | Unknown [Info] | Init | "
        "OpenStackControlPlane Telemetry not started"
    )
    assert verdict(report) == "DEGRADED"


def test_nodesets_mixed():
    report = parse_cr_status(_text("nodesets_mixed.json"), NS)
    assert report.parsed and len(report.items) == 2
    ok, failed = report.items
    assert ok == CrStatus(
        name="edpm-compute-0",
        ready=True,
        stale=False,
        deployed_version="18.0.0-fictional.1",
        deployed=True,
    )
    assert failed.name == "edpm-compute-1"
    assert failed.ready is False and failed.deployed is False
    assert failed.deployed_version is None
    assert [(c.type, c.severity) for c in failed.conditions_not_true] == [
        ("Ready", "Error"),
        ("DeploymentReady", "Error"),
        ("NodeSetDNSDataReady", "Info"),
    ]
    assert verdict(report) == "DEGRADED"


def test_ready_nodeset_alone_is_ok():
    doc = _doc("nodesets_mixed.json")
    doc["items"] = doc["items"][:1]
    assert verdict(_parse(doc, NS)) == "OK"


def test_fixture_kind_mismatch_is_unparsed():
    assert not parse_cr_status(_text("nodesets_mixed.json"), CP).parsed
    assert not parse_cr_status(_text("controlplane_ready.json"), NS).parsed


def test_deployed_only_read_for_nodesets():
    report = _parse(_cp(deployed=False))
    assert report.items[0].deployed is None
    assert verdict(report) == "OK"


# --------------------------------------------------------------------------
# only allowed fields reach the result
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name,kind",
    [
        ("controlplane_ready.json", CP),
        ("controlplane_not_ready.json", CP),
        ("nodesets_mixed.json", NS),
    ],
)
def test_spec_annotations_managed_fields_never_in_result(name, kind):
    assert any(marker in _text(name) for marker in MARKERS[:3])
    report = parse_cr_status(_text(name), kind)
    dumped = repr(report) + json.dumps(dataclasses.asdict(report))
    for marker in MARKERS + ("last-applied", "namespace", "lastTransitionTime", "2026-01"):
        assert marker not in dumped, marker


def test_unread_status_fields_ignored():
    report = _parse(_cp(secretHash="SPEC-MARKER-hash", containerImages={"x": "SPEC-MARKER-img"}))
    assert "SPEC-MARKER" not in repr(report)


# --------------------------------------------------------------------------
# cleaning and redaction
# --------------------------------------------------------------------------


def test_condition_message_redacted():
    doc = _doc("controlplane_not_ready.json")
    conditions = doc["status"]["conditions"]
    conditions[0]["message"] = "rabbit failed transport_url=rabbit://u:SECRET@h:5672/ check"
    conditions[2]["message"] = "db failed password=hunter2 for nova"
    conditions[3]["reason"] = "token=abc123def"
    report = _parse(doc)
    dumped = repr(report)
    for secret in ("SECRET", "hunter2", "abc123def"):
        assert secret not in dumped
    messages = [c.message for c in report.items[0].conditions_not_true]
    assert "***" in messages[0] and "rabbit failed" in messages[0]
    assert messages[1] == "db failed password=*** for nova"


def test_condition_strings_cleaned_and_capped():
    doc = _doc("controlplane_not_ready.json")
    condition = doc["status"]["conditions"][0]
    condition["message"] = "line1\nline2\x1b[31m red\x07 " + "x" * 1000
    condition["reason"] = "r" * 500
    condition["type"] = "T" * 500
    condition["severity"] = "S" * 500
    report = _parse(doc)
    shown = report.items[0].conditions_not_true[0]
    assert len(shown.message) <= 300
    assert shown.message.startswith("line1 line2 red")
    assert len(shown.reason) <= 64 and len(shown.type) <= 64 and len(shown.severity) <= 16
    for text in _strings(report):
        assert text.isprintable() and "\n" not in text


def test_deployed_version_cleaned_and_capped():
    report = _parse(_cp(deployedVersion="v" * 200 + "\x1b[2J"))
    assert len(report.items[0].deployed_version) <= 64
    assert "\x1b" not in report.items[0].deployed_version
    assert _parse(_cp(deployedVersion=18)).items[0].deployed_version is None


@pytest.mark.parametrize(
    "name",
    [
        "Openstack",
        "-openstack",
        "openstack-",
        "open_stack",
        "a..b",
        "a" * 254,
        "x" * 64,
        "",
        "evil\nname",
        "password=hunter2",
        "openstack\x1b[31m",
        12,
        None,
        True,
        ["openstack"],
    ],
)
def test_invalid_name_becomes_placeholder(name):
    doc = _cp()
    doc["metadata"]["name"] = name
    report = _parse(doc)
    assert report.items[0].name == NAME_PLACEHOLDER
    if isinstance(name, str) and name:
        assert name not in repr(report)


@pytest.mark.parametrize("name", ["openstack", "a", "edpm-compute-0", "a.b-c.d", "a" * 63])
def test_valid_names_kept(name):
    doc = _cp()
    doc["metadata"]["name"] = name
    assert _parse(doc).items[0].name == name


def test_long_valid_dotted_name_kept():
    name = ".".join(["a" * 63] * 4)[:253].rstrip(".")
    doc = _cp()
    doc["metadata"]["name"] = name
    assert _parse(doc).items[0].name == name


# --------------------------------------------------------------------------
# stale, ready and verdict
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "generation,observed,stale",
    [
        (3, 3, False),
        (3, 4, False),
        (3, 2, True),
        (3, None, True),
        (None, 3, True),
        (True, 3, True),
        (3, True, True),
        ("3", 3, True),
        (3, "3", True),
        (3, 2.5, True),
        (-1, 0, True),
    ],
)
def test_stale(generation, observed, stale):
    doc = _cp()
    if generation is None:
        del doc["metadata"]["generation"]
    else:
        doc["metadata"]["generation"] = generation
    if observed is None:
        del doc["status"]["observedGeneration"]
    else:
        doc["status"]["observedGeneration"] = observed
    report = _parse(doc)
    assert report.items[0].stale is stale
    assert verdict(report) == ("UNKNOWN" if stale else "OK")


def _with_ready(*statuses):
    conditions = [{"type": "Ready", "status": s} for s in statuses]
    conditions.append({"type": "OtherReady", "status": "True"})
    return _cp(conditions=conditions)


@pytest.mark.parametrize(
    "statuses,ready,expected",
    [
        (("True",), True, "OK"),
        (("False",), False, "DEGRADED"),
        (("Unknown",), None, "UNKNOWN"),
        ((), None, "UNKNOWN"),
        (("True", "False"), False, "DEGRADED"),
        (("True", "Unknown"), None, "UNKNOWN"),
        ((True,), None, "UNKNOWN"),
        (("true",), None, "UNKNOWN"),
        ((None,), None, "UNKNOWN"),
    ],
)
def test_ready_condition_drives_verdict(statuses, ready, expected):
    report = _parse(_with_ready(*statuses))
    assert report.items[0].ready is ready
    assert verdict(report) == expected


def test_non_ready_false_with_info_or_warning_reported_but_ok():
    conditions = [
        {"type": "Ready", "status": "True"},
        {"type": "AReady", "status": "False", "severity": "Info", "reason": "Requested"},
        {"type": "BReady", "status": "False", "severity": "Warning", "reason": "Error"},
    ]
    report = _parse(_cp(conditions=conditions))
    shown = report.items[0].conditions_not_true
    assert [(c.type, c.severity) for c in shown] == [("AReady", "Info"), ("BReady", "Warning")]
    assert verdict(report) == "OK"


def test_ready_condition_listed_first_even_after_cap():
    conditions = [{"type": f"C{i}Ready", "status": "False"} for i in range(30)]
    conditions.append({"type": "Ready", "status": "False", "message": "late"})
    report = _parse(_cp(conditions=conditions))
    cr = report.items[0]
    assert len(cr.conditions_not_true) == MAX_CONDITIONS
    assert cr.conditions_omitted == 31 - MAX_CONDITIONS
    assert cr.conditions_not_true[0].type == "Ready"
    assert cr.conditions_not_true[0].message == "late"


def test_nodeset_deployed_false_is_degraded_even_if_ready():
    doc = _doc("nodesets_mixed.json")
    item = doc["items"][0]
    item["status"]["deployed"] = False
    doc["items"] = [item]
    report = _parse(doc, NS)
    assert report.items[0].ready is True
    assert verdict(report) == "DEGRADED"


@pytest.mark.parametrize("deployed", [None, "false", 0, "SKIP"])
def test_nodeset_deployed_non_bool_is_none(deployed):
    doc = _doc("nodesets_mixed.json")
    item = doc["items"][0]
    if deployed == "SKIP":
        del item["status"]["deployed"]
    else:
        item["status"]["deployed"] = deployed
    doc["items"] = [item]
    report = _parse(doc, NS)
    assert report.items[0].deployed is None
    assert verdict(report) == "OK"


def test_items_omitted_never_ok():
    item = _cp()
    doc = {"kind": "List", "items": [copy.deepcopy(item) for _ in range(MAX_ITEMS + 3)]}
    report = _parse(doc)
    assert len(report.items) == MAX_ITEMS and report.items_omitted == 3
    assert verdict(report) == "UNKNOWN"
    doc["items"][0]["status"]["conditions"][0]["status"] = "False"
    assert verdict(_parse(doc)) == "DEGRADED"


def test_typed_list_kind_accepted():
    doc = {"kind": "OpenStackControlPlaneList", "items": [_cp()]}
    assert verdict(_parse(doc)) == "OK"


def test_items_without_kind_accepted():
    item = _cp()
    del item["kind"]
    assert verdict(_parse({"kind": "List", "items": [item]})) == "OK"


# --------------------------------------------------------------------------
# robustness
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "{",
        "[]",
        "null",
        "42",
        '"string"',
        "{}",
        '{"kind": "OpenStackControlPlane"}',
        '{"kind": "Pod", "metadata": {"name": "x"}}',
        '{"kind": "List"}',
        '{"kind": "List", "items": {}}',
        '{"kind": "List", "items": "x"}',
        '{"kind": "List", "items": [1]}',
        '{"kind": "List", "items": [null]}',
        '{"kind": "List", "items": [{"kind": "Pod", "metadata": {}}]}',
        '{"kind": 5, "metadata": {}}',
        "[" * 100000 + "]" * 100000,
        '{"a":' * 50000 + "1" + "}" * 50000,
    ],
)
def test_bad_input_is_unparsed_and_unknown(text):
    report = parse_cr_status(text, CP)
    assert report.parsed is False and report.items == ()
    assert verdict(report) == "UNKNOWN"


def test_non_str_text_is_unparsed():
    assert parse_cr_status(b"{}", CP).parsed is False  # type: ignore[arg-type]
    assert parse_cr_status(None, CP).parsed is False  # type: ignore[arg-type]


def test_empty_list_is_unknown():
    report = parse_cr_status('{"kind": "List", "items": []}', NS)
    assert report.parsed is True and report.items == ()
    assert verdict(report) == "UNKNOWN"


def test_oversized_input_not_decoded(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("json.loads must not be called")

    monkeypatch.setattr(rhoso_status.json, "loads", boom)
    report = parse_cr_status(" " * (MAX_INPUT_CHARS + 1), CP)
    assert report.parsed is False


def test_recursion_error_is_unparsed(monkeypatch):
    def deep(*args, **kwargs):
        raise RecursionError

    monkeypatch.setattr(rhoso_status.json, "loads", deep)
    assert parse_cr_status("{}", CP).parsed is False


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.__setitem__("status", "broken"),
        lambda d: d.__setitem__("status", None),
        lambda d: d.__setitem__("status", [1, 2]),
        lambda d: d.__delitem__("status"),
        lambda d: d.__setitem__("metadata", "broken"),
        lambda d: d.__setitem__("metadata", None),
        lambda d: d["status"].__setitem__("conditions", "broken"),
        lambda d: d["status"].__setitem__("conditions", {"type": "Ready"}),
        lambda d: d["status"].__setitem__("conditions", [1, None, "x", []]),
        lambda d: d["status"]["conditions"][0].__setitem__("type", ["Ready"]),
        lambda d: d["status"]["conditions"][0].__setitem__("type", {"a": 1}),
        lambda d: d["status"]["conditions"][0].__setitem__("message", 5),
        lambda d: d["status"]["conditions"][0].__setitem__("status", {"x": 1}),
        lambda d: d["metadata"].__setitem__("name", 5),
        lambda d: d["metadata"].__setitem__("generation", True),
        lambda d: d["metadata"].__setitem__("generation", 10**30),
        lambda d: d["status"].__setitem__("observedGeneration", 1e308),
    ],
)
def test_unexpected_types_do_not_raise_and_are_not_ok(mutate):
    doc = _doc("controlplane_not_ready.json")
    mutate(doc)
    report = _parse(doc)
    assert report.parsed is True and len(report.items) == 1
    assert verdict(report) in ("DEGRADED", "UNKNOWN")
    for text in _strings(report):
        assert isinstance(text, str)


def test_non_str_condition_fields_shown_as_dash():
    report = _parse(_cp(conditions=[{"type": 1, "status": None, "message": ["x"]}]))
    (cond,) = report.items[0].conditions_not_true
    assert cond == Condition(type="-", status="-", reason="-", message="-", severity="-")
    assert verdict(report) == "UNKNOWN"


# --------------------------------------------------------------------------
# fixture hygiene
# --------------------------------------------------------------------------


def test_fixtures_are_scrubbed_and_fictional():
    files = sorted(p for p in FIXTURES.rglob("*") if p.is_file())
    assert {p.relative_to(FIXTURES).as_posix() for p in files} == {
        "controlplane_ready.json",
        "controlplane_not_ready.json",
        "nodesets_mixed.json",
        "pods_nova_api.json",
        "logs/nova-api-0.log",
        "logs/nova-api-1.log",
    }
    for path in files:
        text = path.read_text(encoding="utf-8")
        for match in IPV4_RE.finditer(text):
            assert match.group(0).startswith(DOC_NETS[0]), (path.name, match.group(0))
        for match in FQDN_RE.finditer(text.lower()):
            assert match.group(0) in API_GROUPS, (path.name, match.group(0))
        assert "fictional" in text
        if path.suffix == ".log":
            # Log fixtures carry fake secrets on purpose (redaction tests);
            # every secret-looking line must be marked FAKE.
            for line in text.splitlines():
                if SECRET_RE.search(line):
                    assert "FAKE" in line, (path.name, line)
            assert re.fullmatch(r"nova-api-[0-9]+", path.stem), path.name
            continue
        assert not SECRET_RE.search(text), path.name
        doc = json.loads(text)
        items = doc["items"] if doc["kind"] == "List" else [doc]
        for item in items:
            name = item["metadata"]["name"]
            pattern = r"(edpm-compute|nova-api)-[0-9]+"
            assert name == "openstack" or re.fullmatch(pattern, name), name
