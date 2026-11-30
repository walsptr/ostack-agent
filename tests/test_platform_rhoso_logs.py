"""Tests for RhosoAdapter.fetch_logs (oc get pods + oc logs per pod) with a fake runner.

No real oc or cluster: the runner and the clock are injected; pod lists and
logs are fictional fixture bytes from tests/fixtures/rhoso/ or built here.
"""

import datetime
import json
from pathlib import Path
from typing import Dict, List

import pytest

from ostack_agent import rhoso_status
from ostack_agent.platform import rhoso
from ostack_agent.platform.base import LogResult, NodeError, PlatformError, RunResult
from ostack_agent.platform.rhoso import (
    MAX_ERROR_LEN,
    MAX_LOG_BYTES,
    MAX_LOG_RECORDS,
    NODE_NOT_SUPPORTED,
    RhosoAdapter,
)
from ostack_agent.readonly import ReadOnlyViolation
from ostack_agent.rhoso_pods import MAX_LOG_PODS

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rhoso"
PODS_JSON = (FIXTURES / "pods_nova_api.json").read_bytes()
LOG0 = (FIXTURES / "logs" / "nova-api-0.log").read_bytes()
LOG1 = (FIXTURES / "logs" / "nova-api-1.log").read_bytes()

NOW = datetime.datetime(2026, 1, 15, 11, 0, 0, tzinfo=datetime.timezone.utc)
HOUR = datetime.timedelta(hours=1)
REQ_A = "req-aaaaaaaa-1111-4222-8333-000000000001"

PODS_ARGV = [
    "oc",
    "get",
    "pods",
    "--namespace=openstack",
    "--selector=service=nova-api",
    "-o",
    "json",
]


def logs_argv(pod: str, container: str = "nova-api-log", seconds: int = 3600) -> List[str]:
    return [
        "oc",
        "logs",
        pod,
        "--namespace=openstack",
        f"--container={container}",
        f"--since={seconds}s",
        "--tail=2000",
    ]


def ok(stdout: bytes) -> RunResult:
    return RunResult(0, stdout, b"")


class FakeOc:
    """Records argv; answers ``get pods`` with ``pods`` and ``logs`` per pod name."""

    def __init__(self, pods, logs: Dict[str, object]) -> None:  # type: ignore[no-untyped-def]
        self.pods = pods
        self.logs = logs
        self.calls: List[List[str]] = []

    def __call__(self, argv: List[str]) -> RunResult:
        self.calls.append(list(argv))
        answer = self.pods if argv[1] == "get" else self.logs[argv[2]]
        if isinstance(answer, BaseException):
            raise answer
        return answer  # type: ignore[return-value]


def fixture_oc(**overrides) -> FakeOc:  # type: ignore[no-untyped-def]
    logs = {"nova-api-0": ok(LOG0), "nova-api-1": ok(LOG1)}
    logs.update(overrides)
    return FakeOc(ok(PODS_JSON), logs)


def adapter(fake: FakeOc, now: datetime.datetime = NOW) -> RhosoAdapter:
    return RhosoAdapter(runner=fake, now=lambda: now)


def pod_list(*names: str, containers=("nova-api-log",)) -> bytes:  # type: ignore[no-untyped-def]
    items = [
        {
            "kind": "Pod",
            "metadata": {"name": name},
            "spec": {"containers": [{"name": c} for c in containers]},
            "status": {"phase": "Running"},
        }
        for name in names
    ]
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": items}).encode()


def line(minute: int, message: str, req: str = REQ_A) -> bytes:
    return (
        f"2026-01-15 10:{minute:02d}:00.000 1 INFO nova.api [{req} - - - - -] {message}\n"
    ).encode()


def lines(result: LogResult) -> List[str]:
    return [
        f"{r.timestamp.isoformat() if r.timestamp else '-'} {r.node} {r.level} {r.message}"
        for r in result.records
    ]


# --------------------------------------------------------------------------
# happy path: exact argv, merge, since filter
# --------------------------------------------------------------------------


def test_exact_argv_sequence_pods_then_logs_by_pod_name() -> None:
    fake = fixture_oc()
    adapter(fake).fetch_logs("nova-api", since=HOUR)
    # Fixture lists nova-api-1 before nova-api-0: logs are read in name order.
    assert fake.calls == [PODS_ARGV, logs_argv("nova-api-0"), logs_argv("nova-api-1")]


def test_since_passed_to_oc_and_filtered_on_client() -> None:
    fake = fixture_oc()
    since = datetime.timedelta(minutes=54)  # cutoff 10:06:00, inclusive
    result = adapter(fake).fetch_logs("nova-api", since=since)
    assert fake.calls[1:] == [
        logs_argv("nova-api-0", seconds=3240),
        logs_argv("nova-api-1", seconds=3240),
    ]
    assert [(r.node, r.timestamp.strftime("%H:%M")) for r in result.records] == [  # type: ignore[union-attr]
        ("nova-api-0", "10:06"),
        ("nova-api-1", "10:07"),
        ("nova-api-0", "10:08"),
    ]


def test_nothing_newer_than_cutoff_is_empty() -> None:
    result = adapter(fixture_oc()).fetch_logs("nova-api", since=datetime.timedelta(minutes=30))
    assert result == LogResult()


def test_records_merged_across_pods_in_timestamp_order() -> None:
    result = adapter(fixture_oc()).fetch_logs("nova-api", since=HOUR)
    assert result.skipped == ()
    assert result.errors == ()
    stamps = [r.timestamp for r in result.records if r.timestamp is not None]
    assert stamps == sorted(stamps)
    assert all(t.tzinfo == datetime.timezone.utc for t in stamps)
    nodes = [r.node for r in result.records if r.timestamp is not None]
    assert nodes == [
        "nova-api-0",  # 10:05:00.100
        "nova-api-1",  # 10:05:00.500
        "nova-api-0",  # 10:05:01
        "nova-api-0",  # 10:06
        "nova-api-1",  # 10:07
        "nova-api-0",  # 10:08
    ]
    assert {r.service for r in result.records} == {"nova-api"}
    # The line older than the cutoff is gone.
    assert not any("older than the cutoff" in r.message for r in result.records)


def test_continuation_lines_stay_with_their_record() -> None:
    result = adapter(fixture_oc()).fetch_logs("nova-api", since=HOUR)
    records = list(result.records)
    index = next(i for i, r in enumerate(records) if r.level == "ERROR")
    follow = records[index + 1 : index + 3]
    assert [r.timestamp for r in follow] == [None, None]
    assert [r.node for r in follow] == ["nova-api-0", "nova-api-0"]
    assert "wsgi.py" in follow[0].message
    assert "FictionalFault" in follow[1].message


def test_naive_clock_is_read_as_utc() -> None:
    naive = NOW.replace(tzinfo=None)
    a = adapter(fixture_oc(), now=naive).fetch_logs("nova-api", since=HOUR)
    b = adapter(fixture_oc()).fetch_logs("nova-api", since=HOUR)
    assert a == b


# --------------------------------------------------------------------------
# redaction and line splitting
# --------------------------------------------------------------------------


def test_fixture_secrets_never_reach_records() -> None:
    assert b"password=FAKEpass123" in LOG0
    assert b"transport_url=rabbit://FAKEuser:FAKE-not-a-secret@" in LOG0
    result = adapter(fixture_oc()).fetch_logs("nova-api", since=HOUR)
    text = repr(result)
    for secret in ("FAKEpass123", "FAKE-not-a-secret"):
        assert secret not in text
    (rabbit,) = [r for r in result.records if "transport_url" in r.message]
    assert ":***@192.0.2.10" in rabbit.message
    assert "password=***" in rabbit.message


def test_split_only_on_newline() -> None:
    # \x0b /   must not separate a secret key from its value.
    data = (
        "2026-01-15 10:30:00.000 1 INFO nova.api [-] a\x0bpassword=FAKEsplit1"
        " b transport_url=rabbit://FAKEu:FAKEsplit2@192.0.2.10/\r\n"
    ).encode()
    fake = FakeOc(ok(pod_list("nova-api-0")), {"nova-api-0": ok(data)})
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert len(result.records) == 1
    assert "FAKEsplit" not in repr(result)


def test_log_stdout_capped_in_bytes_newest_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_LOG_BYTES == 2 * 1024 * 1024
    data = b"".join(line(m, f"msg-{m:02d}") for m in range(10, 20))
    monkeypatch.setattr(rhoso, "MAX_LOG_BYTES", len(line(19, "msg-19")) * 3 + 5)
    fake = FakeOc(ok(pod_list("nova-api-0")), {"nova-api-0": ok(data)})
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    # Partial oldest line dropped; the three newest whole lines kept.
    assert [r.message.rsplit(" ", 1)[-1] for r in result.records] == [
        "msg-17",
        "msg-18",
        "msg-19",
    ]


def test_invalid_utf8_in_log_is_replaced() -> None:
    data = line(30, "bad").replace(b"bad", b"bad\xff\xfe")
    fake = FakeOc(ok(pod_list("nova-api-0")), {"nova-api-0": ok(data)})
    (record,) = adapter(fake).fetch_logs("nova-api", since=HOUR).records
    assert "bad" in record.message


# --------------------------------------------------------------------------
# req-id filter
# --------------------------------------------------------------------------


def test_req_id_keeps_matching_records_and_continuations() -> None:
    fake = fixture_oc()
    result = adapter(fake).fetch_logs("nova-api", since=HOUR, req_id="req-" + REQ_A[4:].upper())
    # The req-id is not sent to oc; it is filtered on the client.
    assert fake.calls == [PODS_ARGV, logs_argv("nova-api-0"), logs_argv("nova-api-1")]
    stamped = [r for r in result.records if r.timestamp is not None]
    assert [r.node for r in stamped] == ["nova-api-0", "nova-api-0", "nova-api-1"]
    assert all(REQ_A in r.request_ids for r in stamped)
    assert len(result.records) == 5  # two traceback continuation lines
    assert not any("flavors" in r.message or "servers/detail" in r.message for r in stamped)


def test_req_id_without_match_is_empty() -> None:
    req = "req-00000000-0000-4000-8000-000000000000"
    result = adapter(fixture_oc()).fetch_logs("nova-api", since=HOUR, req_id=req)
    assert result == LogResult()


# --------------------------------------------------------------------------
# validation before any oc call
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"service": "ovn-controller"},
        {"service": "secrets"},
        {"service": None},
        {"req_id": "req-*"},
        {"req_id": "--all"},
        {"since": datetime.timedelta(0)},
        {"since": datetime.timedelta(seconds=-5)},
        {"since": datetime.timedelta(days=31)},
        {"since": 3600},
        {"node": "nova-api-0"},
        {"node": ""},
    ],
)
def test_invalid_input_never_calls_runner(kwargs) -> None:  # type: ignore[no-untyped-def]
    fake = fixture_oc()
    args = {"service": "nova-api", "since": HOUR, **kwargs}
    service = args.pop("service")
    with pytest.raises(ValueError) as info:
        adapter(fake).fetch_logs(service, **args)
    assert fake.calls == []
    message = str(info.value)
    for value in kwargs.values():
        if isinstance(value, str) and value:
            assert value not in message


def test_node_message_is_fixed() -> None:
    with pytest.raises(ValueError, match="^" + NODE_NOT_SUPPORTED + "$"):
        adapter(fixture_oc()).fetch_logs("nova-api", since=HOUR, node="evil-$(id)")


# --------------------------------------------------------------------------
# pod list failures
# --------------------------------------------------------------------------

SECRET_STDERR = b"error: token=abc password=hunter2 Forbidden\x1b[31m " + b"x" * 400


def test_pod_list_exit_is_short_redacted_error_and_no_logs() -> None:
    fake = FakeOc(RunResult(1, b"", SECRET_STDERR), {})
    with pytest.raises(PlatformError) as info:
        adapter(fake).fetch_logs("nova-api", since=HOUR)
    message = str(info.value)
    assert message.startswith("oc get pods failed (exit 1): ")
    assert len(message) <= MAX_ERROR_LEN
    for secret in ("abc", "hunter2", "\x1b"):
        assert secret not in message
    assert fake.calls == [PODS_ARGV]


@pytest.mark.parametrize(
    "exc,message",
    [
        (TimeoutError("t"), "oc timed out after 60s"),
        (FileNotFoundError("oc"), "oc client not found"),
        (PermissionError("p"), "oc could not be started"),
    ],
)
def test_pod_list_runner_exceptions(exc, message) -> None:  # type: ignore[no-untyped-def]
    fake = FakeOc(exc, {})
    with pytest.raises(PlatformError, match="^" + message + "$"):
        adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert fake.calls == [PODS_ARGV]


def test_pod_list_capped_in_bytes_before_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    assert rhoso.MAX_INPUT_CHARS == rhoso_status.MAX_INPUT_CHARS
    monkeypatch.setattr(rhoso, "MAX_INPUT_CHARS", len(PODS_JSON) - 1)
    fake = fixture_oc()
    with pytest.raises(PlatformError, match="^pod list too large$"):
        adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert fake.calls == [PODS_ARGV]


def test_pod_list_limit_counts_bytes_not_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    doc = json.loads(PODS_JSON)
    doc["items"][0]["metadata"]["annotations"]["x"] = "é" * 50
    data = json.dumps(doc, ensure_ascii=False).encode()
    monkeypatch.setattr(rhoso, "MAX_INPUT_CHARS", len(data) - 10)
    assert len(data.decode()) <= rhoso.MAX_INPUT_CHARS
    with pytest.raises(PlatformError, match="too large"):
        adapter(FakeOc(ok(data), {})).fetch_logs("nova-api", since=HOUR)


@pytest.mark.parametrize("stdout", [b"not json", b'{"kind": "Pod"}', b"", b"\xff\xfe"])
def test_unrecognized_pod_list(stdout: bytes) -> None:
    fake = FakeOc(ok(stdout), {})
    with pytest.raises(PlatformError, match="^pod list not recognized$"):
        adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert fake.calls == [PODS_ARGV]


def test_no_targets_is_empty_result_with_skipped_pods() -> None:
    fake = FakeOc(ok(PODS_JSON), {})
    result = adapter(fake).fetch_logs("keystone", since=HOUR)
    assert result == LogResult(records=(), skipped=("nova-api-0", "nova-api-1"), errors=())
    assert len(fake.calls) == 1


def test_empty_pod_list_is_empty_result() -> None:
    fake = FakeOc(ok(pod_list()), {})
    assert adapter(fake).fetch_logs("nova-api", since=HOUR) == LogResult()


def test_skipped_pods_listed_next_to_read_pods() -> None:
    items = (
        json.loads(pod_list("nova-api-0"))["items"]
        + json.loads(pod_list("nova-api-9", containers=("other",)))["items"]
    )
    data = json.dumps({"kind": "List", "items": items}).encode()
    fake = FakeOc(ok(data), {"nova-api-0": ok(line(30, "x"))})
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert result.skipped == ("nova-api-9",)
    assert len(result.records) == 1


# --------------------------------------------------------------------------
# dedup and pod limit
# --------------------------------------------------------------------------


def test_duplicate_pods_read_once() -> None:
    fake = FakeOc(
        ok(pod_list("nova-api-1", "nova-api-0", "nova-api-1")),
        {"nova-api-0": ok(b""), "nova-api-1": ok(b"")},
    )
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert fake.calls == [PODS_ARGV, logs_argv("nova-api-0"), logs_argv("nova-api-1")]
    assert result == LogResult()


def test_pods_over_limit_are_reported_not_dropped_silently() -> None:
    names = [f"nova-api-{i:02d}" for i in range(MAX_LOG_PODS + 4)]
    fake = FakeOc(ok(pod_list(*names)), {n: ok(b"") for n in names})
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert len(fake.calls) == 1 + MAX_LOG_PODS
    assert [c[2] for c in fake.calls[1:]] == names[:MAX_LOG_PODS]
    assert result.errors == (NodeError("pods", f"4 more pods not read (limit {MAX_LOG_PODS})"),)


def test_pods_over_parser_limit_are_counted_too() -> None:
    names = [f"nova-api-{i:02d}" for i in range(rhoso_status.MAX_ITEMS + 8)]
    fake = FakeOc(ok(pod_list(*names)), {n: ok(b"") for n in names})
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    omitted = len(names) - MAX_LOG_PODS
    assert result.errors == (
        NodeError("pods", f"{omitted} more pods not read (limit {MAX_LOG_PODS})"),
    )


# --------------------------------------------------------------------------
# record limit
# --------------------------------------------------------------------------


def test_total_records_capped_newest_whole_groups_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_LOG_RECORDS == 5000
    monkeypatch.setattr(rhoso, "MAX_LOG_RECORDS", 4)
    pod0 = line(10, "a") + line(20, "b") + b"  continuation-b1\n  continuation-b2\n"
    pod1 = line(15, "c") + line(30, "d")
    fake = FakeOc(
        ok(pod_list("nova-api-0", "nova-api-1")),
        {"nova-api-0": ok(pod0), "nova-api-1": ok(pod1)},
    )
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    # Newest first: d (1), b + 2 continuations (3) = 4; c and a dropped.
    assert [r.message.strip().rsplit(" ", 1)[-1] for r in result.records] == [
        "b",
        "continuation-b1",
        "continuation-b2",
        "d",
    ]


# --------------------------------------------------------------------------
# per-pod failures
# --------------------------------------------------------------------------


def test_one_pod_failing_keeps_the_other() -> None:
    stderr = (
        b'Error from server (BadRequest): container "nova-api-log" in pod "nova-api-1"'
        b" is waiting to start: password=hunter2\n"
    )
    fake = fixture_oc(**{"nova-api-1": RunResult(1, b"", stderr)})
    result = adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert {r.node for r in result.records} == {"nova-api-0"}
    (error,) = result.errors
    assert error.node == "nova-api-1"
    assert error.message.startswith("oc logs failed (exit 1): Error from server (BadRequest)")
    assert "hunter2" not in error.message
    assert len(error.message) <= MAX_ERROR_LEN


@pytest.mark.parametrize(
    "exc,message",
    [
        (TimeoutError("t"), "oc timed out after 60s"),
        (FileNotFoundError("oc"), "oc client not found"),
        (OSError("o"), "oc could not be started"),
    ],
)
def test_pod_runner_exceptions_are_per_pod(exc, message) -> None:  # type: ignore[no-untyped-def]
    result = adapter(fixture_oc(**{"nova-api-0": exc})).fetch_logs("nova-api", since=HOUR)
    assert result.errors == (NodeError("nova-api-0", message),)
    assert {r.node for r in result.records} == {"nova-api-1"}


def test_every_pod_failing_raises_with_per_pod_errors() -> None:
    fake = fixture_oc(
        **{
            "nova-api-0": RunResult(1, b"", SECRET_STDERR),
            "nova-api-1": TimeoutError("t"),
        }
    )
    with pytest.raises(PlatformError) as info:
        adapter(fake).fetch_logs("nova-api", since=HOUR)
    message = str(info.value)
    assert message.startswith("all pods failed: nova-api-0: oc logs failed (exit 1)")
    assert len(message) <= MAX_ERROR_LEN
    assert "hunter2" not in message
    assert [e.node for e in info.value.errors] == ["nova-api-0", "nova-api-1"]
    assert info.value.errors[1].message == "oc timed out after 60s"
    for error in info.value.errors:
        assert "hunter2" not in error.message and len(error.message) <= MAX_ERROR_LEN


def test_partial_failure_with_pods_over_limit_does_not_count_limit_as_failure() -> None:
    names = [f"nova-api-{i:02d}" for i in range(MAX_LOG_PODS + 1)]
    logs: Dict[str, object] = {n: RunResult(1, b"", b"") for n in names}
    logs[names[0]] = ok(b"")
    result = adapter(FakeOc(ok(pod_list(*names)), logs)).fetch_logs("nova-api", since=HOUR)
    assert len(result.errors) == MAX_LOG_PODS  # 15 pods failed + the limit entry
    assert result.errors[-1].node == "pods"


# --------------------------------------------------------------------------
# guard
# --------------------------------------------------------------------------


def test_guard_violation_on_pod_list_propagates_before_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(argv, namespace):  # type: ignore[no-untyped-def]
        raise ReadOnlyViolation("refused")

    monkeypatch.setattr(rhoso, "check_oc_argv", refuse)
    fake = fixture_oc()
    with pytest.raises(ReadOnlyViolation):
        adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert fake.calls == []


def test_guard_runs_on_every_argv_right_before_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[List[str]] = []
    real = rhoso.check_oc_argv

    def record(argv, namespace):  # type: ignore[no-untyped-def]
        seen.append(["oc", *argv])
        return real(argv, namespace=namespace)

    monkeypatch.setattr(rhoso, "check_oc_argv", record)
    fake = fixture_oc()
    adapter(fake).fetch_logs("nova-api", since=HOUR)
    for argv in fake.calls:
        assert argv in seen


def test_guard_violation_on_logs_is_raised_not_turned_into_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = rhoso.check_oc_argv

    def refuse_logs(argv, namespace):  # type: ignore[no-untyped-def]
        if argv[0] == "logs":
            raise ReadOnlyViolation("refused")
        return real(argv, namespace=namespace)

    monkeypatch.setattr(rhoso, "check_oc_argv", refuse_logs)
    fake = fixture_oc()
    with pytest.raises(ReadOnlyViolation):
        adapter(fake).fetch_logs("nova-api", since=HOUR)
    assert fake.calls == [PODS_ARGV]
