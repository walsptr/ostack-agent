"""Tests for platform/base.py and platform/rhosp.py with a fake ssh runner.

No real ssh or network: the runner is injected and returns fixture bytes.
"""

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
    assert PlatformAdapter.__abstractmethods__ == frozenset({"fetch_logs", "node_check"})
    params = inspect.signature(PlatformAdapter.fetch_logs).parameters
    assert list(params) == ["self", "service", "since", "req_id", "node"]
    assert params["since"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["req_id"].default is None
    assert params["node"].default is None
    with pytest.raises(TypeError):
        PlatformAdapter()  # type: ignore[abstract]


@pytest.mark.parametrize("module", [base, rhosp])
def test_no_generic_command_method(module):
    for cls in (PlatformAdapter, RhospAdapter):
        public = {n for n in dir(cls) if not n.startswith("_")}
        assert public == {"fetch_logs", "node_check"}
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
        "version",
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
    assert len(result.lines[0]) <= rhosp.MAX_CHECK_LINE_LEN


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
