"""Tests for ostack_agent.osc (openstack binary resolution, R3-17 part 2a)."""

import ast
import os
import stat
from pathlib import Path
from typing import Callable, Dict, Optional

import pytest

from ostack_agent import launcher, osc
from ostack_agent.config import Config, parse_config
from ostack_agent.osc import UNAVAILABLE_MESSAGE, OscUnavailable, resolve_openstack

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "src" / "ostack_agent"

HIDDEN_DIR = "/opt/s3cr3t-dir"


def _exe(path: Path) -> Path:
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _assert_static(exc: pytest.ExceptionInfo, *values: str) -> None:  # type: ignore[type-arg]
    message = str(exc.value)
    assert message == UNAVAILABLE_MESSAGE
    assert "\n" not in message
    for value in values:
        assert value not in message


# --------------------------------------------------------------------------
# Real file system (tmp_path)
# --------------------------------------------------------------------------


def test_default_resolves_venv_bin_openstack(tmp_path: Path) -> None:
    binary = _exe(tmp_path / "openstack")
    result = resolve_openstack(Config(), venv_bin=str(tmp_path))
    assert result == str(binary)
    assert os.path.isabs(result)


def test_default_venv_bin_is_interpreter_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    assert osc.default_venv_bin() == launcher.default_venv_bin()
    monkeypatch.setattr(osc.sys, "executable", "/opt/venv-x/bin/python3")
    assert osc.default_venv_bin() == "/opt/venv-x/bin"


def test_default_without_venv_bin_uses_interpreter_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = []

    def lstat_fn(path: str) -> os.stat_result:
        seen.append(path)
        raise FileNotFoundError(path)

    monkeypatch.setattr(osc.sys, "executable", "/opt/venv-x/bin/python3")
    with pytest.raises(OscUnavailable):
        resolve_openstack(Config(), lstat_fn=lstat_fn)
    assert seen == ["/opt/venv-x/bin/openstack"]


def test_configured_openstack_cli_wins(tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    binary = _exe(other / "osc-bin")
    _exe(tmp_path / "openstack")
    cfg = parse_config({"openstack_cli": str(binary)})
    assert resolve_openstack(cfg, venv_bin=str(tmp_path)) == str(binary)


def test_missing_binary_rejected(tmp_path: Path) -> None:
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(), venv_bin=str(tmp_path))
    _assert_static(exc, str(tmp_path))


def test_missing_configured_binary_rejected(tmp_path: Path) -> None:
    path = str(tmp_path / "s3cr3t-missing")
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(openstack_cli=path), venv_bin=str(tmp_path))
    _assert_static(exc, path, "s3cr3t")


def test_directory_rejected(tmp_path: Path) -> None:
    (tmp_path / "openstack").mkdir()
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(), venv_bin=str(tmp_path))
    _assert_static(exc, str(tmp_path))


def test_non_executable_rejected(tmp_path: Path) -> None:
    binary = tmp_path / "openstack"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o644)
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(), venv_bin=str(tmp_path))
    _assert_static(exc, str(tmp_path))


def test_relative_configured_path_rejected(tmp_path: Path) -> None:
    # Config() built directly bypasses the loader; resolve re-checks.
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(openstack_cli="s3cr3t/openstack"), venv_bin=str(tmp_path))
    _assert_static(exc, "s3cr3t")


def test_relative_venv_bin_rejected() -> None:
    with pytest.raises(OscUnavailable):
        resolve_openstack(Config(), venv_bin="relative-bin")


def test_nul_in_configured_path_rejected(tmp_path: Path) -> None:
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(openstack_cli="/opt/s3cr3t\x00x"), venv_bin=str(tmp_path))
    _assert_static(exc, "s3cr3t")


def test_symlink_to_user_writable_dir_rejected(tmp_path: Path) -> None:
    # tmp_path is writable by the current user: a planted target there could
    # be swapped after the check.
    target_dir = tmp_path / "s3cr3t-target"
    target_dir.mkdir()
    target_dir.chmod(0o755)
    target = _exe(target_dir / "real-openstack")
    venv = tmp_path / "bin"
    venv.mkdir()
    (venv / "openstack").symlink_to(target)
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(), venv_bin=str(venv))
    _assert_static(exc, str(tmp_path), "s3cr3t")


def test_dangling_symlink_rejected(tmp_path: Path) -> None:
    (tmp_path / "openstack").symlink_to(tmp_path / "nowhere")
    with pytest.raises(OscUnavailable):
        resolve_openstack(Config(), venv_bin=str(tmp_path))


# --------------------------------------------------------------------------
# Injected file system (symlink target directory rules)
# --------------------------------------------------------------------------

REG = stat.S_IFREG | 0o755
DIR = stat.S_IFDIR | 0o755
LNK = stat.S_IFLNK | 0o777


def _st(mode: int) -> os.stat_result:
    return os.stat_result((mode, 0, 0, 1, 0, 0, 0, 0, 0, 0))


def _fake(
    lmodes: Dict[str, int],
    modes: Dict[str, int],
    links: Optional[Dict[str, str]] = None,
    writable: frozenset = frozenset(),
    executable: frozenset = frozenset({"/usr/lib/osc/bin/openstack", "/venv/bin/openstack"}),
) -> Dict[str, Callable]:  # type: ignore[type-arg]
    def lstat_fn(path: str) -> os.stat_result:
        if path not in lmodes:
            raise FileNotFoundError(path)
        return _st(lmodes[path])

    def stat_fn(path: str) -> os.stat_result:
        if path not in modes:
            raise FileNotFoundError(path)
        return _st(modes[path])

    def access_fn(path: str, mode: int) -> bool:
        if mode == os.W_OK:
            return path in writable
        if mode == os.X_OK:
            return path in executable
        return False

    def realpath_fn(path: str) -> str:
        return (links or {}).get(path, path)

    return {
        "lstat_fn": lstat_fn,
        "stat_fn": stat_fn,
        "access_fn": access_fn,
        "realpath_fn": realpath_fn,
    }


def _symlink_fs(target_dir_mode: int, writable: frozenset = frozenset()) -> Dict[str, Callable]:  # type: ignore[type-arg]
    return _fake(
        lmodes={"/venv/bin/openstack": LNK},
        modes={
            "/venv/bin/openstack": REG,
            "/usr/lib/osc/bin/openstack": REG,
            "/usr/lib/osc/bin": target_dir_mode,
        },
        links={"/venv/bin/openstack": "/usr/lib/osc/bin/openstack"},
        writable=writable,
    )


@pytest.mark.parametrize("extra", [stat.S_IWOTH, stat.S_IWOTH | stat.S_ISVTX])
def test_configured_binary_in_other_writable_dir_rejected(extra: int) -> None:
    fs = _fake(
        lmodes={"/srv/osc/openstack": REG},
        modes={"/srv/osc/openstack": REG, "/srv/osc": DIR | extra},
        executable=frozenset({"/srv/osc/openstack"}),
    )
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(openstack_cli="/srv/osc/openstack"), **fs)
    _assert_static(exc, "/srv/osc")


def test_configured_binary_in_safe_dir_accepted() -> None:
    fs = _fake(
        lmodes={"/srv/osc/openstack": REG},
        modes={"/srv/osc/openstack": REG, "/srv/osc": DIR},
        executable=frozenset({"/srv/osc/openstack"}),
    )
    assert resolve_openstack(Config(openstack_cli="/srv/osc/openstack"), **fs) == (
        "/srv/osc/openstack"
    )


def test_default_venv_bin_dir_mode_not_checked() -> None:
    # Unchanged behaviour: a regular venv binary does not need a safe dir
    # (the dir is not even stat-ed, so an other-writable venv still works).
    fs = _fake(
        lmodes={"/venv/bin/openstack": REG},
        modes={"/venv/bin/openstack": REG, "/venv/bin": DIR | stat.S_IWOTH},
    )
    assert resolve_openstack(Config(), venv_bin="/venv/bin", **fs) == "/venv/bin/openstack"


def test_symlink_to_safe_dir_returns_resolved_target() -> None:
    result = resolve_openstack(Config(), venv_bin="/venv/bin", **_symlink_fs(DIR))
    assert result == "/usr/lib/osc/bin/openstack"


@pytest.mark.parametrize("extra", [stat.S_IWGRP, stat.S_IWOTH, stat.S_IWOTH | stat.S_ISVTX])
def test_symlink_to_group_or_other_writable_dir_rejected(extra: int) -> None:
    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(), venv_bin="/venv/bin", **_symlink_fs(DIR | extra))
    _assert_static(exc, "/usr/lib/osc", "/venv")


def test_symlink_to_dir_writable_by_current_user_rejected() -> None:
    fs = _symlink_fs(DIR, writable=frozenset({"/usr/lib/osc/bin"}))
    with pytest.raises(OscUnavailable):
        resolve_openstack(Config(), venv_bin="/venv/bin", **fs)


def test_symlink_resolving_to_relative_rejected() -> None:
    fs = _fake(
        lmodes={"/venv/bin/openstack": LNK},
        modes={"/venv/bin/openstack": REG},
        links={"/venv/bin/openstack": "rel/openstack"},
    )
    with pytest.raises(OscUnavailable):
        resolve_openstack(Config(), venv_bin="/venv/bin", **fs)


def test_regular_file_not_followed_by_realpath() -> None:
    fs = _fake(
        lmodes={"/venv/bin/openstack": REG},
        modes={"/venv/bin/openstack": REG},
        links={"/venv/bin/openstack": "/elsewhere/openstack"},
    )
    assert resolve_openstack(Config(), venv_bin="/venv/bin", **fs) == "/venv/bin/openstack"


def test_stat_error_becomes_static_error() -> None:
    def boom(path: str) -> os.stat_result:
        raise PermissionError(HIDDEN_DIR)

    with pytest.raises(OscUnavailable) as exc:
        resolve_openstack(Config(openstack_cli=HIDDEN_DIR + "/openstack"), lstat_fn=boom)
    _assert_static(exc, HIDDEN_DIR, "s3cr3t")
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__


def test_message_names_extra_and_config_key() -> None:
    assert str(OscUnavailable()) == (
        "openstack CLI not available: install the [osc] extra "
        "(pip install 'ostack-agent[osc]') or set openstack_cli in config.yaml"
    )


def test_resolve_does_not_use_path_lookup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import shutil

    def no_which(*_a: object, **_k: object) -> None:
        raise AssertionError("shutil.which must not be used")

    monkeypatch.setattr(shutil, "which", no_which)
    monkeypatch.setenv("PATH", str(tmp_path))
    _exe(tmp_path / "openstack")
    with pytest.raises(OscUnavailable):
        resolve_openstack(Config(), venv_bin=str(tmp_path / "empty"))


# --------------------------------------------------------------------------
# Static checks: imports, no subprocess
# --------------------------------------------------------------------------


def _imported_modules(path: Path) -> set:  # type: ignore[type-arg]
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


def test_osc_imports_no_agent_module() -> None:
    forbidden = (
        "agent_cli",
        "agent_app",
        "agent",
        "providers",
        "tui",
        "export",
        "launcher",
        # osc_inprocess imports osc; the reverse would be circular.
        "osc_inprocess",
    )
    for name in _imported_modules(PKG / "osc.py"):
        parts = name.lstrip(".").split(".")
        if parts[0] == "ostack_agent":
            parts = parts[1:]
        assert not parts or parts[0] not in forbidden, name


def _subprocess_import_functions(tree: ast.AST) -> list:  # type: ignore[type-arg]
    owners = []
    for func in ast.walk(tree):
        if isinstance(func, ast.FunctionDef):
            for node in ast.walk(func):
                if isinstance(node, ast.Import) and any(a.name == "subprocess" for a in node.names):
                    owners.append(func.name)
    return owners


def test_osc_uses_subprocess_only_in_default_runner_and_no_which() -> None:
    source = (PKG / "osc.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = _imported_modules(PKG / "osc.py")
    for bad in ("shutil", "pty", "multiprocessing"):
        assert not any(n.split(".")[0] == bad for n in names), bad
    # subprocess: imported once, locally, inside the default runner only.
    top_level = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
    for node in top_level:
        mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
        assert "subprocess" not in mods
    assert _subprocess_import_functions(tree) == ["run_subprocess"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr not in (
                "system",
                "popen",
                "Popen",
                "call",
                "check_output",
                "which",
                "execv",
                "execve",
                "spawnv",
                "fork",
            ), node.attr
        if isinstance(node, ast.Name):
            assert node.id != "which", node.id
        if isinstance(node, ast.keyword) and node.arg == "shell":
            assert isinstance(node.value, ast.Constant) and node.value.value is False


# --------------------------------------------------------------------------
# Packaging and docs
# --------------------------------------------------------------------------


def _extras() -> Dict[str, str]:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    section = text.split("[project.optional-dependencies]\n", 1)[1].split("\n[", 1)[0]
    extras = {}
    for block in section.split("\n]"):
        lines = [ln for ln in block.strip().splitlines() if not ln.startswith("#")]
        if lines and lines[0].endswith("= ["):
            extras[lines[0].split("=", 1)[0].strip()] = "\n".join(lines[1:])
    return extras


def test_pyproject_has_osc_and_tui_extras() -> None:
    extras = _extras()
    assert "osc" in extras and "tui" in extras
    assert '"python-openstackclient>=6.0"' in extras["osc"]
    assert "prompt_toolkit" in extras["tui"]
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    core = text[text.index("dependencies = [") :]
    core = core[: core.index("]")]
    assert "openstackclient" not in core


def test_readme_documents_osc_extra_and_openstack_cli() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "pip install 'ostack-agent[osc]'" in text
    assert "openstack_cli" in text
    assert "image list --private" in text


def test_example_config_has_commented_openstack_cli() -> None:
    text = (ROOT / "config.example.yaml").read_text(encoding="utf-8")
    assert "# openstack_cli: /" in text
    assert "\nopenstack_cli:" not in text
