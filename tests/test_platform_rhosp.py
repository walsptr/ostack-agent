"""Tests for platform/base.py and platform/rhosp.py with a fake ssh runner.

No real ssh or network: the runner is injected and returns fixture bytes.
"""

import dataclasses
import datetime
import inspect
import re
import subprocess  # nosec B404 - only for TimeoutExpired
from pathlib import Path

import pytest

from ostack_agent.config import Config, Node
from ostack_agent.normalize import format_record
from ostack_agent.platform import base, rhosp
from ostack_agent.platform.base import LogResult, PlatformAdapter, PlatformError
from ostack_agent.platform.rhosp import (
    SERVICES,
    RhospAdapter,
    RunResult,
    grep_req_command,
    ssh_argv,
    tail_command,
)

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "tests" / "fixtures" / "rhosp" / "logs"
LOG0 = (LOGS / "nova-compute.log").read_bytes()
LOG1 = (LOGS / "nova-compute-1.log").read_bytes()
WRAPPER = ROOT / "node-wrapper" / "ostack-node-wrapper.sh"
UTC = datetime.timezone.utc

REQ1 = "req-11111111-aaaa-4bbb-8ccc-000000000001"
REQ3 = "req-33333333-cccc-4ddd-8eee-000000000003"
SVC = "nova-compute"

N0 = Node(name="compute-0", address="compute-0.example.test")
N1 = Node(name="compute-1", address="192.0.2.21")
CFG = Config(platform="rhosp", ssh_user="ostack-ro", nodes=(N0, N1))
NOW = datetime.datetime(2026, 1, 15, 10, 30, tzinfo=UTC)
HOUR = datetime.timedelta(hours=1)

EXPECTED_OPTS = [
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "StrictHostKeyChecking=yes",
    "-o",
    "ConnectTimeout=10",
    "-o",
    "ForwardAgent=no",
    "-o",
    "ForwardX11=no",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "PermitLocalCommand=no",
    "-o",
    "RequestTTY=no",
    "-o",
    "UpdateHostKeys=no",
]


class FakeRunner:
    """Returns a per-address RunResult (or raises a per-address exception)."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, argv):
        assert isinstance(argv, list)
        assert all(isinstance(a, str) for a in argv)
        self.calls.append(argv)
        address = argv[-2]
        response = self.responses[address]
        if isinstance(response, BaseException):
            raise response
        return response


def ok(data):
    return RunResult(0, data, b"")


def adapter(responses, cfg=CFG, now=NOW):
    runner = FakeRunner(responses)
    return RhospAdapter(cfg, runner=runner, now=lambda: now), runner


# --------------------------------------------------------------------------
# AC1: abstract interface, no generic command method
# --------------------------------------------------------------------------


def test_platform_adapter_is_abstract_with_fetch_logs():
    assert inspect.isabstract(PlatformAdapter)
    assert PlatformAdapter.__abstractmethods__ == frozenset(
        {"fetch_logs", "node_check", "cp_health"}
    )
    params = inspect.signature(PlatformAdapter.fetch_logs).parameters
    assert list(params) == ["self", "service", "since", "req_id", "node"]
    assert params["since"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["req_id"].default is None
    assert params["node"].default is None
    with pytest.raises(TypeError):
        PlatformAdapter()  # type: ignore[abstract]


@pytest.mark.parametrize("module", [base, rhosp])
def test_no_generic_command_method(module):
    expected = {"fetch_logs", "node_check", "cp_health"}
    # RhospAdapter adds only the fixed ``version`` request of every node.
    for cls, extra in ((PlatformAdapter, set()), (RhospAdapter, {"wrapper_versions"})):
        public = {n for n in dir(cls) if not n.startswith("_")}
        assert public == expected | extra
    source = inspect.getsource(module)
    for word in ("shell=True", "os.system", "Popen", "def run_command", "def exec"):
        assert word not in source


# --------------------------------------------------------------------------
# AC2: injection and default runner
# --------------------------------------------------------------------------


def test_default_runner_uses_argv_list_without_shell(monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, b"x\n", b"")

    monkeypatch.setattr(rhosp.subprocess, "run", fake_run)
    result = rhosp.run_ssh(["ssh", "--", "h", "version"])
    assert result == RunResult(0, b"x\n", b"")
    assert seen["argv"] == ["ssh", "--", "h", "version"]
    assert seen["shell"] is False
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["capture_output"] is True
    assert seen["timeout"] == rhosp.SSH_TIMEOUT == 60
    assert seen["check"] is False


def test_default_runner_and_clock_when_not_injected():
    a = RhospAdapter(CFG)
    assert a._runner is rhosp.run_ssh
    assert a._now().tzinfo is not None


# --------------------------------------------------------------------------
# AC3: ssh argv
# --------------------------------------------------------------------------


def test_ssh_argv_with_user():
    argv = ssh_argv(N0, "ostack-ro", "tail nova-compute 5000")
    expected = ["ssh", *EXPECTED_OPTS, "-l", "ostack-ro", "--"]
    assert argv == expected + ["compute-0.example.test", "tail nova-compute 5000"]


def test_ssh_argv_without_user():
    argv = ssh_argv(N1, None, "tail nova-compute 5000")
    assert argv == ["ssh", *EXPECTED_OPTS, "--", "192.0.2.21", "tail nova-compute 5000"]


def test_fetch_logs_sends_full_argv():
    a, runner = adapter({N0.address: ok(b""), N1.address: ok(b"")})
    a.fetch_logs(SVC, since=HOUR)
    head = ["ssh", *EXPECTED_OPTS, "-l", "ostack-ro", "--"]
    assert runner.calls == [
        head + [N0.address, "tail nova-compute 5000"],
        head + [N1.address, "tail nova-compute 5000"],
    ]


@pytest.mark.parametrize("address", ["-oProxyCommand=x", "", "a b", "h;id", "2001:db8::1 x"])
def test_ssh_argv_rejects_bad_address(address):
    with pytest.raises(PlatformError):
        ssh_argv(Node(name="n", address=address), None, "tail keystone 1")


@pytest.mark.parametrize("user", ["-oProxyCommand=x", "a b", "u;id", ""])
def test_ssh_argv_rejects_bad_user(user):
    with pytest.raises(PlatformError):
        ssh_argv(N0, user, "tail keystone 1")


def test_ssh_argv_accepts_ipv6_documentation_address():
    argv = ssh_argv(Node(name="n", address="2001:db8::5"), None, "tail keystone 1")
    assert argv[-2:] == ["2001:db8::5", "tail keystone 1"]


# --------------------------------------------------------------------------
# AC4: wrapper protocol, service allowlist, validation before running
# --------------------------------------------------------------------------


def _wrapper_services():
    text = WRAPPER.read_text(encoding="utf-8")
    match = re.search(r"^readonly SERVICES=\(\n(.*?)\n\)$", text, re.MULTILINE | re.DOTALL)
    assert match is not None
    return tuple(line.strip() for line in match.group(1).splitlines() if line.strip())


def test_services_identical_to_wrapper():
    assert SERVICES == _wrapper_services()


def test_remote_commands():
    assert tail_command("keystone") == "tail keystone 5000"
    assert tail_command("keystone", 10) == "tail keystone 10"
    assert grep_req_command("nova-api", REQ1.upper().replace("REQ", "req")) == (
        "grep-req nova-api " + REQ1
    )


@pytest.mark.parametrize("lines", [0, 5001, -1, True, "10", 1.5])
def test_tail_rejects_bad_line_count(lines):
    with pytest.raises(ValueError):
        tail_command("keystone", lines)


BAD_SERVICES = [
    "nova_compute",
    "unknown",
    "req-*",
    "nova-compute ",
    "nova-compute;id",
    "$(id)",
    "-nova-compute",
    "../nova-compute",
    "",
    None,
    "version",
]
BAD_REQ_IDS = [
    "req-*",
    "req-11111111",
    REQ1 + " ",
    REQ1 + ";id",
    "$(id)",
    "-" + REQ1,
    "../" + REQ1,
    "REQ-11111111-aaaa-4bbb-8ccc-000000000001",
    "",
]


@pytest.mark.parametrize("service", BAD_SERVICES)
def test_bad_service_rejected_before_runner(service):
    a, runner = adapter({})
    with pytest.raises(ValueError):
        a.fetch_logs(service, since=HOUR)
    with pytest.raises(ValueError):
        a.fetch_logs(service, since=HOUR, req_id=REQ1)
    assert runner.calls == []


@pytest.mark.parametrize("req_id", BAD_REQ_IDS)
def test_bad_req_id_rejected_before_runner(req_id):
    a, runner = adapter({})
    with pytest.raises(ValueError):
        a.fetch_logs(SVC, since=HOUR, req_id=req_id)
    assert runner.calls == []


@pytest.mark.parametrize(
    "since", [datetime.timedelta(0), datetime.timedelta(days=31), -HOUR, "1h", 3600, None]
)
def test_bad_since_rejected_before_runner(since):
    a, runner = adapter({})
    with pytest.raises(ValueError):
        a.fetch_logs(SVC, since=since)
    assert runner.calls == []


def test_req_id_uses_grep_req():
    a, runner = adapter({N0.address: ok(b""), N1.address: ok(b"")})
    a.fetch_logs(SVC, since=HOUR, req_id=REQ3)
    assert [c[-1] for c in runner.calls] == ["grep-req nova-compute " + REQ3] * 2


def test_bad_config_address_rejected_before_any_runner_call():
    cfg = Config(nodes=(N0, Node(name="bad", address="-oProxyCommand=x")))
    a, runner = adapter({N0.address: ok(LOG0)}, cfg=cfg)
    with pytest.raises(PlatformError):
        a.fetch_logs(SVC, since=HOUR)
    assert runner.calls == []


# --------------------------------------------------------------------------
# AC5: node selection
# --------------------------------------------------------------------------


def test_single_node_selected():
    a, runner = adapter({N1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR, node="compute-1")
    assert [c[-2] for c in runner.calls] == [N1.address]
    assert {r.node for r in result.records} == {"compute-1"}


def test_unknown_node_rejected_before_runner():
    a, runner = adapter({})
    with pytest.raises(PlatformError, match="unknown node"):
        a.fetch_logs(SVC, since=HOUR, node="compute-9")
    assert runner.calls == []


def test_no_nodes_configured():
    a, runner = adapter({}, cfg=Config())
    with pytest.raises(PlatformError, match="no nodes configured"):
        a.fetch_logs(SVC, since=HOUR)
    assert runner.calls == []


# --------------------------------------------------------------------------
# AC6/AC8: normalization, redaction, filters, merge
# --------------------------------------------------------------------------


def test_records_are_normalized_and_redacted():
    a, _ = adapter({N0.address: ok(LOG0)})
    result = a.fetch_logs(SVC, since=datetime.timedelta(days=1), node="compute-0")
    assert isinstance(result, LogResult)
    assert all(r.node == "compute-0" and r.service == SVC for r in result.records)
    text = "\n".join(format_record(r) for r in result.records)
    assert "FAKE-not-a-secret" not in text
    assert "FAKEpass123" not in text
    assert "***" in text
    debug = [r for r in result.records if r.level == "DEBUG"]
    assert len(debug) == 1 and "FAKEpass123" not in debug[0].message


def test_second_fixture_secret_redacted():
    a, _ = adapter({N1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR, node="compute-1")
    assert all("FAKEtoken0000" not in r.message for r in result.records)


def test_since_filter_and_continuation():
    # cutoff 10:00:07 -> keeps 10:00:07.320 onward; the +02:00 line is 08:00:11Z.
    now = datetime.datetime(2026, 1, 15, 10, 0, 12, tzinfo=UTC)
    a, _ = adapter({N0.address: ok(LOG0)}, now=now)
    result = a.fetch_logs(SVC, since=datetime.timedelta(seconds=5), node="compute-0")
    levels = [r.level for r in result.records]
    assert levels == ["WARNING", "ERROR", "ERROR", "ERROR", "-", "DEBUG"]
    assert result.records[4].timestamp is None
    assert "raise exception" in result.records[4].message
    stamps = [r.timestamp for r in result.records if r.timestamp]
    assert min(stamps) >= now - datetime.timedelta(seconds=5)


def test_since_filter_drops_everything_old():
    later = datetime.datetime(2026, 1, 16, 12, 0, tzinfo=UTC)
    a, _ = adapter({N0.address: ok(LOG0), N1.address: ok(LOG1)}, now=later)
    result = a.fetch_logs(SVC, since=HOUR)
    assert result.records == ()
    assert result.errors == () and result.skipped == ()


def test_naive_clock_treated_as_utc():
    a, _ = adapter({N0.address: ok(LOG0)}, now=NOW.replace(tzinfo=None))
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert len(result.records) == 9  # 08:00:11Z line is older than 09:30Z


def test_req_id_client_filter():
    # Wrapper output is not trusted to be filtered: send the whole log.
    a, _ = adapter({N0.address: ok(LOG0), N1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR, req_id=REQ3)
    assert [(r.node, r.level) for r in result.records] == [
        ("compute-0", "WARNING"),
        ("compute-1", "ERROR"),
        ("compute-1", "-"),
        ("compute-0", "ERROR"),
        ("compute-0", "ERROR"),
    ]
    assert "continuation of the second-node error" in result.records[2].message


def test_req_id_matches_mixed_case_in_log():
    a, _ = adapter({N0.address: ok(LOG0)})
    result = a.fetch_logs(SVC, since=HOUR, req_id=REQ1, node="compute-0")
    assert len(result.records) == 2


def test_two_nodes_merged_in_timestamp_order():
    a, _ = adapter({N0.address: ok(LOG0), N1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR)
    stamped = [r for r in result.records if r.timestamp is not None]
    assert [r.timestamp for r in stamped] == sorted(r.timestamp for r in stamped)
    assert {r.node for r in result.records} == {"compute-0", "compute-1"}
    # Equal timestamps (10:00:09.500): config node order first, log order kept.
    same = [r.node for r in stamped if r.timestamp.second == 9]
    assert same == ["compute-0", "compute-0", "compute-0", "compute-1"]
    # Continuation lines stay right after their record.
    idx = [i for i, r in enumerate(result.records) if r.timestamp is None]
    for i in idx:
        assert result.records[i - 1].node == result.records[i].node


def test_stdout_capped_by_lines_keeps_newest_for_tail(monkeypatch):
    monkeypatch.setattr(rhosp, "MAX_STDOUT_LINES", 3)
    a, _ = adapter({N0.address: ok(LOG0)})
    result = a.fetch_logs(SVC, since=datetime.timedelta(days=1), node="compute-0")
    # last 3 lines: "    raise ...", DEBUG line, +02:00 line; continuation has no parent.
    assert [r.level for r in result.records] == ["INFO", "DEBUG"]


def test_stdout_capped_by_bytes_drops_partial_lines(monkeypatch):
    monkeypatch.setattr(rhosp, "MAX_STDOUT_BYTES", 400)
    line = b"2026-01-15 10:00:01.000 7 INFO x [-] " + b"a" * 100 + b"\n"
    a, _ = adapter({N0.address: ok(line * 10)})
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert len(result.records) == 2  # 400 // 138 complete lines, partial dropped
    assert all(r.level == "INFO" for r in result.records)
    a, _ = adapter({N0.address: ok(line * 10)})
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0", req_id=REQ1)
    assert result.records == ()


def test_invalid_utf8_is_replaced():
    data = b"2026-01-15 10:00:01.000 7 INFO x [-] bad \xff\xfe bytes\n"
    a, _ = adapter({N0.address: ok(data)})
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert "�" in result.records[0].message


# --------------------------------------------------------------------------
# AC7: exit codes and per-node errors
# --------------------------------------------------------------------------


def test_node_error_does_not_hide_other_node():
    secret_err = b"ssh: connect to host 192.0.2.21 port 22: refused password=hunter2\n" * 20
    a, _ = adapter({N0.address: ok(LOG0), N1.address: RunResult(255, b"", secret_err)})
    result = a.fetch_logs(SVC, since=HOUR)
    assert result.records and {r.node for r in result.records} == {"compute-0"}
    assert len(result.errors) == 1
    err = result.errors[0]
    assert err.node == "compute-1"
    assert err.message.startswith("ssh failed")
    assert "hunter2" not in err.message
    assert len(err.message) <= 200
    assert "\n" not in err.message


def test_log_not_available_is_skipped():
    a, _ = adapter({N0.address: ok(LOG0), N1.address: RunResult(1, b"", b"log not available")})
    result = a.fetch_logs(SVC, since=HOUR)
    assert result.skipped == ("compute-1",)
    assert result.errors == ()
    assert result.records


def test_all_nodes_skipped_returns_empty_result():
    nope = RunResult(1, b"", b"")
    a, _ = adapter({N0.address: nope, N1.address: nope})
    result = a.fetch_logs(SVC, since=HOUR)
    assert result == LogResult(records=(), skipped=("compute-0", "compute-1"), errors=())


@pytest.mark.parametrize(
    "response, message",
    [
        (RunResult(2, b"", b"ostack-node-wrapper: request rejected: x"), "request rejected"),
        (RunResult(255, b"", b""), "ssh failed"),
        (RunResult(7, b"leak password=x", b"leak"), "node request failed (exit 7)"),
        (subprocess.TimeoutExpired(["ssh"], 60), "ssh timed out"),
        (FileNotFoundError("ssh"), "ssh client not found"),
        (PermissionError("ssh"), "ssh could not be started"),
    ],
)
def test_error_mapping(response, message):
    a, _ = adapter({N0.address: ok(LOG0), N1.address: response})
    result = a.fetch_logs(SVC, since=HOUR)
    assert [(e.node, message in e.message) for e in result.errors] == [("compute-1", True)]
    assert "leak" not in result.errors[0].message


def test_all_nodes_failed_raises():
    bad = RunResult(255, b"", b"Host key verification failed. password=hunter2")
    a, _ = adapter({N0.address: bad, N1.address: RunResult(2, b"", b"")})
    with pytest.raises(PlatformError) as info:
        a.fetch_logs(SVC, since=HOUR)
    text = str(info.value)
    assert text.startswith("all nodes failed")
    assert "compute-0" in text and "hunter2" not in text
    assert len(text) <= 200
    errors = info.value.errors
    assert [e.node for e in errors] == ["compute-0", "compute-1"]
    assert errors[1].message == "request rejected by node wrapper"
    assert all("hunter2" not in e.message and len(e.message) <= 200 for e in errors)


def test_platform_error_defaults_to_no_node_errors():
    assert PlatformError("x").errors == ()


def test_raw_stdout_never_returned():
    a, _ = adapter({N0.address: ok(LOG0), N1.address: ok(LOG1)})
    result = a.fetch_logs(SVC, since=HOUR)
    for record in result.records:
        assert record.message.encode() not in (LOG0, LOG1)
        assert "\n" not in record.message


# --------------------------------------------------------------------------
# Fix round 1: line splitting must not separate a secret from its key
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sep",
    ["\x0b", "\x0c", "\r", "\x1c", "\x1d", "\x1e", "\x85", " ", " "],
)
def test_odd_line_breaks_do_not_split_secret(sep):
    line = f"2026-01-15 10:00:01.000 7 INFO x [-] connect password={sep}hunter2 done\n"
    a, _ = adapter({N0.address: ok(line.encode("utf-8"))})
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert len(result.records) == 1
    text = format_record(result.records[0])
    assert "hunter2" not in text
    assert "***" in text


def test_crlf_and_missing_final_newline():
    data = (
        b"2026-01-15 10:00:01.000 7 INFO x [-] one\r\n"
        b"2026-01-15 10:00:02.000 7 INFO x [-] two password=\rhunter2"
    )
    a, _ = adapter({N0.address: ok(data)})
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert [r.message for r in result.records][0] == "x [-] one"
    assert len(result.records) == 2
    assert "hunter2" not in result.records[1].message


# --------------------------------------------------------------------------
# Fix round 1: ssh_argv only accepts wrapper protocol requests
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "remote",
    [
        "cat etc",
        "list-services",
        "check",
        "check cat",
        "check df -h",
        "check Uptime",
        "bash",
        "tailx keystone 1",
        "",
        " tail keystone 1",
        "tail  keystone 1",
        "tail keystone 1;id",
        None,
    ],
)
def test_ssh_argv_rejects_other_remote_commands(remote):
    with pytest.raises(ValueError):
        ssh_argv(N0, "ostack-ro", remote)


def test_ssh_argv_accepts_protocol_requests():
    for remote in (tail_command("keystone", 1), grep_req_command("keystone", REQ1)):
        assert ssh_argv(N0, None, remote)[-1] == remote


# --------------------------------------------------------------------------
# Node checks: allowlist, argv, output handling, exit codes
# --------------------------------------------------------------------------

CHECKS = ROOT / "tests" / "fixtures" / "rhosp" / "checks"
EVIL = "evil-INPUT-zz9"


def _wrapper_case_names(command):
    text = WRAPPER.read_text(encoding="utf-8")
    match = re.search(rf"^    {command}\)\n(.*?)^        ;;$", text, re.MULTILINE | re.DOTALL)
    assert match is not None
    names = re.findall(r"^            ([A-Za-z0-9_-]+)\)", match.group(1), re.MULTILINE)
    assert names
    return tuple(names)


def test_node_checks_identical_to_wrapper():
    assert rhosp.NODE_CHECKS == _wrapper_case_names("check")


def test_cp_checks_identical_to_wrapper():
    assert rhosp.CP_CHECKS == ("pacemaker", "containers")
    assert rhosp.CP_CHECKS == _wrapper_case_names("cp")


def test_check_command_allowlisted():
    for check in rhosp.NODE_CHECKS:
        assert rhosp.check_command(check) == f"check {check}"
        assert ssh_argv(N0, None, rhosp.check_command(check))[-1] == f"check {check}"


@pytest.mark.parametrize(
    "check",
    ["Uptime", "df -h", "../x", "-x", "", " df", "df ", "ps", EVIL, None, 1, b"df", ["df"]],
)
def test_check_command_rejects_other_checks(check):
    with pytest.raises(ValueError) as info:
        rhosp.check_command(check)
    assert EVIL not in str(info.value)
    assert "uptime, df, free" in str(info.value)


def _check_runner(result):
    return FakeRunner({N0.address: result, N1.address: result})


@pytest.mark.parametrize("check", rhosp.NODE_CHECKS)
def test_node_check_runs_once_with_fixed_argv(check):
    data = (CHECKS / f"{check}.txt").read_bytes()
    fake = _check_runner(RunResult(0, data, b""))
    result = RhospAdapter(CFG, runner=fake).node_check("compute-1", check)
    assert fake.calls == [
        ["ssh", *EXPECTED_OPTS, "-l", "ostack-ro", "--", N1.address, f"check {check}"]
    ]
    assert isinstance(result, base.CheckResult)
    assert result.node == "compute-1"
    assert result.check == check
    expected = [" ".join(line.split()) for line in data.decode().splitlines()]
    assert list(result.lines) == expected


def test_node_check_uses_same_ssh_options_as_logs():
    fake = _check_runner(RunResult(0, b"", b""))
    adapter = RhospAdapter(CFG, runner=fake, now=lambda: NOW)
    adapter.node_check("compute-0", "free")
    adapter.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert fake.calls[0][:-1] == fake.calls[1][:-1]


@pytest.mark.parametrize("check", ["Uptime", "df -h", "../x", "-x", "", EVIL, None])
def test_node_check_validates_before_runner(check):
    fake = _check_runner(RunResult(0, b"x\n", b""))
    with pytest.raises(ValueError) as info:
        RhospAdapter(CFG, runner=fake).node_check("compute-0", check)
    assert fake.calls == []
    assert EVIL not in str(info.value)


@pytest.mark.parametrize("node", ["compute-9", EVIL, "-oProxyCommand=x", ""])
def test_node_check_unknown_node(node):
    fake = _check_runner(RunResult(0, b"x\n", b""))
    with pytest.raises(PlatformError) as info:
        RhospAdapter(CFG, runner=fake).node_check(node, "df")
    assert fake.calls == []
    assert "unknown node" in str(info.value)
    if node:
        assert node not in str(info.value)


@pytest.mark.parametrize("node", [None, 1, ["compute-0"]])
def test_node_check_rejects_non_str_node(node):
    fake = _check_runner(RunResult(0, b"x\n", b""))
    with pytest.raises(ValueError):
        RhospAdapter(CFG, runner=fake).node_check(node, "df")
    assert fake.calls == []


def test_node_check_no_nodes():
    fake = _check_runner(RunResult(0, b"x\n", b""))
    with pytest.raises(PlatformError):
        RhospAdapter(Config(platform="rhosp"), runner=fake).node_check("compute-0", "df")
    assert fake.calls == []


def test_node_check_output_cleaned_and_redacted():
    data = (
        b"Filesystem Size\n"
        b"\x1b[31m/dev/vda4 96G\x1b[0m\n"
        b"a\x0bpassword=FAKEpass123 tail\n"
        b"token: FAKEtoken0000\r\n"
        b"bell\x07here \x9b31m done\n"
    )
    result = RhospAdapter(CFG, runner=_check_runner(RunResult(0, data, b""))).node_check(
        "compute-0", "df"
    )
    joined = "\n".join(result.lines)
    assert "FAKEpass123" not in joined
    assert "FAKEtoken0000" not in joined
    assert "***" in joined
    for line in result.lines:
        assert line.isprintable(), repr(line)
        assert "\x1b" not in line and "\x0b" not in line and "\r" not in line
    assert result.lines[0] == "Filesystem Size"
    assert "/dev/vda4 96G" in result.lines[1]


def test_node_check_split_only_on_newline():
    data = b"pass\x1cword=FAKEpass123\n"
    result = RhospAdapter(CFG, runner=_check_runner(RunResult(0, data, b""))).node_check(
        "compute-0", "df"
    )
    assert len(result.lines) == 1
    assert "FAKEpass123" not in result.lines[0]


def test_node_check_line_length_capped():
    data = b"x" * 5000 + b"\n"
    result = RhospAdapter(CFG, runner=_check_runner(RunResult(0, data, b""))).node_check(
        "compute-0", "df"
    )
    assert len(result.lines) == 1
    assert len(result.lines[0]) == rhosp.MAX_CHECK_LINE_LEN == 300
    assert result.lines[0].endswith("...")


def test_node_check_line_count_capped_keeps_head():
    data = "".join(f"line {i}\n" for i in range(1000)).encode()
    result = RhospAdapter(CFG, runner=_check_runner(RunResult(0, data, b""))).node_check(
        "compute-0", "df"
    )
    assert len(result.lines) == rhosp.MAX_CHECK_LINES
    assert result.lines[0] == "line 0"
    assert result.lines[-1] == f"line {rhosp.MAX_CHECK_LINES - 1}"


def test_node_check_byte_cap_keeps_head_and_drops_partial_line():
    line = b"y" * 99 + b"\n"
    data = line * 2000  # 200 KB > 64 KiB
    assert rhosp.MAX_CHECK_BYTES == 64 * 1024
    result = RhospAdapter(CFG, runner=_check_runner(RunResult(0, data, b""))).node_check(
        "compute-0", "df"
    )
    assert len(result.lines) == min(rhosp.MAX_CHECK_BYTES // 100, rhosp.MAX_CHECK_LINES)
    assert all(text == "y" * 99 for text in result.lines)


def test_node_check_byte_cap_applies_before_line_cap(monkeypatch):
    monkeypatch.setattr(rhosp, "MAX_CHECK_BYTES", 250)
    data = b"y" * 99 + b"\n" + b"z" * 99 + b"\n" + b"w" * 99 + b"\n"
    result = RhospAdapter(CFG, runner=_check_runner(RunResult(0, data, b""))).node_check(
        "compute-0", "df"
    )
    assert result.lines == ("y" * 99, "z" * 99)


def test_node_check_empty_output():
    result = RhospAdapter(CFG, runner=_check_runner(RunResult(0, b"", b""))).node_check(
        "compute-0", "uptime"
    )
    assert result.lines == ()


@pytest.mark.parametrize(
    "code, message",
    [
        (2, "request rejected by node wrapper"),
        (1, "check failed (exit 1)"),
        (3, "check failed (exit 3)"),
        (124, "check failed (exit 124)"),
    ],
)
def test_node_check_exit_codes(code, message):
    fake = _check_runner(RunResult(code, b"partial password=FAKEpass123\n", b"stderr x"))
    with pytest.raises(PlatformError) as info:
        RhospAdapter(CFG, runner=fake).node_check("compute-0", "df")
    assert str(info.value) == message
    assert len(fake.calls) == 1


def test_node_check_ssh_failure_redacted():
    stderr = b"Permission denied password=FAKEpass123\n" + b"z" * 9000
    fake = _check_runner(RunResult(255, b"", stderr))
    with pytest.raises(PlatformError) as info:
        RhospAdapter(CFG, runner=fake).node_check("compute-0", "df")
    message = str(info.value)
    assert message.startswith("ssh failed: Permission denied")
    assert "FAKEpass123" not in message
    assert len(message) <= rhosp.MAX_ERROR_LEN


@pytest.mark.parametrize(
    "exc, message",
    [
        (subprocess.TimeoutExpired(["ssh"], 60), "ssh timed out after 60s"),
        (FileNotFoundError("ssh"), "ssh client not found"),
        (PermissionError("ssh"), "ssh could not be started"),
        (OSError("boom"), "ssh could not be started"),
    ],
)
def test_node_check_runner_exceptions(exc, message):
    fake = _check_runner(exc)
    with pytest.raises(PlatformError) as info:
        RhospAdapter(CFG, runner=fake).node_check("compute-0", "df")
    assert str(info.value) == message


# --------------------------------------------------------------------------
# Control plane health: cp_command, ssh_argv table, RhospAdapter.cp_health
# --------------------------------------------------------------------------

CP = ROOT / "tests" / "fixtures" / "rhosp" / "cp"
CRM = (CP / "crm_mon.txt").read_bytes()
PODMAN = (CP / "podman_ps.txt").read_bytes()
C0 = Node(name="controller-0", address="192.0.2.10", roles=("controller",))
C1 = Node(name="controller-1", address="192.0.2.11", roles=("controller", "network"))
C2 = Node(name="controller-2", address="192.0.2.12", roles=("controller",))
CMP = Node(name="compute-0", address="192.0.2.20", roles=("compute",))
CP_CFG = Config(platform="rhosp", ssh_user="ostack-ro", nodes=(C0, CMP, C1, C2))
CP_HEAD = ["ssh", *EXPECTED_OPTS, "-l", "ostack-ro", "--"]


class CpRunner:
    """Answers per (address, request); records calls."""

    def __init__(self, responses, default=None):
        self.responses = responses
        self.default = default
        self.calls = []

    def __call__(self, argv):
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
        self.calls.append(argv)
        key = (argv[-2], argv[-1].split(" ")[1])
        response = self.responses.get(key, self.default)
        if isinstance(response, BaseException):
            raise response
        return response


def _cp(responses, cfg=CP_CFG, default=None):
    runner = CpRunner(responses, default)
    return RhospAdapter(cfg, runner=runner), runner


def _all_ok():
    return {
        (n.address, check): ok(CRM if check == "pacemaker" else PODMAN)
        for n in (C0, C1, C2)
        for check in rhosp.CP_CHECKS
    }


def test_cp_command_allowlisted():
    assert rhosp.cp_command("pacemaker") == "cp pacemaker"
    assert rhosp.cp_command("containers") == "cp containers"
    for check in rhosp.CP_CHECKS:
        assert ssh_argv(N0, None, rhosp.cp_command(check))[-1] == f"cp {check}"


@pytest.mark.parametrize(
    "check", ["Pacemaker", "uptime", "pacemaker x", "", "-x", "../x", EVIL, None, 1, b"pacemaker"]
)
def test_cp_command_rejects_other_checks(check):
    with pytest.raises(ValueError) as info:
        rhosp.cp_command(check)
    assert EVIL not in str(info.value)
    assert "pacemaker, containers" in str(info.value)


@pytest.mark.parametrize(
    "remote",
    [
        "cp",
        "cp foo",
        "cp pacemaker x",
        "cp containers containers",
        "check pacemaker",
        "check containers",
        "cp uptime",
        "cp df",
        "cp Pacemaker",
        "cpx pacemaker",
    ],
)
def test_ssh_argv_rejects_bad_cp_requests(remote):
    with pytest.raises(ValueError):
        ssh_argv(N0, "ostack-ro", remote)


def test_cp_health_all_ok_runs_pacemaker_once_and_containers_everywhere():
    a, runner = _cp(_all_ok())
    result = a.cp_health()
    assert isinstance(result, base.CpHealthResult)
    assert runner.calls == [
        CP_HEAD + [C0.address, "cp pacemaker"],
        CP_HEAD + [C0.address, "cp containers"],
        CP_HEAD + [C1.address, "cp containers"],
        CP_HEAD + [C2.address, "cp containers"],
    ]
    assert result.pacemaker_node == "controller-0"
    assert result.pacemaker is not None and result.pacemaker.parsed
    assert result.pacemaker.quorum is True
    assert result.pacemaker.dc == "controller-1"
    rabbit = next(b for b in result.pacemaker.bundles if b.name == "rabbitmq-bundle")
    assert rabbit.unhealthy.items == ("rabbitmq-bundle-2 Stopped",)
    assert [n for n, _ in result.containers_by_node] == [
        "controller-0",
        "controller-1",
        "controller-2",
    ]
    for _, status in result.containers_by_node:
        assert status.unhealthy.items == ("nova_scheduler",)
        assert status.exited_nonzero.items == ()
    assert result.errors == ()


def test_cp_health_result_is_frozen():
    a, _ = _cp(_all_ok())
    result = a.cp_health()
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.errors = ()  # type: ignore[misc]


def test_cp_health_pacemaker_falls_through_to_next_controller():
    responses = _all_ok()
    responses[(C0.address, "pacemaker")] = RunResult(1, b"partial password=FAKEpass123\n", b"")
    responses[(C1.address, "pacemaker")] = subprocess.TimeoutExpired(["ssh"], 60)
    a, runner = _cp(responses)
    result = a.cp_health()
    pcmk_calls = [c[-2] for c in runner.calls if c[-1] == "cp pacemaker"]
    assert pcmk_calls == [C0.address, C1.address, C2.address]
    assert result.pacemaker_node == "controller-2"
    assert result.errors == (
        base.NodeError("controller-0", "pacemaker: check failed (exit 1)"),
        base.NodeError("controller-1", "pacemaker: ssh timed out after 60s"),
    )


@pytest.mark.parametrize(
    "code, message",
    [
        (1, "check failed (exit 1)"),
        (2, "request rejected by node wrapper"),
        (124, "check failed (exit 124)"),
    ],
)
def test_cp_health_exit_mapping_per_node(code, message):
    responses = _all_ok()
    responses[(C1.address, "containers")] = RunResult(code, b"x password=FAKEpass123\n", b"")
    a, _ = _cp(responses)
    result = a.cp_health()
    assert result.errors == (base.NodeError("controller-1", f"containers: {message}"),)
    assert [n for n, _ in result.containers_by_node] == ["controller-0", "controller-2"]
    assert result.pacemaker_node == "controller-0"


def test_cp_health_ssh_failure_redacted():
    responses = _all_ok()
    stderr = b"Permission denied password=FAKEpass123\n" + b"z" * 9000
    responses[(C0.address, "containers")] = RunResult(255, b"", stderr)
    a, _ = _cp(responses)
    (error,) = a.cp_health().errors
    assert error.node == "controller-0"
    assert error.message.startswith("containers: ssh failed: Permission denied")
    assert "FAKEpass123" not in error.message
    assert len(error.message) <= len("containers: ") + rhosp.MAX_ERROR_LEN


def test_cp_health_only_pacemaker_ok_is_not_an_error():
    responses = {(C0.address, "pacemaker"): ok(CRM)}
    a, _ = _cp(responses, default=RunResult(1, b"", b""))
    result = a.cp_health()
    assert result.pacemaker_node == "controller-0"
    assert result.containers_by_node == ()
    assert len(result.errors) == 3


def test_cp_health_all_failed_raises_with_errors():
    a, runner = _cp({}, default=RunResult(255, b"", b"Connection refused password=FAKEpass123"))
    with pytest.raises(PlatformError) as info:
        a.cp_health()
    assert len(runner.calls) == 6
    assert str(info.value).startswith("all control plane checks failed")
    assert "FAKEpass123" not in str(info.value)
    assert len(str(info.value)) <= rhosp.MAX_ERROR_LEN
    assert len(info.value.errors) == 6
    assert {e.node for e in info.value.errors} == {"controller-0", "controller-1", "controller-2"}
    for e in info.value.errors:
        assert "FAKEpass123" not in e.message


def test_cp_health_single_node():
    a, runner = _cp(_all_ok())
    result = a.cp_health(node="controller-1")
    assert runner.calls == [
        CP_HEAD + [C1.address, "cp pacemaker"],
        CP_HEAD + [C1.address, "cp containers"],
    ]
    assert result.pacemaker_node == "controller-1"
    assert [n for n, _ in result.containers_by_node] == ["controller-1"]


def test_cp_health_single_node_need_not_be_controller():
    a, runner = _cp({}, default=ok(PODMAN))
    result = a.cp_health(node="compute-0")
    assert [c[-2] for c in runner.calls] == [CMP.address, CMP.address]
    assert [n for n, _ in result.containers_by_node] == ["compute-0"]


@pytest.mark.parametrize("node", ["controller-9", EVIL, "-oProxyCommand=x", ""])
def test_cp_health_unknown_node(node):
    a, runner = _cp(_all_ok())
    with pytest.raises(PlatformError) as info:
        a.cp_health(node=node)
    assert runner.calls == []
    assert "unknown node" in str(info.value)
    if node:
        assert node not in str(info.value)


@pytest.mark.parametrize("node", [1, ["controller-0"], b"controller-0"])
def test_cp_health_rejects_non_str_node(node):
    a, runner = _cp(_all_ok())
    with pytest.raises(ValueError):
        a.cp_health(node=node)
    assert runner.calls == []


@pytest.mark.parametrize(
    "cfg",
    [
        Config(platform="rhosp"),
        Config(platform="rhosp", nodes=(CMP, N0)),
    ],
)
def test_cp_health_no_controllers(cfg):
    a, runner = _cp(_all_ok(), cfg=cfg)
    with pytest.raises(PlatformError) as info:
        a.cp_health()
    assert str(info.value) == "no controller nodes configured"
    assert runner.calls == []


def test_cp_health_builds_every_argv_before_running():
    bad = Node(name="controller-3", address="-oProxyCommand=x", roles=("controller",))
    cfg = Config(platform="rhosp", ssh_user="ostack-ro", nodes=(C0, C1, bad))
    a, runner = _cp(_all_ok(), cfg=cfg)
    with pytest.raises(PlatformError):
        a.cp_health()
    assert runner.calls == []


def test_cp_health_output_capped(monkeypatch):
    monkeypatch.setattr(rhosp, "MAX_CP_LINES", 3)
    responses = _all_ok()
    responses[(C0.address, "containers")] = ok(b"a|Up\nb|Up\nc|Up\nd|Up\ne|Up\n")
    responses[(C1.address, "containers")] = ok(b"a|Up\nb|Up\nc|Up\n")
    a, _ = _cp(responses)
    by_node = dict(a.cp_health().containers_by_node)
    assert by_node["controller-0"].total == 3
    assert by_node["controller-0"].truncated is True
    # Exactly at the cap (with or without a final newline) is not truncated.
    assert by_node["controller-1"].truncated is False


@pytest.mark.parametrize("data", [b"a|Up\nb|Up\nc|Up", b"a|Up\nb|Up\nc|Up\n", b""])
def test_cp_health_not_truncated_at_cap(monkeypatch, data):
    monkeypatch.setattr(rhosp, "MAX_CP_LINES", 3)
    responses = _all_ok()
    responses[(C0.address, "containers")] = ok(data)
    a, _ = _cp(responses)
    assert dict(a.cp_health().containers_by_node)["controller-0"].truncated is False


def test_cp_health_pacemaker_truncated_hides_nothing_silently(monkeypatch):
    # Failed actions past the line cap would be dropped: the view must say so.
    extra = "".join(
        f"  * stonith-fence_ipmilan-{i}\t(stonith:fence_ipmilan):\t Started controller-0\n"
        for i in range(rhosp.MAX_CP_LINES)
    ).encode()
    head, tail = CRM.split(b"Failed Resource Actions:")
    responses = _all_ok()
    for n in (C0, C1, C2):
        responses[(n.address, "pacemaker")] = ok(head + extra + b"Failed Resource Actions:" + tail)
    a, _ = _cp(responses)
    pcmk = a.cp_health().pacemaker
    assert pcmk is not None and pcmk.parsed
    assert pcmk.truncated is True
    assert pcmk.failed_actions.items == ()


def test_cp_health_pacemaker_fixture_not_truncated():
    a, _ = _cp(_all_ok())
    result = a.cp_health()
    assert result.pacemaker is not None and result.pacemaker.truncated is False
    assert all(not s.truncated for _, s in result.containers_by_node)


def test_cp_health_byte_cap(monkeypatch):
    monkeypatch.setattr(rhosp, "MAX_CP_BYTES", 10)
    responses = _all_ok()
    responses[(C0.address, "containers")] = ok(b"a|Up\nb|Up\nccccccccc|Up\n")
    a, _ = _cp(responses)
    status = dict(a.cp_health().containers_by_node)["controller-0"]
    assert status.total == 2
    assert status.truncated is True


def test_cp_caps_are_bounded():
    assert rhosp.MAX_CP_LINES <= 5000
    assert rhosp.MAX_CP_BYTES <= 1024 * 1024


def test_cp_health_parsers_only_get_cleaned_lines(monkeypatch):
    seen = []

    def spy(parser):
        def wrapped(lines):
            lines = list(lines)
            seen.extend(lines)
            return parser(lines)

        return wrapped

    monkeypatch.setattr(rhosp, "parse_crm_mon", spy(rhosp.parse_crm_mon))
    monkeypatch.setattr(rhosp, "parse_podman_ps", spy(rhosp.parse_podman_ps))
    dirty = b"x\x1b[31m|Up\nbell\x07|Up\nsecret=FAKEsec456|Up\n\x9b31m y\n" + b"z" * 5000 + b"\n"
    responses = _all_ok()
    responses[(C0.address, "pacemaker")] = ok(CRM + dirty)
    responses[(C1.address, "containers")] = ok(PODMAN + dirty)
    a, _ = _cp(responses)
    a.cp_health()
    assert seen
    for line in seen:
        assert isinstance(line, str) and line
        assert line.isprintable(), repr(line)
        assert "FAKEsec456" not in line
        assert len(line) <= rhosp.MAX_CP_LINE_LEN


def _all_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif dataclasses.is_dataclass(obj):
        for field in dataclasses.fields(obj):
            yield from _all_strings(getattr(obj, field.name))
    elif isinstance(obj, (tuple, list)):
        for item in obj:
            yield from _all_strings(item)


def test_cp_health_redaction_end_to_end():
    crm = CRM.replace(
        b"  * Stack: corosync\n",
        b"  * Stack: corosync password=FAKEpass123\n"
        b"  * Current DC: \x1b[31mcontroller-1 token=FAKEtok999\n",
    ).replace(
        b"Failed Resource Actions:\n",
        b"Failed Resource Actions:\n"
        b"  * x on controller-0 \x9b31m secret=FAKEsec456\n"
        b"  * y on controller-0 transport_url=rabbit://u:FAKEpw789@h:5672/\n"
        b"  * z\x07 password=FAKEpass123\n",
    )
    podman = PODMAN + (
        b"password=FAKEpass123|Up\n"
        b"nova_x|Up password=FAKEpass123 (unhealthy)\n"
        b"evil\x1b[2J|Exited (1)\n"
        b"ctl\x0bpassword=FAKEpass123|Exited (3)\n"
    )
    responses = _all_ok()
    responses[(C0.address, "pacemaker")] = ok(crm)
    for n in (C0, C1, C2):
        responses[(n.address, "containers")] = ok(podman)
    responses[(C2.address, "containers")] = RunResult(
        255, b"", b"\x1b[31mdenied password=FAKEpass123\x07"
    )
    a, _ = _cp(responses)
    result = a.cp_health()
    assert result.pacemaker is not None and result.pacemaker.parsed
    strings = list(_all_strings(result))
    assert strings
    for text in strings:
        for secret in ("FAKEpass123", "FAKEtok999", "FAKEsec456", "FAKEpw789"):
            assert secret not in text, text
        assert text.isprintable(), repr(text)
        assert "\x1b" not in text and "\x9b" not in text


CRM_DEGRADED = (CP / "crm_mon_degraded.txt").read_bytes()


def test_cp_health_unrecognized_output_tries_next_controller():
    responses = _all_ok()
    responses[(C0.address, "pacemaker")] = ok(b"Error: cluster is not available on this node\n")
    a, runner = _cp(responses)
    result = a.cp_health()
    pcmk_calls = [c[-2] for c in runner.calls if c[-1] == "cp pacemaker"]
    assert pcmk_calls == [C0.address, C1.address]
    assert result.pacemaker_node == "controller-1"
    assert result.pacemaker is not None and result.pacemaker.parsed
    assert result.errors == (
        base.NodeError("controller-0", "pacemaker: unrecognized crm_mon output"),
    )


def test_cp_health_keeps_last_unrecognized_when_nothing_better():
    responses = _all_ok()
    for n in (C0, C1, C2):
        responses[(n.address, "pacemaker")] = ok(b"garbage\n")
    responses[(C2.address, "pacemaker")] = RunResult(1, b"", b"")
    responses[(C1.address, "pacemaker")] = ok(b"other garbage\n")
    a, _ = _cp(responses)
    result = a.cp_health()
    assert result.pacemaker is not None and result.pacemaker.parsed is False
    assert result.pacemaker_node == "controller-1"
    assert [e.message for e in result.errors] == [
        "pacemaker: unrecognized crm_mon output",
        "pacemaker: unrecognized crm_mon output",
        "pacemaker: check failed (exit 1)",
    ]


def test_cp_health_prefers_quorate_view():
    responses = _all_ok()
    responses[(C0.address, "pacemaker")] = ok(CRM_DEGRADED)
    responses[(C1.address, "pacemaker")] = ok(b"garbage\n")
    a, runner = _cp(responses)
    result = a.cp_health()
    pcmk_calls = [c[-2] for c in runner.calls if c[-1] == "cp pacemaker"]
    assert pcmk_calls == [C0.address, C1.address, C2.address]
    assert result.pacemaker_node == "controller-2"
    assert result.pacemaker is not None and result.pacemaker.quorum is True
    assert result.errors == (
        base.NodeError("controller-1", "pacemaker: unrecognized crm_mon output"),
    )


def test_cp_health_keeps_first_non_quorate_view_when_no_quorate_one():
    responses = _all_ok()
    responses[(C0.address, "pacemaker")] = ok(b"garbage\n")
    responses[(C1.address, "pacemaker")] = ok(CRM_DEGRADED)
    responses[(C2.address, "pacemaker")] = ok(CRM.replace(b"partition with quorum", b""))
    a, runner = _cp(responses)
    result = a.cp_health()
    assert len([c for c in runner.calls if c[-1] == "cp pacemaker"]) == 3
    assert result.pacemaker_node == "controller-1"
    assert result.pacemaker is not None and result.pacemaker.quorum is False
    assert result.pacemaker.maintenance_mode is True


def test_cp_health_unrecognized_counts_as_answer_for_all_failed():
    a, _ = _cp({(C0.address, "pacemaker"): ok(b"garbage\n")}, default=RunResult(1, b"", b""))
    result = a.cp_health()
    assert result.pacemaker is not None and result.pacemaker.parsed is False
    assert len(result.errors) == 6


# --------------------------------------------------------------------------
# cp line cap (MAX_CP_LINE_LEN), separate from the node check cap
# --------------------------------------------------------------------------


def _long_clone_crm(count):
    names = " ".join(f"compute-{i:03d}" for i in range(count))
    clone = (
        "  * Clone Set: compute-unfence-trigger-clone [compute-unfence-trigger]:\n"
        f"    * Stopped: [ {names} ]\n"
    ).encode()
    head, tail = CRM.split(b"Failed Resource Actions:")
    return head + clone + b"\nFailed Resource Actions:" + tail, len(names)


def test_cp_line_cap_bounds():
    assert 1000 <= rhosp.MAX_CP_LINE_LEN <= 5000
    assert rhosp.MAX_CHECK_LINE_LEN == 300


def test_cp_health_long_clone_list_is_read_not_dropped():
    crm, length = _long_clone_crm(90)
    assert 1000 < length < rhosp.MAX_CP_LINE_LEN
    responses = _all_ok()
    responses[(C0.address, "pacemaker")] = ok(crm)
    a, _ = _cp(responses)
    pcmk = a.cp_health().pacemaker
    assert pcmk is not None and pcmk.parsed
    assert pcmk.truncated is False
    assert "compute-unfence-trigger-clone stopped on 90 node(s)" in pcmk.stopped_resources.items


def test_cp_health_line_over_cap_marks_pacemaker_truncated():
    crm, length = _long_clone_crm(200)
    assert length > rhosp.MAX_CP_LINE_LEN
    responses = _all_ok()
    for n in (C0, C1, C2):
        responses[(n.address, "pacemaker")] = ok(crm)
    a, _ = _cp(responses)
    pcmk = a.cp_health().pacemaker
    assert pcmk is not None and pcmk.parsed
    assert pcmk.truncated is True


def test_cp_health_line_over_cap_marks_containers_truncated():
    responses = _all_ok()
    long_line = b"nova_api|Up 3 days ago " + b"x" * rhosp.MAX_CP_LINE_LEN + b"\n"
    responses[(C1.address, "containers")] = ok(PODMAN + long_line)
    a, _ = _cp(responses)
    by_node = dict(a.cp_health().containers_by_node)
    assert by_node["controller-1"].truncated is True
    assert by_node["controller-0"].truncated is False


@pytest.mark.parametrize("extra, truncated", [(0, False), (1, True)])
def test_cp_health_line_cap_boundary(extra, truncated):
    prefix = b"nova_api|Up "
    line = prefix + b"x" * (rhosp.MAX_CP_LINE_LEN - len(prefix) + extra) + b"\n"
    responses = _all_ok()
    responses[(C0.address, "containers")] = ok(line)
    a, _ = _cp(responses)
    status = dict(a.cp_health().containers_by_node)["controller-0"]
    assert status.truncated is truncated
    assert status.total == 1


def test_cp_health_long_line_redacted_before_cut(monkeypatch):
    seen = []
    real = rhosp.parse_crm_mon

    def spy(lines):
        lines = list(lines)
        seen.extend(lines)
        return real(lines)

    monkeypatch.setattr(rhosp, "parse_crm_mon", spy)
    # The secret straddles the cap: it must be masked before the cut.
    pad = b"y " * (rhosp.MAX_CP_LINE_LEN // 2 - 2)
    crm = CRM + b"  * " + pad + b"password=FAKEpass123 more\n"
    responses = _all_ok()
    for n in (C0, C1, C2):
        responses[(n.address, "pacemaker")] = ok(crm)
    a, _ = _cp(responses)
    result = a.cp_health()
    assert result.pacemaker is not None and result.pacemaker.truncated is True
    assert seen
    for line in seen:
        assert "FAKEpass" not in line
        assert len(line) <= rhosp.MAX_CP_LINE_LEN


# --------------------------------------------------------------------------
# log_timezone: per-node zone, --since on converted UTC time
# --------------------------------------------------------------------------

LOG_TZ = (LOGS / "nova-compute-local-tz.log").read_bytes()
TZ_NOW = datetime.datetime(2026, 11, 29, 3, 0, tzinfo=UTC)


def test_node_log_timezone_converts_and_since_filters():
    node = dataclasses.replace(N0, log_timezone="+07:00")
    cfg = dataclasses.replace(CFG, nodes=(node, N1))
    a, _ = adapter({N0.address: ok(LOG_TZ)}, cfg=cfg, now=TZ_NOW)
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert [format_record(r).split(" | ")[0] for r in result.records] == [
        "2026-11-29T02:44:05.325Z"
    ]
    assert "local-time error" in result.records[0].message


def test_top_level_log_timezone_applies_to_nodes():
    cfg = dataclasses.replace(CFG, log_timezone="Asia/Jakarta")
    a, _ = adapter({N0.address: ok(LOG_TZ)}, cfg=cfg, now=TZ_NOW)
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert len(result.records) == 1
    assert result.records[0].message.endswith("Fictional local-time error")


def test_without_log_timezone_naive_is_utc():
    # Old behavior: 09:44 is read as 09:44Z (and 08:30 as 08:30Z), both
    # "after" the 03:00Z clock, so --since 1h filters nothing.
    a, _ = adapter({N0.address: ok(LOG_TZ)}, now=TZ_NOW)
    result = a.fetch_logs(SVC, since=HOUR, node="compute-0")
    assert [format_record(r).split(" | ")[0] for r in result.records] == [
        "2026-11-29T08:30:00.000Z",
        "2026-11-29T09:44:05.325Z",
    ]


def test_merge_across_nodes_in_different_zones_follows_utc():
    # compute-0 (+07:00) 09:44 local = 02:44Z; compute-1 (UTC) 02:50 = 02:50Z,
    # compute-1 02:40 = 02:40Z. Text order by local wall time would be wrong.
    log1 = (
        b"2026-11-29 02:50:00.000 7 INFO nova.x [-] utc later\n"
        b"2026-11-29 02:40:00.000 7 INFO nova.x [-] utc earlier\n"
    )
    node = dataclasses.replace(N0, log_timezone="+07:00")
    cfg = dataclasses.replace(CFG, nodes=(node, N1))
    a, _ = adapter({N0.address: ok(LOG_TZ), N1.address: ok(log1)}, cfg=cfg, now=TZ_NOW)
    result = a.fetch_logs(SVC, since=HOUR)
    got = [(r.node, r.message.rsplit("] ", 1)[-1]) for r in result.records]
    assert got == [
        ("compute-1", "utc earlier"),
        ("compute-0", "Fictional local-time error"),
        ("compute-1", "utc later"),
    ]


def test_invalid_log_timezone_rejected_before_runner():
    node = dataclasses.replace(N0, log_timezone="../etc")
    cfg = dataclasses.replace(CFG, nodes=(node, N1))
    a, runner = adapter({N0.address: ok(LOG_TZ)}, cfg=cfg)
    with pytest.raises(PlatformError, match="invalid log_timezone in config") as info:
        a.fetch_logs(SVC, since=HOUR)
    assert "etc" not in str(info.value)
    assert runner.calls == []


# --------------------------------------------------------------------------
# R3-24c: wrapper ``version`` request and RhospAdapter.wrapper_versions
# --------------------------------------------------------------------------

INSTALL_VARS = ROOT / "node-wrapper" / "install-vars.yml"
VERSION_OUT = b"ostack-node-wrapper 2\n"


def test_version_command_and_argv():
    assert rhosp.version_command() == "version"
    assert "version" in rhosp.REMOTE_COMMANDS
    argv = ssh_argv(N0, "ostack-ro", rhosp.version_command())
    expected = ["ssh", *EXPECTED_OPTS, "-l", "ostack-ro", "--", "compute-0.example.test"]
    assert argv == expected + ["version"]
    assert ssh_argv(N1, None, "version") == ["ssh", *EXPECTED_OPTS, "--", "192.0.2.21", "version"]


def _host_key_options(argv):
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-o" and "HostKey" in argv[i + 1]]


@pytest.mark.parametrize(
    "remote",
    [
        tail_command("nova-compute"),
        grep_req_command("nova-compute", "req-" + "0" * 8 + "-0000-0000-0000-" + "0" * 12),
        rhosp.check_command("uptime"),
        rhosp.cp_command("pacemaker"),
        rhosp.version_command(),
    ],
)
@pytest.mark.parametrize("user", ["ostack-ro", None])
def test_every_wrapper_request_disables_update_host_keys(remote, user):
    """R4-9: ssh never learns extra host key types nor writes known_hosts.old."""
    argv = ssh_argv(N1, user, remote)
    assert argv[: 1 + len(EXPECTED_OPTS)] == ["ssh", *EXPECTED_OPTS]
    assert _host_key_options(argv) == ["StrictHostKeyChecking=yes", "UpdateHostKeys=no"]
    assert argv.count("UpdateHostKeys=no") == 1
    assert not any("UserKnownHostsFile" in a or "accept-new" in a for a in argv)
    assert "BatchMode=yes" in argv


def test_ssh_options_order_is_fixed():
    assert rhosp.SSH_OPTIONS[-4:] == ("-o", "RequestTTY=no", "-o", "UpdateHostKeys=no")


@pytest.mark.parametrize(
    "remote",
    [
        "version x",
        "version version",
        "versionx",
        "version ",
        " version",
        "version 2",
        "version -v",
        "Version",
        "version;id",
        "version\n",
    ],
)
def test_ssh_argv_rejects_version_with_anything_else(remote):
    with pytest.raises(ValueError):
        ssh_argv(N0, "ostack-ro", remote)


def _wrapper_version_line():
    text = WRAPPER.read_text(encoding="utf-8")
    version = re.search(r"^readonly VERSION=(\d+)$", text, re.MULTILINE)
    case = re.search(r"^    version\)\n(.*?)^        ;;$", text, re.MULTILINE | re.DOTALL)
    assert version is not None and case is not None
    (echo,) = re.findall(r'^        echo "(.*)"$', case.group(1), re.MULTILINE)
    return echo.replace("$VERSION", version.group(1))


def test_wrapper_version_line_identical_to_wrapper_and_install_vars():
    assert rhosp.WRAPPER_VERSION_LINE == "ostack-node-wrapper 2"
    assert rhosp.WRAPPER_VERSION_LINE == _wrapper_version_line()
    vars_text = INSTALL_VARS.read_text(encoding="utf-8")
    (value,) = re.findall(r"^ostack_wrapper_version_output: (.*)$", vars_text, re.MULTILINE)
    assert value.strip() == rhosp.WRAPPER_VERSION_LINE


def _versions(responses, cfg=CFG):
    a, runner = adapter(responses, cfg=cfg)
    return a.wrapper_versions(), runner


def test_wrapper_versions_all_ok_in_config_order():
    result, runner = _versions({N0.address: ok(VERSION_OUT), N1.address: ok(VERSION_OUT)})
    assert result == (
        rhosp.WrapperVersion("compute-0", rhosp.VERSION_OK),
        rhosp.WrapperVersion("compute-1", rhosp.VERSION_OK),
    )
    assert runner.calls == [
        ssh_argv(N0, "ostack-ro", "version"),
        ssh_argv(N1, "ostack-ro", "version"),
    ]


@pytest.mark.parametrize(
    "stdout",
    [
        b"ostack-node-wrapper 2",
        b"ostack-node-wrapper 2\n",
        b"ostack-node-wrapper 2\nextra line\n",
    ],
)
def test_wrapper_versions_ok_first_line(stdout):
    result, _ = _versions({N0.address: ok(stdout), N1.address: ok(stdout)})
    assert {r.status for r in result} == {rhosp.VERSION_OK}


@pytest.mark.parametrize(
    "stdout",
    [
        b"",
        b"\n",
        b"ostack-node-wrapper 1\n",
        b"ostack-node-wrapper 3\n",
        b"ostack-node-wrapper 2 \n",
        b"ostack-node-wrapper 2\r\n",
        b" ostack-node-wrapper 2\n",
        b"ostack-node-wrapper\t2\n",
        b"ostack-node-wrapper 2\x1b[0m\n",
        "ostack-node-wrapper 2é\n".encode(),
        b"\xffostack-node-wrapper 2\n",
        b"password=" + EVIL.encode() + b"\nostack-node-wrapper 2\n",
        b"x" * (rhosp.MAX_VERSION_BYTES + 10) + b"\nostack-node-wrapper 2\n",
        b"ostack-node-wrapper 2" + b"x" * rhosp.MAX_VERSION_BYTES,
    ],
)
def test_wrapper_versions_other_output_is_mismatch_and_not_kept(stdout):
    result, _ = _versions({N0.address: ok(stdout), N1.address: ok(VERSION_OUT)})
    assert result[0] == rhosp.WrapperVersion("compute-0", rhosp.VERSION_MISMATCH, None)
    assert result[1].status == rhosp.VERSION_OK
    assert EVIL not in repr(result)


def test_wrapper_versions_line_at_the_byte_cap_is_ok():
    stdout = VERSION_OUT + b"y" * rhosp.MAX_VERSION_BYTES
    result, _ = _versions({N0.address: ok(stdout), N1.address: ok(stdout)})
    assert {r.status for r in result} == {rhosp.VERSION_OK}


@pytest.mark.parametrize(
    "response, message",
    [
        (RunResult(2, b"", b"rejected"), "request rejected by node wrapper"),
        (RunResult(1, VERSION_OUT, b""), "node wrapper version failed (exit 1)"),
        (RunResult(126, b"", b""), "node wrapper version failed (exit 126)"),
        (RunResult(255, b"", b"Permission denied (publickey)."), None),
        (subprocess.TimeoutExpired(["ssh"], 60), "ssh timed out after 60s"),
        (FileNotFoundError("ssh"), "ssh client not found"),
        (PermissionError("ssh"), "ssh could not be started"),
    ],
)
def test_wrapper_versions_failures(response, message):
    result, runner = _versions({N0.address: response, N1.address: ok(VERSION_OUT)})
    assert result[0].node == "compute-0"
    assert result[0].status == rhosp.VERSION_FAILED
    if message is not None:
        assert result[0].error == message
    else:
        assert result[0].error.startswith("ssh failed")
    assert result[1] == rhosp.WrapperVersion("compute-1", rhosp.VERSION_OK)
    assert len(runner.calls) == 2  # one failure does not stop the others


def test_wrapper_versions_ssh_error_is_redacted():
    stderr = b"oops password=" + EVIL.encode()
    result, _ = _versions({N0.address: RunResult(255, b"", stderr), N1.address: ok(VERSION_OUT)})
    assert EVIL not in (result[0].error or "")


@pytest.mark.parametrize(
    "cfg, error",
    [
        (Config(platform="rhosp", nodes=(N0, Node(name="bad", address="-oProxy=x"))), None),
        (Config(platform="rhosp", ssh_user="-oProxy", nodes=(N0, N1)), None),
        (Config(platform="rhosp"), "no nodes configured"),
    ],
)
def test_wrapper_versions_validates_before_running(cfg, error):
    a, runner = adapter({}, cfg=cfg)
    with pytest.raises(PlatformError) as info:
        a.wrapper_versions()
    if error is not None:
        assert str(info.value) == error
    assert runner.calls == []
