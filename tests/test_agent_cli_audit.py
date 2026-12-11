"""Tests for ``ostack-agent audit`` (M5.4 item 1f-b).

The command reads the audit log through :func:`ostack_agent.audit.read_records`.
``provider_token.passwd_home`` is pointed at a temporary home (``tests/conftest.py``
makes it fail hard otherwise), so the real ``~/.local/state`` is never read.
Every secret below is a fake value.
"""

import ast
import datetime
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import agent_app, agent_cli, audit, cli, normalize, provider_token
from ostack_agent.audit import AuditError, AuditReadResult

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "audit"
UTC = datetime.timezone.utc
SESSION = "0123456789abcdef"
INVALID = "ostack-agent audit: invalid arguments (see 'ostack-agent audit --help')\n"

FAKE_PASSWORD = "FakePassw0rdValue"  # noqa: S105 - fake value, must be redacted
FAKE_OPTION_SECRET = "FakeOptSecret42"  # noqa: S105 - fake value
FAKE_TOKEN = "gAAAAAFakeFernetTokenValue0123456789abcdefABCDEF"  # noqa: S105 - fake

runner = CliRunner()


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    h.mkdir(mode=0o700)
    monkeypatch.setattr(provider_token, "passwd_home", lambda: str(h))
    return h


def app_dir(home):
    return home / ".local" / "state" / "ostack-agent"


def put_log(home, data, name="audit.jsonl"):
    path = app_dir(home)
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
        os.chmod(path, 0o700)
    target = path / name
    target.write_bytes(data.encode("ascii"))
    os.chmod(target, 0o600)
    return target


def ts(moment):
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def question(moment, text="q", **extra):
    record = {
        "ts": ts(moment),
        "event": "question",
        "session": SESSION,
        "operator": "stack",
        "sudo_user": "stack",
        "runtime_user": "ostack-agent",
        "provider": "claude-code",
        "model": "sonnet",
        "question": text,
    }
    record.update(extra)
    return record


def tool(moment, argv=("ostack", "cp-health"), exit_code=0, duration_ms=12, **extra):
    record = {
        "ts": ts(moment),
        "event": "tool",
        "session": SESSION,
        "operator": "stack",
        "sudo_user": "stack",
        "runtime_user": "ostack-agent",
        "argv": list(argv),
        "exit": exit_code,
        "duration_ms": duration_ms,
    }
    record.update(extra)
    return record


def jsonl(*records):
    return "".join(json.dumps(r, ensure_ascii=True, separators=(",", ":")) + "\n" for r in records)


def invoke(args):
    return runner.invoke(agent_cli.app, args)


def _fail_hard(*args, **kwargs):
    pytest.fail("ostack-agent audit reached a forbidden path", pytrace=False)


@pytest.fixture
def no_side_paths(monkeypatch):
    """Config, token, processes and the audit writer all fail hard."""
    monkeypatch.setattr(agent_cli, "load_config", _fail_hard)
    monkeypatch.setattr(agent_app, "load_config", _fail_hard)
    monkeypatch.setattr(provider_token, "load_token", _fail_hard)
    monkeypatch.setattr(provider_token, "save_token", _fail_hard)
    monkeypatch.setattr(agent_app, "new_audit_log", _fail_hard)
    monkeypatch.setattr(audit.AuditLog, "__init__", _fail_hard)
    monkeypatch.setattr(audit.AuditSession, "__init__", _fail_hard)
    for hook in ("launcher_exec", "launcher_run", "launcher_preflight"):
        monkeypatch.setattr(cli, hook, _fail_hard)
    monkeypatch.setattr("subprocess.Popen", _fail_hard)
    monkeypatch.setattr("subprocess.run", _fail_hard)
    monkeypatch.setattr(os, "system", _fail_hard)


# --------------------------------------------------------------------------
# 1. one read, one line per record, oldest first
# --------------------------------------------------------------------------


def test_fixture_lines_oldest_first(home, no_side_paths):
    put_log(home, (FIXTURES / "mixed.jsonl").read_text(encoding="ascii"))
    result = invoke(["audit"])
    assert result.exit_code == 0, result.output
    assert result.stderr == ""
    assert result.stdout.splitlines() == [
        "2026-12-09T10:00:00.000Z | 0123456789abcdef | stack | question"
        " | claude-code/sonnet | credential=- | why is vm-a in ERROR?",
        "2026-12-09T10:00:01.250Z | 0123456789abcdef | stack | tool | exit=0 | 1250ms"
        " | ostack info server vm-a",
        "2026-12-09T10:00:06.000Z | 0123456789abcdef | - | tool | exit=1 | -ms | ostack cp-health",
        "2026-12-09T10:00:07.000Z | 0123456789abcdef | stack | question"
        " | claude-code/sonnet | credential=- | is the control plane healthy?",
        "7 malformed lines skipped",
    ]
    assert "must never be returned" not in result.stdout


def test_reader_called_once_with_since_and_limit(monkeypatch):
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return AuditReadResult((), 0, 0)

    monkeypatch.setattr(audit, "read_records", fake)
    result = invoke(["audit", "--since", "2h", "--limit", "7"])
    assert result.exit_code == 0, result.output
    assert calls == [{"since": datetime.timedelta(hours=2), "limit": 7}]


def test_default_limit_is_100_and_no_since(monkeypatch):
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return AuditReadResult((), 0, 0)

    monkeypatch.setattr(audit, "read_records", fake)
    assert invoke(["audit"]).exit_code == 0
    assert calls == [{"since": None, "limit": 100}]
    assert agent_cli.AUDIT_DEFAULT_LIMIT == 100


@pytest.mark.parametrize("args", [["audit"], ["audit", "--since", "1h"]])
def test_no_log_is_no_records(home, no_side_paths, args):
    result = invoke(args)
    assert result.exit_code == 0, result.output
    assert result.stdout == "no audit records\n"
    assert result.stderr == ""


def test_empty_log_is_no_records(home, no_side_paths):
    put_log(home, "")
    result = invoke(["audit"])
    assert result.exit_code == 0
    assert result.stdout == "no audit records\n"


def test_omitted_footer(home, no_side_paths):
    now = datetime.datetime.now(UTC)
    put_log(home, jsonl(*(question(now, text=f"q{i}") for i in range(5))))
    result = invoke(["audit", "--limit", "2"])
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert [line.rsplit(" | ", 1)[1] for line in lines[:2]] == ["q3", "q4"]
    assert lines[2:] == ["3 older records omitted (use --since/--limit)"]


def test_rotated_files_oldest_first(home, no_side_paths):
    now = datetime.datetime.now(UTC)
    put_log(home, jsonl(question(now, text="old")), name="audit.jsonl.1")
    put_log(home, jsonl(question(now, text="new")))
    result = invoke(["audit"])
    assert [line.rsplit(" | ", 1)[1] for line in result.stdout.splitlines()] == ["old", "new"]


# --------------------------------------------------------------------------
# 2./3. format, JSON, redaction and terminal safety
# --------------------------------------------------------------------------


def test_text_and_json_redact_planted_secrets(home, no_side_paths):
    now = datetime.datetime.now(UTC)
    put_log(
        home,
        jsonl(
            question(now, text=f"login with password={FAKE_PASSWORD} and token {FAKE_TOKEN}"),
            tool(
                now,
                argv=["ostack", "os", "server", "list", "--os-password", FAKE_OPTION_SECRET],
            ),
            tool(now, argv=["ostack", "logs", "keystone", f"token={FAKE_TOKEN}"]),
        ),
    )
    for args in (["audit"], ["audit", "--json"]):
        result = invoke(args)
        assert result.exit_code == 0, result.output
        for secret in (FAKE_PASSWORD, FAKE_OPTION_SECRET, FAKE_TOKEN):
            assert secret not in result.stdout, args
        assert "password=" in result.stdout


def test_json_document(home, no_side_paths):
    put_log(home, (FIXTURES / "mixed.jsonl").read_text(encoding="ascii"))
    result = invoke(["audit", "--json", "--limit", "3"])
    assert result.exit_code == 0
    assert result.stdout.isascii()
    assert result.stdout.count("\n") == 1
    document = json.loads(result.stdout)
    assert list(document) == ["records", "omitted", "malformed"]
    assert document["omitted"] == 1
    assert document["malformed"] == 7
    keys = {"question": list(audit.QUESTION_KEYS), "tool": list(audit.TOOL_KEYS)}
    assert [r["event"] for r in document["records"]] == ["tool", "tool", "question"]
    for record in document["records"]:
        assert list(record) == keys[record["event"]]
    assert document["records"][1]["operator"] is None
    assert document["records"][1]["duration_ms"] is None


def test_json_without_records(home, no_side_paths):
    result = invoke(["audit", "--json"])
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {"records": [], "omitted": 0, "malformed": 0}


def test_no_terminal_escapes_or_newlines_from_the_log(home, no_side_paths):
    now = datetime.datetime.now(UTC)
    nasty = "a\x1b[31mred\x1b[0m\x07b\rc‮d​e\nf"
    put_log(
        home,
        jsonl(
            question(now, text=nasty, model="m\x1b]0;title\x07"),
            tool(now, argv=["ostack", nasty], operator="op\x1bX"),
        ),
    )
    result = invoke(["audit"])
    assert result.exit_code == 0
    lines = result.stdout.split("\n")
    assert lines[-1] == ""
    assert len(lines) == 3  # two records, no line from the log content
    for char in ("\x1b", "\x07", "\r", "‮", "​"):
        assert char not in result.stdout
    json_result = invoke(["audit", "--json"])
    assert json_result.stdout.isascii()
    assert "\x1b" not in json_result.stdout


def test_full_question_is_not_cut_to_200(home, no_side_paths):
    now = datetime.datetime.now(UTC)
    text = "x" * audit.MAX_QUESTION_CHARS
    put_log(home, jsonl(question(now, text=text)))
    result = invoke(["audit"])
    assert result.stdout.rstrip("\n").endswith(" | " + text)


def test_line_cap_fits_full_records():
    worst_question = audit.record_line(
        question(
            datetime.datetime(2026, 1, 1, tzinfo=UTC),
            text="q" * audit.MAX_QUESTION_CHARS,
            session="s" * audit.MAX_LABEL_CHARS,
            operator="o" * audit.MAX_LABEL_CHARS,
            provider="p" * audit.MAX_LABEL_CHARS,
            model="m" * audit.MAX_LABEL_CHARS,
        )
    )
    worst_tool = audit.record_line(
        tool(
            datetime.datetime(2026, 1, 1, tzinfo=UTC),
            argv=["a" * audit.MAX_ARG_CHARS] * audit.MAX_ARGV_ITEMS,
            exit_code=audit.EXIT_MIN,
            duration_ms=audit.MAX_DURATION_MS,
            session="s" * audit.MAX_LABEL_CHARS,
            operator="o" * audit.MAX_LABEL_CHARS,
        )
    )
    assert len(worst_question) <= agent_cli.AUDIT_LINE_CHARS
    assert len(worst_tool) <= agent_cli.AUDIT_LINE_CHARS


# --------------------------------------------------------------------------
# 4. --since
# --------------------------------------------------------------------------


def test_since_filters_by_record_time(home, no_side_paths):
    now = datetime.datetime.now(UTC)
    put_log(
        home,
        jsonl(
            question(now - datetime.timedelta(hours=3), text="three hours ago"),
            tool(now - datetime.timedelta(minutes=50)),
            question(now - datetime.timedelta(minutes=10), text="ten minutes ago"),
        ),
    )
    result = invoke(["audit", "--since", "1h"])
    assert result.exit_code == 0
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    assert " | tool | " in lines[0]
    assert lines[1].endswith(" | ten minutes ago")
    assert "three hours ago" not in result.stdout
    result = invoke(["audit", "--since", "5h"])
    assert len(result.stdout.splitlines()) == 3


@pytest.mark.parametrize("value", ["1s", "90m", "24h", "30d", "720h"])
def test_since_valid_values(monkeypatch, value):
    seen = []
    monkeypatch.setattr(
        audit, "read_records", lambda **kw: seen.append(kw) or AuditReadResult((), 0, 0)
    )
    assert invoke(["audit", "--since", value]).exit_code == 0
    assert seen[0]["since"] == normalize.parse_since(value)


# --------------------------------------------------------------------------
# 5. usage errors: fixed line, exit 2, nothing echoed, nothing read
# --------------------------------------------------------------------------

TOKENISH = "sk-FakeTokenValue0123456789abcdef"


@pytest.mark.parametrize(
    "args",
    [
        ["audit", "--since", TOKENISH],
        ["audit", "--since", "31d"],
        ["audit", "--since", "0h"],
        ["audit", "--since", ""],
        ["audit", "--since"],
        ["audit", f"--since={TOKENISH}"],
        ["audit", "--limit", TOKENISH],
        ["audit", "--limit", "0"],
        ["audit", "--limit", "1001"],
        ["audit", "--limit", "-1"],
        ["audit", "--limit", "1.5"],
        ["audit", TOKENISH],
        ["audit", "--json", TOKENISH],
        [f"--{TOKENISH}"],
        ["audit", f"--{TOKENISH}"],
        ["audit", "--json=yes"],
    ],
)
def test_usage_errors_are_fixed_and_never_echo(monkeypatch, args):
    monkeypatch.setattr(audit, "read_records", _fail_hard)
    # Before the nesting guard: a usage error wins even inside a session.
    monkeypatch.setenv("OSTACK_AGENT_SESSION", "1")
    result = invoke(args)
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    expected = agent_cli.UNKNOWN_COMMAND + "\n" if args[0] != "audit" else INVALID
    assert result.stderr == expected
    assert TOKENISH not in result.output


def test_audit_is_argument_checked():
    assert "audit" in agent_cli.ARGUMENT_CHECKED_COMMANDS
    assert agent_cli.invalid_arguments("audit") == INVALID.rstrip("\n")


# --------------------------------------------------------------------------
# 6. nesting guard
# --------------------------------------------------------------------------


@pytest.mark.parametrize("marker", ["OSTACK_AGENT_SESSION", "CLAUDECODE"])
@pytest.mark.parametrize("args", [["audit"], ["audit", "--json", "--since", "1h"]])
def test_nesting_guard_before_reading(monkeypatch, marker, args):
    monkeypatch.setattr(audit, "read_records", _fail_hard)
    monkeypatch.setenv(marker, "1")
    result = invoke(args)
    assert result.exit_code == 1
    assert result.stdout == ""


# --------------------------------------------------------------------------
# 7. errors
# --------------------------------------------------------------------------


def test_unsafe_file_is_fixed_error(home, no_side_paths):
    path = put_log(home, "")
    os.chmod(path, 0o644)
    result = invoke(["audit"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"ostack-agent: {audit.ERR_FILE}\n"
    assert str(home) not in result.output


def test_symlinked_dir_is_fixed_error(home, tmp_path, no_side_paths):
    other = tmp_path / "elsewhere"
    other.mkdir(mode=0o700)
    (home / ".local" / "state").mkdir(parents=True)
    (home / ".local" / "state" / "ostack-agent").symlink_to(other)
    result = invoke(["audit"])
    assert result.exit_code == 1
    assert result.stderr == f"ostack-agent: {audit.ERR_DIR}\n"
    assert str(tmp_path) not in result.output


def test_audit_error_message_is_shown(monkeypatch):
    def fail(**kwargs):
        raise AuditError(audit.ERR_READ)

    monkeypatch.setattr(audit, "read_records", fail)
    result = invoke(["audit", "--json"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"ostack-agent: {audit.ERR_READ}\n"


def test_value_error_is_never_a_traceback(monkeypatch):
    def fail(**kwargs):
        raise ValueError("/home/someone/secret detail")

    monkeypatch.setattr(audit, "read_records", fail)
    result = invoke(["audit"])
    assert result.exit_code == 1
    assert result.stderr == agent_cli.AUDIT_READ_FAILED + "\n"
    assert "Traceback" not in result.output
    assert "someone" not in result.output


def test_home_lookup_failure_is_fixed_error(monkeypatch):
    # conftest: the passwd home lookup fails hard (KeyError-like) by default.
    monkeypatch.setattr(provider_token, "passwd_home", lambda: (_ for _ in ()).throw(KeyError()))
    result = invoke(["audit"])
    assert result.exit_code == 1
    assert result.stderr == f"ostack-agent: {audit.ERR_HOME}\n"


# --------------------------------------------------------------------------
# 8. read-only
# --------------------------------------------------------------------------


@pytest.mark.parametrize("args", [["audit"], ["audit", "--json"], ["audit", "--since", "1h"]])
def test_creates_nothing(home, no_side_paths, args):
    result = invoke(args)
    assert result.exit_code == 0, result.output
    assert list(home.iterdir()) == []


def test_existing_log_is_unchanged(home, no_side_paths):
    path = put_log(home, (FIXTURES / "mixed.jsonl").read_text(encoding="ascii"))
    before = (path.read_bytes(), path.stat().st_mtime_ns, sorted(os.listdir(path.parent)))
    assert invoke(["audit"]).exit_code == 0
    after = (path.read_bytes(), path.stat().st_mtime_ns, sorted(os.listdir(path.parent)))
    assert before == after


def _audit_attributes(tree):
    return {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "audit"
    }


def test_agent_cli_uses_only_the_reader_of_audit():
    tree = ast.parse((PKG / "agent_cli.py").read_text(encoding="utf-8"))
    assert _audit_attributes(tree) == {
        "AuditError",
        "ERR_READ",
        "MAX_READ_RECORDS",
        "MAX_RECORD_BYTES",
        "read_records",
        "render_json",
        "render_text",
    }


# --------------------------------------------------------------------------
# 9. `ostack audit` is not a tool command
# --------------------------------------------------------------------------


def test_ostack_has_no_audit_command(monkeypatch):
    monkeypatch.setattr(audit, "read_records", _fail_hard)
    result = runner.invoke(cli.app, ["audit"])
    assert result.exit_code == 2
    assert "audit" not in [c.name for c in cli.app.registered_commands]


def test_help_lists_audit():
    result = invoke(["--help"])
    assert result.exit_code == 0
    assert "'audit' shows the audit log" in " ".join(result.stdout.split())
    help_result = invoke(["audit", "--help"])
    assert help_result.exit_code == 0
    flat = " ".join(help_result.stdout.split())
    assert "--since AGE" in flat
    assert "--limit N" in flat
    assert "not a tamper-proof log" in flat


# --------------------------------------------------------------------------
# renderers (pure)
# --------------------------------------------------------------------------


def test_render_text_and_footers():
    moment = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    result = AuditReadResult(
        (question(moment, provider=None, model=None), tool(moment, exit_code=None)), 4, 2
    )
    assert audit.render_text(result) == [
        "2026-12-09T10:00:00.000Z | 0123456789abcdef | stack | question | -/- | credential=- | q",
        "2026-12-09T10:00:00.000Z | 0123456789abcdef | stack | tool | exit=- | 12ms"
        " | ostack cp-health",
        "4 older records omitted (use --since/--limit)",
        "2 malformed lines skipped",
    ]
    assert audit.render_text(AuditReadResult((), 0, 0)) == ["no audit records"]
    assert audit.render_text(AuditReadResult((), 0, 3)) == [
        "no audit records",
        "3 malformed lines skipped",
    ]


def test_render_json_is_ascii():
    moment = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    text = audit.render_json(AuditReadResult((question(moment, text="café"),), 0, 0))
    assert text.isascii()
    assert json.loads(text)["records"][0]["question"] == "café"


README = Path(__file__).resolve().parent.parent / "README.md"
AUDIT_HEADING = "### `ostack-agent audit` (audit log)"


def readme_audit_section() -> str:
    text = README.read_text(encoding="utf-8")
    start = text.index(AUDIT_HEADING)
    end = text.index("\n## ", start)
    return " ".join(text[start:end].split())


def test_readme_audit_section_matches_the_code():
    section = readme_audit_section()
    assert f"`{audit.DISPLAY_PATH}`" in section
    assert "Tool output is never logged." in section
    assert "not a tamper-proof log" in section
    assert f"{audit.MAX_BYTES // (1024 * 1024)} MiB" in section
    assert f"({audit.BACKUPS} copies;" in section
    assert f"at most {audit.MAX_QUESTION_CHARS} characters" in section
    assert f"1 to {audit.MAX_READ_RECORDS}, default {agent_cli.AUDIT_DEFAULT_LIMIT}" in section
    assert f"`{audit.MAX_SINCE.days}d`" in section
    assert "$ ostack-agent audit --since 1h" in section
    assert " ".join(agent_cli.invalid_arguments("audit").split()) in section
    assert "There is no `ostack audit`" in section


# --------------------------------------------------------------------------
# credential role class (M5.5 R4-e7b)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("role", audit.CREDENTIAL_CLASSES)
def test_record_line_shows_the_credential_class(role):
    moment = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    line = audit.record_line(question(moment, text="why?", credential=role))
    assert line == (
        "2026-12-09T10:00:00.000Z | 0123456789abcdef | stack | question"
        f" | claude-code/sonnet | credential={role} | why?"
    )


def test_record_line_without_credential_is_a_dash():
    moment = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    for record in (question(moment), question(moment, credential=None)):
        assert " | credential=- | q" in audit.record_line(record)


def test_tool_line_is_unchanged_by_the_credential():
    moment = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    assert "credential" not in audit.record_line(tool(moment))


def test_cli_text_and_json_show_the_credential(home, no_side_paths):
    now = datetime.datetime.now(UTC)
    put_log(home, jsonl(question(now, text="old"), question(now, text="new", credential="admin")))
    text = invoke(["audit"])
    assert text.exit_code == 0, text.output
    lines = text.stdout.splitlines()
    assert lines[0].endswith(" | claude-code/sonnet | credential=- | old")
    assert lines[1].endswith(" | claude-code/sonnet | credential=admin | new")
    document = json.loads(invoke(["audit", "--json"]).stdout)
    for record in document["records"]:
        assert list(record) == list(audit.QUESTION_KEYS)
    assert [r["credential"] for r in document["records"]] == [None, "admin"]


def test_readme_audit_example_matches_record_line():
    """The README example lines are what record_line prints for those records."""
    section = README.read_text(encoding="utf-8")
    start = section.index(AUDIT_HEADING)
    block = section[start:].split("```", 2)[1]
    shown = [line for line in block.splitlines() if line.startswith("2026-")]
    moment = datetime.datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
    record = question(
        moment, text="why is vm-a in ERROR?", credential="reader", session="0123456789abcdef"
    )
    later = datetime.datetime(2026, 12, 9, 10, 0, 1, 250000, tzinfo=UTC)
    call = tool(later, argv=["ostack", "info", "server", "vm-a"], duration_ms=1250)
    assert shown == [audit.record_line(record), audit.record_line(call)]
    assert "credential" in readme_audit_section()
