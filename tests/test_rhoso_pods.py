"""Tests for the RHOSO pod log source table and pod list parser (fictional fixtures)."""

import ast
import copy
import dataclasses
import json
import re
from pathlib import Path

import pytest

from ostack_agent import rhoso_pods
from ostack_agent.platform import rhosp
from ostack_agent.rhoso_pods import (
    CONTAINER_PLACEHOLDER,
    LOG_CONTAINERS,
    LOG_SOURCES,
    MAX_CONTAINERS,
    MAX_INPUT_CHARS,
    MAX_ITEMS,
    MAX_LOG_PODS,
    POD_PLACEHOLDER,
    ContainerStatus,
    LogTargets,
    Pod,
    PodReport,
    log_source,
    log_targets,
    parse_pods,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhoso"
SELECTOR_RE = re.compile(r"^[a-z0-9]([a-z0-9./-]*[a-z0-9])?=[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
MARKERS = ("SPEC-MARKER", "ANNOTATION-MARKER", "MANAGED-MARKER", "192.0.2.", "fictional")
EXPECTED = (
    "nova-api",
    "nova-scheduler",
    "nova-conductor",
    "placement-api",
    "neutron-server",
    "cinder-api",
    "cinder-scheduler",
    "glance-api",
    "keystone",
)


def _text():
    return (FIXTURES / "pods_nova_api.json").read_text(encoding="utf-8")


def _doc():
    return json.loads(_text())


def _parse(doc, service="nova-api"):
    return parse_pods(json.dumps(doc), service)


def _pod_obj(name, containers=("nova-api-log", "nova-api-api"), phase="Running"):
    return {
        "kind": "Pod",
        "metadata": {"name": name},
        "spec": {"containers": [{"name": c} for c in containers]},
        "status": {"phase": phase},
    }


def _list(*items, kind="List"):
    return {"apiVersion": "v1", "kind": kind, "items": list(items)}


# --------------------------------------------------------------------------
# module shape and LOG_SOURCES
# --------------------------------------------------------------------------


def test_module_is_pure_and_documents_unverified_table():
    source = Path(rhoso_pods.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"json", "types", "dataclasses", "typing", "ostack_agent"}
    for word in ("open(", "subprocess", "socket", "os.", "shell"):
        assert word not in source
    assert "not verified in a lab" in rhoso_pods.__doc__


def test_log_sources_cover_expected_services():
    assert tuple(LOG_SOURCES) == EXPECTED


def test_log_sources_are_subset_of_rhosp_services():
    assert set(LOG_SOURCES) <= set(rhosp.SERVICES)


@pytest.mark.parametrize("service", ["nova-compute", "cinder-volume"])
def test_data_plane_services_not_in_table(service):
    assert service not in LOG_SOURCES


def test_log_sources_is_read_only():
    with pytest.raises(TypeError):
        LOG_SOURCES["x"] = LOG_SOURCES["keystone"]  # type: ignore[index]


@pytest.mark.parametrize("service", EXPECTED)
def test_selectors_are_simple_equality(service):
    selector = LOG_SOURCES[service].selector
    assert SELECTOR_RE.fullmatch(selector), service
    for bad in (",", "!", " ", "in (", "=="):
        assert bad not in selector


@pytest.mark.parametrize("service", EXPECTED)
def test_container_candidates_are_valid_labels(service):
    containers = LOG_SOURCES[service].containers
    assert containers and isinstance(containers, tuple)
    assert len(set(containers)) == len(containers)
    for name in containers:
        assert rhoso_pods.valid_container_name(name), name
        assert name in LOG_CONTAINERS


@pytest.mark.parametrize("service", ["nova-compute", "Nova-API", "", "nova-api ", None, 1])
def test_unknown_service_rejected_without_echo(service):
    with pytest.raises(ValueError) as excinfo:
        log_source(service)
    if isinstance(service, str) and service:
        assert service not in str(excinfo.value).split(": ", 1)[0]
    with pytest.raises(ValueError):
        parse_pods("{}", service)
    with pytest.raises(ValueError):
        log_targets((), service)


def test_unknown_service_message_does_not_echo_input():
    with pytest.raises(ValueError) as excinfo:
        log_source("evil-INPUT-marker")
    assert "INPUT-marker" not in str(excinfo.value)


# --------------------------------------------------------------------------
# parse_pods: fixture
# --------------------------------------------------------------------------


def test_fixture_parses_allowlisted_fields():
    report = parse_pods(_text(), "nova-api")
    assert report == PodReport(
        service="nova-api",
        parsed=True,
        pods=(
            Pod(
                name="nova-api-1",
                phase="Pending",
                containers=("nova-api-log", "nova-api-api"),
                statuses=(
                    ContainerStatus("nova-api-api", ready=False, restart_count=7),
                    ContainerStatus("nova-api-log", ready=True, restart_count=0),
                ),
            ),
            Pod(
                name="nova-api-0",
                phase="Running",
                containers=("nova-api-log", "nova-api-api"),
                statuses=(
                    ContainerStatus("nova-api-api", ready=True, restart_count=0),
                    ContainerStatus("nova-api-log", ready=True, restart_count=0),
                ),
            ),
        ),
    )


def test_fixture_has_secret_like_env_and_two_phases():
    doc = _doc()
    assert len(doc["items"]) >= 2
    phases = {item["status"]["phase"] for item in doc["items"]}
    assert "Running" in phases and phases - {"Running"}
    text = _text()
    assert '"env"' in text and "SPEC-MARKER-env-value" in text


def test_spec_env_annotations_managed_fields_never_in_result():
    result = repr(parse_pods(_text(), "nova-api"))
    for marker in MARKERS:
        assert marker not in result
    for word in ("env", "args", "command", "volume", "annotation", "managed", "CrashLoop"):
        assert word not in result


def test_results_are_frozen():
    report = parse_pods(_text(), "nova-api")
    for obj in (report, report.pods[0], report.pods[0].statuses[0], LogTargets()):
        with pytest.raises(dataclasses.FrozenInstanceError):
            obj.name = "x"  # type: ignore[misc]


@pytest.mark.parametrize("kind", ["List", "PodList"])
def test_list_kinds_accepted(kind):
    report = _parse(_list(_pod_obj("nova-api-0"), kind=kind))
    assert report.parsed and report.pods[0].name == "nova-api-0"


def test_items_without_kind_accepted():
    obj = _pod_obj("nova-api-0")
    del obj["kind"]
    assert _parse(_list(obj)).parsed


def test_empty_list_parses():
    report = _parse(_list())
    assert report.parsed and report.pods == () and report.items_omitted == 0


# --------------------------------------------------------------------------
# parse_pods: untrusted input
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        "null",
        '{"kind": "Pod", "metadata": {"name": "nova-api-0"}}',
        '{"kind": "Secret", "items": []}',
        '{"kind": "List"}',
        '{"kind": "List", "items": {}}',
        '{"kind": "List", "items": [1]}',
        '{"kind": "List", "items": [{"kind": "Secret"}]}',
        '{"items": []}',
    ],
)
def test_unknown_shapes_not_parsed(text):
    report = parse_pods(text, "nova-api")
    assert report == PodReport(service="nova-api", parsed=False)


@pytest.mark.parametrize("value", [None, b"{}", 1])
def test_non_str_text_not_parsed(value):
    assert parse_pods(value, "nova-api").parsed is False  # type: ignore[arg-type]


def test_too_large_input_not_parsed():
    text = json.dumps(_list()) + " " * MAX_INPUT_CHARS
    assert parse_pods(text, "nova-api").parsed is False


def test_deep_nesting_not_parsed():
    text = '{"kind": "List", "items": [' + "[" * 100000 + "]" * 100000 + "]}"
    assert parse_pods(text, "nova-api").parsed is False


def test_huge_integer_rejected_before_int():
    text = '{"kind": "List", "items": [], "x": ' + "9" * 50000 + "}"
    assert parse_pods(text, "nova-api").parsed is False


def test_normal_integers_accepted():
    obj = _pod_obj("nova-api-0")
    obj["status"]["containerStatuses"] = [
        {"name": "nova-api-api", "ready": True, "restartCount": 10**17}
    ]
    report = _parse(_list(obj))
    assert report.pods[0].statuses[0].restart_count == 10**17


def test_items_capped():
    items = [_pod_obj(f"nova-api-{i}") for i in range(MAX_ITEMS + 5)]
    report = _parse(_list(*items))
    assert len(report.pods) == MAX_ITEMS
    assert report.items_omitted == 5


def test_containers_capped():
    obj = _pod_obj("nova-api-0", containers=[f"c{i}" for i in range(MAX_CONTAINERS + 4)])
    assert len(_parse(_list(obj)).pods[0].containers) == MAX_CONTAINERS


@pytest.mark.parametrize(
    "name",
    [
        "-x",
        "pod/../x",
        "nova api",
        "nova=api",
        "Nova-API-0",
        "x" * 254,
        "",
        "nova-api-0\n",
        "nova-api-0\x1b[31m",
        None,
        7,
    ],
)
def test_invalid_pod_name_becomes_placeholder(name):
    report = _parse(_list(_pod_obj(name)))
    assert report.pods[0].name == POD_PLACEHOLDER
    assert log_targets(report.pods, "nova-api") == LogTargets(targets=(), skipped=1)


@pytest.mark.parametrize("name", ["-c", "Nova-api-log", "a" * 64, "a.b", "x y", None, 3])
def test_invalid_container_name_becomes_placeholder(name):
    obj = _pod_obj("nova-api-0", containers=[name])
    obj["status"]["containerStatuses"] = [{"name": name, "ready": "yes", "restartCount": -1}]
    pod = _parse(_list(obj)).pods[0]
    assert pod.containers == (CONTAINER_PLACEHOLDER,)
    assert pod.statuses == (ContainerStatus(CONTAINER_PLACEHOLDER, None, None),)


@pytest.mark.parametrize("phase", ["running", "Evil\x1b[0m", 1, None, "Running "])
def test_unknown_phase_is_empty(phase):
    assert _parse(_list(_pod_obj("nova-api-0", phase=phase))).pods[0].phase == "-"


def test_wrong_field_types_ignored():
    obj = {"kind": "Pod", "metadata": [], "spec": "x", "status": [1]}
    pod = _parse(_list(obj)).pods[0]
    assert pod == Pod(name=POD_PLACEHOLDER, phase="-")


def test_bool_restart_count_ignored():
    obj = _pod_obj("nova-api-0")
    obj["status"]["containerStatuses"] = [{"name": "nova-api-log", "restartCount": True}]
    assert _parse(_list(obj)).pods[0].statuses[0].restart_count is None


# --------------------------------------------------------------------------
# log_targets
# --------------------------------------------------------------------------


def test_fixture_targets_sorted_by_pod_name():
    report = parse_pods(_text(), "nova-api")
    assert log_targets(report.pods, "nova-api") == LogTargets(
        targets=(("nova-api-0", "nova-api-log"), ("nova-api-1", "nova-api-log")),
        skipped=0,
    )


def test_candidate_order_decides_container():
    pods = _parse(_list(_pod_obj("nova-api-0", containers=("nova-api-api", "nova-api-log")))).pods
    assert log_targets(pods, "nova-api").targets == (("nova-api-0", "nova-api-log"),)


def test_second_candidate_used_when_first_missing():
    pods = _parse(_list(_pod_obj("nova-api-0", containers=("sidecar", "nova-api-api")))).pods
    assert log_targets(pods, "nova-api").targets == (("nova-api-0", "nova-api-api"),)


def test_pods_without_candidate_are_skipped():
    pods = _parse(
        _list(
            _pod_obj("nova-api-2", containers=("other",)),
            _pod_obj("nova-api-1"),
            _pod_obj("nova-api-0", containers=()),
        )
    ).pods
    assert log_targets(pods, "nova-api") == LogTargets(
        targets=(("nova-api-1", "nova-api-log"),), skipped=2
    )


def test_targets_use_service_candidates_only():
    pods = parse_pods(_text(), "keystone").pods
    assert log_targets(pods, "keystone") == LogTargets(targets=(), skipped=2)


def test_conductor_cells_pick_own_container():
    pods = _parse(
        _list(
            _pod_obj("nova-cell1-conductor-0", containers=("nova-cell1-conductor-conductor",)),
            _pod_obj("nova-cell0-conductor-0", containers=("nova-cell0-conductor-conductor",)),
        ),
        "nova-conductor",
    ).pods
    assert log_targets(pods, "nova-conductor").targets == (
        ("nova-cell0-conductor-0", "nova-cell0-conductor-conductor"),
        ("nova-cell1-conductor-0", "nova-cell1-conductor-conductor"),
    )


def test_hand_built_invalid_pod_never_targeted():
    pods = (Pod(name="-x", phase="Running", containers=("nova-api-log",)), "not-a-pod")
    assert log_targets(pods, "nova-api") == LogTargets(targets=(), skipped=2)  # type: ignore[arg-type]


def test_targets_deterministic():
    doc = _list(*[_pod_obj(f"nova-api-{i}") for i in (3, 1, 2)])
    reversed_doc = copy.deepcopy(doc)
    reversed_doc["items"].reverse()
    a = log_targets(_parse(doc).pods, "nova-api")
    b = log_targets(_parse(reversed_doc).pods, "nova-api")
    assert a == b
    assert [pod for pod, _ in a.targets] == ["nova-api-1", "nova-api-2", "nova-api-3"]


def test_duplicate_pod_names_read_once():
    pods = (
        Pod(name="nova-api-1", phase="Running", containers=("nova-api-api",)),
        Pod(name="nova-api-0", phase="Running", containers=("nova-api-log",)),
        Pod(name="nova-api-1", phase="Running", containers=("nova-api-log",)),
        Pod(name="nova-api-0", phase="Running", containers=("nova-api-log",)),
    )
    result = log_targets(pods, "nova-api")
    assert result == LogTargets(
        targets=(("nova-api-0", "nova-api-log"), ("nova-api-1", "nova-api-api")),
        skipped=2,
    )
    assert log_targets(tuple(reversed(pods)), "nova-api") == result


def test_targets_capped_at_max_log_pods_and_rest_counted():
    assert MAX_LOG_PODS == 16
    count = MAX_LOG_PODS + 5
    doc = _list(*[_pod_obj(f"nova-api-{i:02d}") for i in range(count)])
    result = log_targets(_parse(doc).pods, "nova-api")
    assert len(result.targets) == MAX_LOG_PODS
    assert result.omitted == 5
    assert result.skipped == 0
    assert [pod for pod, _ in result.targets] == [f"nova-api-{i:02d}" for i in range(MAX_LOG_PODS)]


def test_no_omitted_at_limit():
    doc = _list(*[_pod_obj(f"nova-api-{i:02d}") for i in range(MAX_LOG_PODS)])
    assert log_targets(_parse(doc).pods, "nova-api").omitted == 0
