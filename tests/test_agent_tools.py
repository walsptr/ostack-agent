"""Tests for the in-process ``ostack(argv)`` tool (``ostack_agent.agent.tools``).

No network, ssh, oc or cloud: the API and detection injection points of
:mod:`ostack_agent.cli` are replaced by fakes (``tests/conftest.py`` and the
fixtures below), and some tests swap ``cli.app`` for a small fake app.
"""

import ast
import dataclasses
import json
import re
from pathlib import Path
from typing import Any, List

import pytest
import typer
from typer.testing import CliRunner

from ostack_agent import agent_cli, cli
from ostack_agent.agent import tools
from ostack_agent.agent.prompt import SYSTEM_PROMPT
from ostack_agent.agent.provider import ostack_tool_spec
from ostack_agent.agent.tools import (
    ALLOWED_SUBCOMMANDS,
    MAX_ARG_LEN,
    MAX_ARGS,
    MAX_OUTPUT_CHARS,
    MAX_OUTPUT_LINES,
    TRUNCATED_MARKER,
    ToolResult,
    cap_output,
    run_ostack,
)
from ostack_agent.api.client import HTTP_GUARD_NOT_INSTALLED
from ostack_agent.cli import os_commands_help
from ostack_agent.osc import (
    ADMIN_CLI_REFUSED_MESSAGE,
    FORBIDDEN_MESSAGE,
    NOT_FOUND_MESSAGE,
    ROLE_UNVERIFIED_MESSAGE,
    OscError,
    OscUnavailable,
    RunResult,
)
from ostack_agent.osc_inprocess import BAD_REGION_MESSAGE, UNEXPECTED_MESSAGE
from ostack_agent.readonly import HTTP_GUARD_REFUSED, ReadOnlyViolation
from tests.fake_cloud import FakeConnection
from tests.osc_pin import use_clouds_home
from tests.test_agent_cli import _imported_modules

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
AGENT_PKG = PKG / "agent"

SHOW_ID = "8e4ffc9c-ac8b-4ca3-bfea-d098dbdc4515"
FAKE_SECRET = "hunter2"  # noqa: S105  # fake value, must be redacted


@pytest.fixture
def config(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Path:
    cfg = tmp_path / "config.yaml"
    cfg.write_text("platform: auto\n", encoding="utf-8")
    monkeypatch.setenv("OSTACK_CONFIG", str(cfg))
    return cfg


@pytest.fixture
def conn(config: Path, monkeypatch: pytest.MonkeyPatch) -> FakeConnection:
    config.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    fake = FakeConnection()
    monkeypatch.setattr(cli, "connection_factory", lambda _cfg: lambda: fake)
    return fake


class AppSpy:
    """Replaces ``cli.app`` and the in-process runner; records any use."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: List[Any] = []
        fake = typer.Typer()

        @fake.command()
        def detect() -> None:  # pragma: no cover - must never run
            self.calls.append("app")

        @fake.command()
        def info() -> None:  # pragma: no cover - must never run
            self.calls.append("app")

        real_invoke = tools._invoke

        def spy_invoke(argv: Any) -> Any:
            self.calls.append(("invoke", argv))
            return real_invoke(argv)

        monkeypatch.setattr(cli, "app", fake)
        monkeypatch.setattr(tools, "_invoke", spy_invoke)


@pytest.fixture
def spy(monkeypatch: pytest.MonkeyPatch) -> AppSpy:
    return AppSpy(monkeypatch)


def _fake_app(monkeypatch: pytest.MonkeyPatch, body: Any) -> None:
    """Install a fake ``ostack`` app whose ``detect`` command runs ``body``."""
    fake = typer.Typer(add_completion=False, pretty_exceptions_enable=False)

    @fake.command()
    def detect() -> None:
        body()

    @fake.command()
    def info() -> None:  # second command so "detect" stays a subcommand
        pass

    monkeypatch.setattr(cli, "app", fake)


# --------------------------------------------------------------------------
# 1. public API and limits
# --------------------------------------------------------------------------


def test_public_constants() -> None:
    assert ALLOWED_SUBCOMMANDS == ("detect", "info", "events", "logs", "cp-health", "node", "os")
    assert tools.REFUSED_SUBCOMMAND.endswith(
        "one of: detect, info, events, logs, cp-health, node, os"
    )
    assert (MAX_ARGS, MAX_ARG_LEN, MAX_OUTPUT_LINES, MAX_OUTPUT_CHARS) == (16, 256, 200, 16000)


def test_tool_result_is_frozen() -> None:
    result = ToolResult(exit_code=0, output="x")
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.exit_code = 1  # type: ignore[misc]
    assert result == ToolResult(0, "x")


def test_allowed_subcommands_exist_in_cli() -> None:
    names = {c.name or c.callback.__name__ for c in cli.app.registered_commands}
    names |= {g.name for g in cli.app.registered_groups}
    assert set(ALLOWED_SUBCOMMANDS) <= names


# --------------------------------------------------------------------------
# 2. validation before anything runs
# --------------------------------------------------------------------------

REFUSED_ARGVS = [
    pytest.param([], id="empty"),
    pytest.param((), id="empty-tuple"),
    pytest.param(["info"] + ["x"] * MAX_ARGS, id="17-items"),
    pytest.param(["info", "x" * (MAX_ARG_LEN + 1)], id="257-chars"),
    pytest.param(["info", ""], id="empty-item"),
    pytest.param("detect", id="plain-string"),
    pytest.param(b"detect", id="bytes"),
    pytest.param(None, id="none"),
    pytest.param({"detect": 1}, id="dict"),
    pytest.param(["info", b"server"], id="bytes-item"),
    pytest.param(["info", None], id="none-item"),
    pytest.param(["info", 1], id="int-item"),
    pytest.param(["chat"], id="chat"),
    pytest.param(["ask", "x"], id="ask"),
    pytest.param(["info", "server", "chat"], id="chat-later"),
    pytest.param(["logs", "nova-api", "--node", "ask"], id="ask-later"),
    pytest.param(["--version"], id="version"),
    pytest.param(["--help"], id="help"),
    pytest.param(["ostack", "detect"], id="ostack"),
    pytest.param(["ostack-agent"], id="ostack-agent"),
    pytest.param(["Detect"], id="capital"),
    pytest.param(["detect "], id="trailing-space"),
    pytest.param([" detect"], id="leading-space"),
    pytest.param(["bogus"], id="unknown-subcommand"),
    pytest.param(["info", "server;id"], id="semicolon"),
    pytest.param(["logs", "nova-api", "--req-id", "$(id)"], id="dollar-paren"),
    pytest.param(["info", "server", "`id`"], id="backtick"),
    pytest.param(["info", "server", "a|b"], id="pipe"),
    pytest.param(["info", "server", "a&b"], id="ampersand"),
    pytest.param(["info", "server", "a>b"], id="redirect"),
    pytest.param(["info", "server", "a<b"], id="redirect-in"),
    pytest.param(["info", "server", "a\\b"], id="backslash"),
    pytest.param(["info", "server", "{a}"], id="braces"),
    pytest.param(["info", "server", "'a'"], id="single-quote"),
    pytest.param(["info", "server", '"a"'], id="double-quote"),
    pytest.param(["info", "server", "a!"], id="bang"),
    pytest.param(["info", "server", "a*"], id="star"),
    pytest.param(["info", "server", "a?"], id="question"),
    pytest.param(["info", "server\n"], id="newline"),
    pytest.param(["info", "server\r"], id="cr"),
    pytest.param(["info", "ser\tver"], id="tab"),
    pytest.param(["info", "server\x00"], id="nul"),
    pytest.param(["info", "\x1b[31mserver"], id="escape"),
    pytest.param(["info", "ser​ver"], id="zero-width-space"),
    pytest.param(["info", "server "], id="line-separator"),
    pytest.param(["info", "server "], id="paragraph-separator"),
    pytest.param(["info", "‮server"], id="bidi-override"),
    pytest.param(["info", "\ud800"], id="lone-surrogate"),
    pytest.param(["detect\n"], id="newline-subcommand"),
]


@pytest.mark.parametrize("argv", REFUSED_ARGVS)
def test_refused_without_running_the_app(argv: Any, spy: AppSpy) -> None:
    result = run_ostack(argv)
    assert result.exit_code == 2
    assert result.output.startswith("ostack tool: refused")
    assert spy.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ["info", "server", "SECRETTOKEN;x"],
        ["logs", "nova-api", "--req-id", "$(SECRETTOKEN)"],
        ["info", "SECRETTOKEN\n"],
        ["SECRETTOKEN"],
        ["info", "SECRETTOKEN" * 30],
        ["chat", "SECRETTOKEN"],
    ],
)
def test_refusal_never_echoes_argv(argv: List[str], spy: AppSpy) -> None:
    result = run_ostack(argv)
    assert result.exit_code == 2
    assert "SECRETTOKEN" not in result.output
    assert spy.calls == []


def test_refusal_messages_are_fixed() -> None:
    messages = {
        run_ostack([]).output,
        run_ostack(None).output,  # type: ignore[arg-type]
        run_ostack(["info", "x" * 300]).output,
        run_ostack(["bogus"]).output,
        run_ostack(["chat"]).output,
        run_ostack(["info", "a\n"]).output,
        run_ostack(["info", "a;"]).output,
    }
    assert messages == {
        tools.REFUSED_COUNT,
        tools.REFUSED_TYPE,
        tools.REFUSED_LENGTH,
        tools.REFUSED_SUBCOMMAND,
        tools.REFUSED_AGENT,
        tools.REFUSED_CONTROL,
        tools.REFUSED_METACHAR,
    }


def test_every_refusal_starts_with_the_refused_prefix() -> None:
    # The TUI shows a tool result that starts with REFUSED_PREFIX as denied.
    for message in (
        tools.REFUSED_COUNT,
        tools.REFUSED_TYPE,
        tools.REFUSED_LENGTH,
        tools.REFUSED_SUBCOMMAND,
        tools.REFUSED_AGENT,
        tools.REFUSED_CONTROL,
        tools.REFUSED_METACHAR,
        tools.GUARD_REFUSED,
    ):
        assert message.startswith(tools.REFUSED_PREFIX), message
    assert tools.REFUSED_PREFIX == "ostack tool: refused"
    assert not tools.INTERNAL_ERROR.startswith(tools.REFUSED_PREFIX)


def test_limits_are_inclusive(spy: AppSpy) -> None:
    run_ostack(["info"] + ["x"] * (MAX_ARGS - 1))
    run_ostack(["info", "x" * MAX_ARG_LEN])
    assert [c[0] for c in spy.calls] == ["invoke", "invoke"]


def test_validated_copy_is_run(spy: AppSpy) -> None:
    argv = ["detect"]
    run_ostack(argv)
    assert spy.calls == [("invoke", ("detect",)), "app"]


# --------------------------------------------------------------------------
# 3. in-process execution, exit codes, no process exit
# --------------------------------------------------------------------------


def test_detect_unknown(config: Path) -> None:
    result = run_ostack(["detect"])
    assert result.exit_code == 1
    assert "platform: unknown" in result.output


def test_info_server_json(conn: FakeConnection) -> None:
    result = run_ostack(["info", "server", "--json"])
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert len(rows) == 4
    assert any(row["id"] == SHOW_ID for row in rows)
    assert conn.compute.write_calls == []


def test_info_server_text_secrets_redacted(conn: FakeConnection) -> None:
    result = run_ostack(["info", "server", SHOW_ID])
    assert result.exit_code == 0, result.output
    assert SHOW_ID in result.output
    for secret in ("FakeFixtureAdminPass1", "FakeFixtureMetaPass2", "adminPass"):
        assert secret not in result.output


def test_logs_unknown_service_is_cli_error(config: Path) -> None:
    config.write_text("platform: rhosp\n", encoding="utf-8")
    result = run_ostack(["logs", "bogus-svc"])
    # Same exit code and message as the `ostack` CLI (validation, no ssh).
    assert result.exit_code == 1
    assert result.output.startswith("ostack: unknown service")


@pytest.mark.parametrize(
    "argv",
    [["logs"], ["info", "server", "--bogus"], ["events"], ["cp-health", "extra", "args"]],
)
def test_click_usage_errors_exit_2(argv: List[str], config: Path) -> None:
    result = run_ostack(argv)
    assert result.exit_code == 2
    assert "Usage: ostack" in result.output


def test_subcommand_help_exit_0(config: Path) -> None:
    result = run_ostack(["info", "--help"])
    assert result.exit_code == 0
    assert result.output.startswith("Usage: ostack info")


def test_stdin_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[str] = []
    _fake_app(monkeypatch, lambda: seen.append(__import__("sys").stdin.read()))
    result = run_ostack(["detect"])
    assert result.exit_code == 0
    assert seen == [""]


def test_typer_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        typer.echo("out")
        raise typer.Exit(code=1)

    _fake_app(monkeypatch, body)
    assert run_ostack(["detect"]) == ToolResult(1, "out")


@pytest.mark.parametrize(
    ("code", "expected"),
    [(None, 0), (0, 0), (3, 3), ("SECRETTOKEN message", 1)],
)
def test_system_exit_does_not_leak(
    code: Any, expected: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def body() -> None:
        raise SystemExit(code)

    _fake_app(monkeypatch, body)
    result = run_ostack(["detect"])
    assert result.exit_code == expected
    assert "SECRETTOKEN" not in result.output


def test_unexpected_exception_reports_type_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        typer.echo("partial")
        raise RuntimeError(f"password={FAKE_SECRET} SECRETTOKEN")

    _fake_app(monkeypatch, body)
    result = run_ostack(["detect"])
    assert result.exit_code == 1
    assert result.output == "partial\nostack tool: internal error (RuntimeError)"
    assert "SECRETTOKEN" not in result.output and FAKE_SECRET not in result.output
    assert "Traceback" not in result.output


def test_read_only_violation_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        raise ReadOnlyViolation("SECRETTOKEN delete")

    _fake_app(monkeypatch, body)
    result = run_ostack(["detect"])
    assert result == ToolResult(1, tools.GUARD_REFUSED)


def test_streams_restored(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    before = (sys.stdin, sys.stdout, sys.stderr)

    def body() -> None:
        raise RuntimeError("x")

    _fake_app(monkeypatch, body)
    run_ostack(["detect"])
    assert (sys.stdin, sys.stdout, sys.stderr) == before


# --------------------------------------------------------------------------
# 4. output: stdout + stderr, redacted, capped
# --------------------------------------------------------------------------


def test_stdout_then_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        typer.echo("err-1", err=True)
        typer.echo("out-1")
        typer.echo("out-2")
        typer.echo("err-2", err=True)

    _fake_app(monkeypatch, body)
    assert run_ostack(["detect"]).output == "out-1\nout-2\nerr-1\nerr-2"


def test_stdout_without_newline_is_separated(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        typer.echo("out", nl=False)
        typer.echo("err", err=True)

    _fake_app(monkeypatch, body)
    assert run_ostack(["detect"]).output == "out\nerr"


def test_output_redacted_again(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        typer.echo(f"password={FAKE_SECRET}")
        typer.echo(f"transport_url=rabbit://guest:{FAKE_SECRET}@rabbit.example.com:5672/", err=True)

    _fake_app(monkeypatch, body)
    result = run_ostack(["detect"])
    assert FAKE_SECRET not in result.output
    assert "password=" in result.output


def test_output_line_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        for i in range(MAX_OUTPUT_LINES * 3):
            typer.echo(f"line {i} password={FAKE_SECRET}")

    _fake_app(monkeypatch, body)
    result = run_ostack(["detect"])
    lines = result.output.splitlines()
    assert len(lines) == MAX_OUTPUT_LINES
    assert lines[0].startswith("line 0 ")
    assert lines[-1] == TRUNCATED_MARKER
    assert FAKE_SECRET not in result.output


def test_output_char_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        for _ in range(10):
            typer.echo("x" * 5000)
        typer.echo(f"password={FAKE_SECRET}", err=True)

    _fake_app(monkeypatch, body)
    result = run_ostack(["detect"])
    assert len(result.output) <= MAX_OUTPUT_CHARS
    assert result.output.endswith("\n" + TRUNCATED_MARKER)
    assert FAKE_SECRET not in result.output


def test_output_exactly_at_limits_not_truncated(monkeypatch: pytest.MonkeyPatch) -> None:
    def body() -> None:
        for i in range(MAX_OUTPUT_LINES):
            typer.echo(str(i))

    _fake_app(monkeypatch, body)
    result = run_ostack(["detect"])
    assert len(result.output.splitlines()) == MAX_OUTPUT_LINES
    assert TRUNCATED_MARKER not in result.output


def test_cap_output_single_long_line() -> None:
    text = tools.cap_output("y" * (MAX_OUTPUT_CHARS + 1))
    assert len(text) == MAX_OUTPUT_CHARS
    assert text.endswith(TRUNCATED_MARKER)
    assert tools.cap_output("y" * MAX_OUTPUT_CHARS) == "y" * MAX_OUTPUT_CHARS


# --------------------------------------------------------------------------
# 3/6. static checks: no process execution in agent/, import isolation
# --------------------------------------------------------------------------

_FORBIDDEN_MODULES = {"subprocess", "os", "pty", "multiprocessing", "shlex", "pexpect"}
_FORBIDDEN_CALLS = {"exec", "eval", "compile", "__import__", "system", "popen", "spawn"}


def _agent_files() -> List[Path]:
    files = sorted(AGENT_PKG.rglob("*.py"))
    assert files, "agent package missing"
    return files


def test_agent_package_never_starts_processes() -> None:
    for path in _agent_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for name in _imported_modules(path):
            assert name.split(".")[0] not in _FORBIDDEN_MODULES, (path.name, name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                assert called not in _FORBIDDEN_CALLS, (path.name, called)
                assert not called.startswith(("exec", "spawn", "popen")), (path.name, called)
                for kw in node.keywords:
                    assert kw.arg != "shell", path.name
        text = path.read_text(encoding="utf-8")
        assert "subprocess" not in text and "shell=True" not in text and "os.system" not in text


def _imports_agent_package(name: str) -> bool:
    if name.startswith("."):
        bare = name.lstrip(".")
        return bare == "agent" or bare.startswith("agent.")
    return name == "ostack_agent.agent" or name.startswith("ostack_agent.agent.")


def test_import_matcher() -> None:
    assert _imports_agent_package("ostack_agent.agent")
    assert _imports_agent_package("ostack_agent.agent.tools")
    assert _imports_agent_package(".agent")
    assert _imports_agent_package("..agent.tools")
    assert not _imports_agent_package("ostack_agent.agent_cli")
    assert not _imports_agent_package("ostack_agent.api.agents")
    assert not _imports_agent_package(".agents")


def test_no_read_tool_module_imports_agent_package() -> None:
    offenders = []
    checked = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        # providers/ implements agent.provider.Provider; no read tool module
        # imports providers/ (tests/test_provider_openai_compat.py).
        # claude_runner.py is agent-app code (ProviderError); no read tool
        # module imports it (tests/test_claude_runner.py).
        # agent_app.py is the agent application (`ostack-agent ask`); only
        # agent_cli.py imports it (tests/test_agent_app.py).
        # tui/ is the full-screen chat of the agent application; no read
        # tool module imports it (tests/test_tui_view.py).
        if rel.startswith(("agent/", "providers/", "tui/")) or rel in (
            "agent_cli.py",
            "agent_app.py",
            "claude_runner.py",
        ):
            continue
        checked.add(rel)
        for name in _imported_modules(path):
            if _imports_agent_package(name):
                offenders.append((rel, name))
        if re.search(r"ostack_agent\.agent\b(?!_cli)", path.read_text(encoding="utf-8")):
            offenders.append((rel, "string reference"))
    assert offenders == []
    for required in (
        "cli.py",
        "normalize.py",
        "cphealth.py",
        "readonly.py",
        "redact.py",
        "output.py",
        "config.py",
        "detect.py",
        "rhoso_pods.py",
        "rhoso_status.py",
        "launcher.py",
        "api/client.py",
        "platform/base.py",
    ):
        assert required in checked


def _imports_export(name: str) -> bool:
    if name.startswith("."):
        bare = name.lstrip(".")
        return bare == "export" or bare.startswith("export.")
    return name == "ostack_agent.export" or name.startswith("ostack_agent.export.")


def test_export_import_matcher() -> None:
    assert _imports_export("ostack_agent.export")
    assert _imports_export("ostack_agent.export.write_export")
    assert _imports_export(".export")
    assert _imports_export("..export")
    assert not _imports_export("ostack_agent.exporter")
    assert not _imports_export("ostack_agent.api.export")
    assert not _imports_export(".exports")


def test_no_read_tool_module_imports_export() -> None:
    # Only the agent application may write export files; no read tool module
    # (and nothing in agent/, which stays free of file writes) imports it.
    offenders = []
    checked = set()
    for path in PKG.rglob("*.py"):
        rel = path.relative_to(PKG).as_posix()
        # agent_app.py is the agent application (`/export` in chat).
        if rel in ("export.py", "agent_cli.py", "agent_app.py"):
            continue
        checked.add(rel)
        for name in _imported_modules(path):
            if _imports_export(name):
                offenders.append((rel, name))
        if re.search(r"ostack_agent\.export\b", path.read_text(encoding="utf-8")):
            offenders.append((rel, "string reference"))
    assert offenders == []
    for required in ("cli.py", "readonly.py", "redact.py", "agent/transcript.py", "api/client.py"):
        assert required in checked


def test_export_module_imports_no_package_module() -> None:
    for name in _imported_modules(PKG / "export.py"):
        assert not name.startswith(("ostack_agent", ".")), name


def test_agent_imports_only_allowed_modules() -> None:
    for path in _agent_files():
        for name in _imported_modules(path):
            top = name.split(".")[0]
            assert top in (
                "abc",
                "contextlib",
                "dataclasses",
                "io",
                "json",
                "math",
                "pathlib",
                "re",
                "sys",
                "threading",
                "time",
                "typing",
                "unicodedata",
                "typer",
                "ostack_agent",
            ), (path.name, name)
            assert "agent_cli" not in name, (path.name, name)


# --------------------------------------------------------------------------
# 5. ``os``: the guarded openstack CLI through the tool (fake runner only)
# --------------------------------------------------------------------------

OSC_BIN = "/opt/osc-venv/bin/openstack"
OSC_SECRETS = ("FakeAgentOscPw1", "FakeAgentOscRabbit2", "FakeAgentOscTok3")


class FakeOsc:
    """Recording openstack runner/resolver installed as cli.osc_runner/osc_resolve
    (subprocess path: the config of ``_osc`` sets ``openstack_cli``)."""

    def __init__(self, result: RunResult) -> None:
        self.result = result
        self.calls: List[List[str]] = []

    def runner(self, argv: List[str], env: Any) -> RunResult:
        self.calls.append(list(argv))
        return self.result

    def resolve(self, cfg: Any) -> str:
        return OSC_BIN


def _osc(
    config: Path, monkeypatch: pytest.MonkeyPatch, data: Any = None, result: Any = None
) -> FakeOsc:
    config.write_text(
        f"platform: rhosp\ncloud: lab-reader\nopenstack_cli: {OSC_BIN}\n", encoding="utf-8"
    )
    if result is None:
        result = RunResult(0, json.dumps(data if data is not None else []).encode("utf-8"), b"")
    fake = FakeOsc(result)
    monkeypatch.setattr(cli, "osc_runner", fake.runner)
    monkeypatch.setattr(cli, "osc_resolve", fake.resolve)
    monkeypatch.setattr(cli, "osc_role_check", lambda cfg, clouds: ("reader",))
    use_clouds_home(config.parent, monkeypatch)
    return fake


def _cli_os(argv: List[str]) -> Any:
    return CliRunner().invoke(cli.app, argv)


def test_os_server_list_text_redacted(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {
            "ID": SHOW_ID,
            "Name": "web-01",
            "Status": "ACTIVE",
            "password": OSC_SECRETS[0],
            "transport_url": f"rabbit://guest:{OSC_SECRETS[1]}@rabbit.example.invalid:5672/",
            "token": OSC_SECRETS[2],
        }
    ]
    fake = _osc(config, monkeypatch, rows)
    result = run_ostack(["os", "server", "list"])
    assert result.exit_code == 0, result.output
    assert fake.calls == [[OSC_BIN, "server", "list", "--limit", "501", "-f", "json"]]
    assert SHOW_ID in result.output and "web-01" in result.output
    for secret in OSC_SECRETS:
        assert secret not in result.output
    assert "Traceback" not in result.output


def test_os_json_output_redacted(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _osc(config, monkeypatch, {"id": SHOW_ID, "password": OSC_SECRETS[0]})
    result = run_ostack(["os", "server", "show", SHOW_ID, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["id"] == SHOW_ID
    assert OSC_SECRETS[0] not in result.output


@pytest.mark.parametrize(
    "roles, message",
    [(("admin", "reader"), ADMIN_CLI_REFUSED_MESSAGE), ((), ROLE_UNVERIFIED_MESSAGE)],
)
def test_os_openstack_cli_admin_refused_like_cli(
    roles: Any, message: str, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _osc(config, monkeypatch, [{"ID": SHOW_ID}])
    monkeypatch.setattr(cli, "osc_role_check", lambda cfg, clouds: roles)
    argv = ["os", "server", "list"]
    result = run_ostack(argv)
    expected = _cli_os(argv)
    assert result.exit_code == expected.exit_code == 1
    assert result.output == expected.stderr.strip() == f"ostack: {message}"
    assert fake.calls == []


def test_os_openstack_cli_reader_role_runs(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _osc(config, monkeypatch, [{"ID": SHOW_ID, "Name": "web-01"}])
    result = run_ostack(["os", "server", "list"])
    assert result.exit_code == 0, result.output
    assert "web-01" in result.output
    assert fake.calls == [[OSC_BIN, "server", "list", "--limit", "501", "-f", "json"]]


GUARD_REFUSED_OS = [
    ["os", "server", "delete", "x"],
    ["os", "console", "log", "show", "x"],
    ["os", "credential", "list"],
    ["os", "server", "list", "--os-cloud", "x"],
    ["os", "server", "set", "--name", "y", "x"],
    ["os", "server", "list", "-f", "table"],
]


@pytest.mark.parametrize("argv", GUARD_REFUSED_OS)
def test_os_guard_refusal_never_runs_openstack(
    argv: List[str], config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _osc(config, monkeypatch)
    result = run_ostack(argv)
    assert result.exit_code != 0
    assert fake.calls == []
    # The same single line as the `ostack os` CLI, nothing more.
    expected = _cli_os(argv)
    assert expected.exit_code == result.exit_code
    assert result.output == expected.stderr.strip()
    assert result.output.startswith("ostack: ")
    assert len(result.output.splitlines()) == 1
    lowered = result.output.lower()
    for bad in ("traceback", "admin credential", "clouds.yaml"):
        assert bad not in lowered
    assert fake.calls == []


@pytest.mark.parametrize(
    "argv, message",
    [
        (["os", "server", "list", ";"], tools.REFUSED_METACHAR),
        (["os", "server", "show", "a|b"], tools.REFUSED_METACHAR),
        (["os", "server", "show", "$x"], tools.REFUSED_METACHAR),
        (["os", "server", "list", "*"], tools.REFUSED_METACHAR),
        (["os", "server", "show", "'x'"], tools.REFUSED_METACHAR),
        (["os", "server", "show", '"x"'], tools.REFUSED_METACHAR),
        (["os", "server", "show", "a\nb"], tools.REFUSED_CONTROL),
        (["os", "server", "show", "a\u200bb"], tools.REFUSED_CONTROL),
        (["os", "chat"], tools.REFUSED_AGENT),
        (["os", "server", "show", "ask"], tools.REFUSED_AGENT),
        (["os", "server", "list"] + ["--long"] * (MAX_ARGS - 2), tools.REFUSED_COUNT),
    ],
)
def test_os_argv_validation_still_applies(
    argv: List[str], message: str, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _osc(config, monkeypatch)
    result = run_ostack(argv)
    assert result == ToolResult(exit_code=2, output=message)
    assert fake.calls == []


def test_os_help_exit_0_and_capped(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _osc(config, monkeypatch)
    result = run_ostack(["os", "--help"])
    assert result.exit_code == 0
    assert result.output == cap_output(os_commands_help())
    assert len(result.output.splitlines()) <= MAX_OUTPUT_LINES
    assert len(result.output) <= MAX_OUTPUT_CHARS
    assert result.output.startswith("Usage: ostack os")
    assert fake.calls == []


def test_os_no_args_prints_help_capped(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Same exit code as the `ostack os` CLI without arguments (usage, 2).
    fake = _osc(config, monkeypatch)
    result = run_ostack(["os"])
    assert result.exit_code == _cli_os(["os"]).exit_code == 2
    assert result.output == cap_output(os_commands_help())
    assert len(result.output.splitlines()) <= MAX_OUTPUT_LINES
    assert len(result.output) <= MAX_OUTPUT_CHARS
    assert fake.calls == []


@pytest.mark.parametrize(
    "stderr, message",
    [
        (b"ERROR: Policy doesn't allow os_compute_api:servers:show (HTTP 403)", FORBIDDEN_MESSAGE),
        (b"No server with a name or ID of 'web-99' exists.", NOT_FOUND_MESSAGE),
    ],
)
def test_os_api_errors_one_line_like_cli(
    stderr: bytes, message: str, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _osc(config, monkeypatch, result=RunResult(1, b"", stderr))
    argv = ["os", "server", "show", "web-99"]
    result = run_ostack(argv)
    assert result == ToolResult(exit_code=1, output=f"ostack: {message}")
    assert result.output == _cli_os(argv).stderr.strip()
    lowered = result.output.lower()
    assert "admin credential" not in lowered and "clouds.yaml" not in lowered


def test_os_listed_in_tool_spec_prompt_and_agent_help() -> None:
    description = ostack_tool_spec().description
    listed = re.search(r"read-only ostack command \(([^)]*)\)", description)
    assert listed, description
    assert tuple(x.strip() for x in listed.group(1).split(",")) == ALLOWED_SUBCOMMANDS
    assert '["os", "port", "show", "<id>"]' in description
    assert '["os", "port", "show", "<id>"]' in SYSTEM_PROMPT
    assert "openstack" in SYSTEM_PROMPT
    help_text = agent_cli.app.info.help or ""
    match = re.search(r"read-only commands \(([^)]*)\)", help_text)
    assert match, help_text
    assert tuple(x.strip() for x in match.group(1).split(",")) == ALLOWED_SUBCOMMANDS


# Default path (no openstack_cli): the in-process runner, same lines as the CLI.


def _osc_inprocess(config: Path, monkeypatch: pytest.MonkeyPatch, outcome: Any) -> List[Any]:
    config.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    calls: List[Any] = []

    def inprocess(args: List[str], cloud: Any, region: Any) -> RunResult:
        calls.append((list(args), cloud, region))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(cli, "osc_inprocess_runner", inprocess)
    return calls


def test_os_default_path_runs_inprocess(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"ID": SHOW_ID, "Name": "web-01", "password": OSC_SECRETS[0]}]
    calls = _osc_inprocess(config, monkeypatch, RunResult(0, json.dumps(rows).encode(), b""))
    result = run_ostack(["os", "server", "list"])
    assert result.exit_code == 0, result.output
    assert calls == [(["server", "list", "--limit", "501"], "lab-reader", None)]
    assert "web-01" in result.output and OSC_SECRETS[0] not in result.output


@pytest.mark.parametrize(
    "outcome",
    [
        ReadOnlyViolation(HTTP_GUARD_REFUSED),
        ReadOnlyViolation(HTTP_GUARD_NOT_INSTALLED),
        OscUnavailable(),
        OscError(UNEXPECTED_MESSAGE),
        OscError(BAD_REGION_MESSAGE),
        RunResult(1, b"", b"ERROR: Policy doesn't allow os_compute_api:servers:show (HTTP 403)"),
    ],
)
def test_os_default_path_errors_like_cli(
    outcome: Any, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _osc_inprocess(config, monkeypatch, outcome)
    argv = ["os", "server", "show", "web-99"]
    result = run_ostack(argv)
    expected = _cli_os(argv)
    assert len(calls) == 2
    assert result.exit_code == expected.exit_code == 1
    assert result.output == expected.stderr.strip()
    assert result.output.startswith("ostack: ")
    assert len(result.output.splitlines()) == 1
    assert "Traceback" not in result.output


@pytest.mark.parametrize("argv", GUARD_REFUSED_OS)
def test_os_default_path_guard_refusal_never_runs(
    argv: List[str], config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _osc_inprocess(config, monkeypatch, RunResult(0, b"[]", b""))
    result = run_ostack(argv)
    assert result.exit_code == 1
    assert result.output.startswith("ostack: ")
    assert calls == []


@pytest.mark.filterwarnings("ignore:Support for InfluxDB")
def test_os_default_path_real_inprocess_through_tool(
    config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real run_inprocess (fake shell, fake transport) nested inside the
    # tool's own stream capture: output and a guard refusal come through.
    from ostack_agent.osc_inprocess import run_inprocess
    from tests.test_http_guard import NOVA, TOKEN_URL, FakeTransport
    from tests.test_osc_inprocess import SERVERS_JSON, Recorder, make_base

    config.write_text("platform: rhosp\ncloud: lab-reader\n", encoding="utf-8")
    transport = FakeTransport()

    class Shell(make_base(transport, Recorder())):  # type: ignore[misc]
        def take_action(self, argv: List[str]) -> int:
            self.client_manager.session.request(NOVA + "/servers/detail", "GET")
            self.stdout.write(SERVERS_JSON)
            return 0

    refusing = make_base(transport, Recorder(), requests=(("DELETE", NOVA + "/servers/abc"),))
    bases = [Shell, refusing]
    monkeypatch.setattr(
        cli,
        "osc_inprocess_runner",
        lambda args, cloud, region: run_inprocess(
            args, cloud, region, shell_factory=lambda: bases[0]
        ),
    )
    result = run_ostack(["os", "server", "list", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == json.loads(SERVERS_JSON)
    bases[0] = refusing
    result = run_ostack(["os", "server", "list"])
    assert result == ToolResult(exit_code=1, output=f"ostack: {HTTP_GUARD_REFUSED}")
    assert ("DELETE", NOVA + "/servers/abc") not in transport.seen
    assert transport.writes() == [("POST", TOKEN_URL), ("POST", TOKEN_URL)]
