"""Tests for ``ostack_agent.version`` and ``ostack-agent --version`` (M5.4 item 3a)."""

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from ostack_agent import __version__, agent_app, agent_cli, cli, provider_token, version

runner = CliRunner()
ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"
FULL = "0123456789abcdef0123456789abcdef01234567"
PLAIN = f"ostack-agent {__version__}\n"


@pytest.fixture
def commit_file(tmp_path, monkeypatch):
    path = tmp_path / "BUILD_COMMIT"
    monkeypatch.setattr(version, "BUILD_COMMIT_PATH", str(path))
    return path


def _run_version():
    return runner.invoke(agent_cli.app, ["--version"])


# --------------------------------------------------------------------------
# 1. pure helpers
# --------------------------------------------------------------------------


def test_build_commit_path_is_beside_the_package():
    assert version.BUILD_COMMIT_PATH == str(Path(version.__file__).parent / "BUILD_COMMIT")


@pytest.mark.parametrize(
    "data, expected",
    [
        (b"abc1234", "abc1234"),
        (b"abc1234\n", "abc1234"),
        (b"0123456789abcdef0123", "0123456789abcdef0123"),
        (b"0123456789abcdef0123456789abcdef0123456", "0123456789abcdef0123456789abcdef0123456"),
        (FULL.encode(), "0123456789ab"),
        (FULL.encode() + b"\n", "0123456789ab"),
    ],
)
def test_parse_valid(data, expected):
    assert version.parse_build_commit(data) == expected


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\n",
        b"ABC1234",
        b"abc123g",
        b"abc12",
        b"abc123",
        (FULL + "8").encode(),
        b"abc1234\n\n",
        b"abc1234\r\n",
        b"abc1234\nabc1234",
        b"abc1234\nabc1234\n",
        b" abc1234",
        b"abc1234 ",
        b"\tabc1234",
        "abc1234é".encode(),
        b"abc1234\xff",
        b"abc1234\x00",
        b"a" * 129,
        b"a" * 128,
    ],
)
def test_parse_invalid(data):
    assert version.parse_build_commit(data) is None


def test_version_line():
    assert version.version_line("ostack-agent", "1.2.3", None) == "ostack-agent 1.2.3"
    assert version.version_line("ostack-agent", "1.2.3", "") == "ostack-agent 1.2.3"
    assert (
        version.version_line("ostack-agent", "1.2.3", "abc1234")
        == "ostack-agent 1.2.3 (commit abc1234)"
    )


# --------------------------------------------------------------------------
# 2. reading the file
# --------------------------------------------------------------------------


def test_read_missing(commit_file):
    assert version.read_build_commit() is None


def test_read_valid_default_and_explicit_path(commit_file, tmp_path):
    commit_file.write_bytes(b"abc1234\n")
    assert version.read_build_commit() == "abc1234"
    other = tmp_path / "other"
    other.write_bytes(FULL.encode())
    assert version.read_build_commit(str(other)) == "0123456789ab"


def test_read_symlink_refused(commit_file, tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"abc1234\n")
    commit_file.symlink_to(target)
    assert version.read_build_commit() is None


def test_read_directory_refused(commit_file):
    commit_file.mkdir()
    assert version.read_build_commit() is None


def test_read_fifo_refused_without_blocking(commit_file):
    os.mkfifo(str(commit_file))
    assert version.read_build_commit() is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_read_unreadable(commit_file):
    commit_file.write_bytes(b"abc1234\n")
    commit_file.chmod(0)
    try:
        assert version.read_build_commit() is None
    finally:
        commit_file.chmod(0o600)


def test_read_oversized_reads_at_most_129_bytes(commit_file, monkeypatch):
    commit_file.write_bytes(b"a" * 4096)
    sizes = []
    real_read = os.read

    def _read(fd, n):
        sizes.append(n)
        return real_read(fd, n)

    monkeypatch.setattr(version.os, "read", _read)
    assert version.read_build_commit() is None
    assert sizes and sum(sizes) <= 129 and sizes[0] == 129


def test_read_oserror_on_read_is_ignored(commit_file, monkeypatch):
    commit_file.write_bytes(b"abc1234\n")

    def _fail(fd, n):
        raise OSError("boom")

    monkeypatch.setattr(version.os, "read", _fail)
    assert version.read_build_commit() is None


def test_read_does_not_write(commit_file, tmp_path):
    commit_file.write_bytes(b"abc1234\n")
    before = sorted(p.name for p in tmp_path.iterdir())
    mtime = commit_file.stat().st_mtime_ns
    assert version.read_build_commit() == "abc1234"
    assert sorted(p.name for p in tmp_path.iterdir()) == before
    assert commit_file.stat().st_mtime_ns == mtime


# --------------------------------------------------------------------------
# 3. ostack-agent --version
# --------------------------------------------------------------------------


def test_cli_without_file(commit_file):
    result = _run_version()
    assert result.exit_code == 0
    assert result.stdout == PLAIN


def test_cli_with_short_hash(commit_file):
    commit_file.write_bytes(b"abc1234\n")
    result = _run_version()
    assert result.exit_code == 0
    assert result.stdout == f"ostack-agent {__version__} (commit abc1234)\n"


def test_cli_with_full_hash(commit_file):
    commit_file.write_bytes(FULL.encode() + b"\n")
    result = _run_version()
    assert result.exit_code == 0
    assert result.stdout == f"ostack-agent {__version__} (commit 0123456789ab)\n"


@pytest.mark.parametrize(
    "data",
    [b"SECRET-TOKEN-VALUE\n", b"abc1234\nmore\n", b"abc1234\xff", b"", b"x" * 500],
)
def test_cli_invalid_file_ignored_silently(commit_file, data):
    commit_file.write_bytes(data)
    result = _run_version()
    assert result.exit_code == 0
    assert result.output == PLAIN
    assert "Traceback" not in result.output
    assert "SECRET" not in result.output and "more" not in result.output


def test_cli_symlink_ignored(commit_file, tmp_path):
    target = tmp_path / "target"
    target.write_bytes(b"abc1234\n")
    commit_file.symlink_to(target)
    assert _run_version().output == PLAIN


def test_cli_runs_no_process_and_reads_no_config_token_or_audit(commit_file, monkeypatch):
    commit_file.write_bytes(b"abc1234\n")
    calls = []

    def _forbid(name):
        def _fail(*args, **kwargs):
            calls.append(name)
            raise AssertionError(name)

        return _fail

    for name in ("Popen", "run", "call", "check_call", "check_output"):
        monkeypatch.setattr(subprocess, name, _forbid(f"subprocess.{name}"))
    for name in ("system", "execv", "execve", "execvp", "fork", "posix_spawn"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, _forbid(f"os.{name}"))
    monkeypatch.setattr(agent_cli, "load_config", _forbid("agent_cli.load_config"))
    monkeypatch.setattr(cli, "load_config", _forbid("cli.load_config"))
    for name in dir(provider_token):
        if name.startswith(("load", "read", "store", "remove", "write")):
            monkeypatch.setattr(provider_token, name, _forbid(f"provider_token.{name}"))
    for name in ("read_records", "AuditSession"):
        monkeypatch.setattr(agent_cli.audit, name, _forbid(f"audit.{name}"))
    for name in ("run_ask", "run_chat", "claude_popen", "claude_preflight"):
        monkeypatch.setattr(agent_app, name, _forbid(f"agent_app.{name}"))
    result = _run_version()
    assert result.exit_code == 0
    assert result.stdout == f"ostack-agent {__version__} (commit abc1234)\n"
    assert calls == []


def test_ostack_version_unchanged(commit_file):
    commit_file.write_bytes(b"abc1234\n")
    result = runner.invoke(cli.app, ["--version"])
    assert result.exit_code == 0
    assert result.stdout == PLAIN


# --------------------------------------------------------------------------
# 4. module imports (AST)
# --------------------------------------------------------------------------


def _imports(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            mod = ("." * node.level) + (node.module or "")
            names.add(mod)
            names.update(f"{mod}.{alias.name}" for alias in node.names)
    return names


def test_version_module_imports_only_stdlib_basics():
    names = _imports(PKG / "version.py")
    assert {n.split(".")[0] for n in names} <= {"os", "re", "stat", "typing"}
    for name in names:
        assert not name.startswith(("subprocess", "socket", "ostack_agent")), name


AGENT_SIDE = (
    "agent_cli",
    "agent_app",
    "agent",
    "providers",
    "tui",
    "export",
    "provider_token",
    "setup_token",
    "setup_token_runner",
    "config_writer",
    "ssh_writer",
    "doctor",
    "audit",
)


def test_version_module_imports_no_agent_side_module():
    for name in _imports(PKG / "version.py"):
        parts = name.lstrip(".").split(".")
        assert not any(part in AGENT_SIDE for part in parts), name


def test_version_module_calls_no_process_api():
    tree = ast.parse((PKG / "version.py").read_text(encoding="utf-8"))
    forbidden = {"system", "popen", "Popen", "spawn", "fork", "eval", "exec", "__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            assert name not in forbidden and not name.startswith(("exec", "spawn")), name


# --------------------------------------------------------------------------
# 5. packaging, CHANGELOG and README
# --------------------------------------------------------------------------


def test_build_commit_is_package_data_and_git_ignored():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = text.split("[tool.setuptools.package-data]\n", 1)[1].split("\n\n", 1)[0]
    assert 'ostack_agent = ["BUILD_COMMIT"]' in section.splitlines()
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/src/ostack_agent/BUILD_COMMIT" in ignored


def test_changelog_has_unreleased_and_current_version():
    path = ROOT / "CHANGELOG.md"
    assert path.is_file()
    headings = re.findall(r"^## \[([^\]]+)\]", path.read_text(encoding="utf-8"), flags=re.M)
    assert headings[0] == "Unreleased"
    assert __version__ in headings


def test_readme_documents_version_output():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "ostack-agent --version" in text
    assert f"ostack-agent {__version__}\n" in text
    assert f"ostack-agent {__version__} (commit 0123456789ab)" in text
    assert "`BUILD_COMMIT`" in text
