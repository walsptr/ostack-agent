"""Tests for the bounded ``load_skill`` / ``read_reference`` tools.

Everything runs on a skills tree built under ``tmp_path`` (plus one test
that reads the real, shipped ``.claude/skills`` files); no network.
"""

import os
from pathlib import Path
from typing import Any

import pytest

from ostack_agent.agent import skills as skills_mod
from ostack_agent.agent.skills import (
    INVALID_ROOT,
    MAX_SKILL_FILE_BYTES,
    MAX_SKILL_OUTPUT_CHARS,
    REFERENCE_NOT_FOUND,
    REFUSED_NOT_REGULAR,
    REFUSED_NOT_UTF8,
    REFUSED_REFERENCE_PATH,
    REFUSED_SKILL_NAME,
    REFUSED_SYMLINK,
    REFUSED_TOO_LARGE,
    SKILL_NOT_FOUND,
    SkillLibrary,
)
from ostack_agent.agent.tools import TRUNCATED_MARKER, ToolResult

REPO = Path(__file__).resolve().parent.parent
SHIPPED = REPO / ".claude" / "skills"
FAKE_SECRET = "hunter2"  # noqa: S105  # fake value, must never appear in results
MARKER = "evil-marker-1234"

SKILL_TEXT = "# demo skill\nUse `ostack info server <id>`.\n"
REF_TEXT = "# rhosp reference\nLogs live in /var/log/containers.\n"


@pytest.fixture()
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "skills"
    (root / "demo" / "references").mkdir(parents=True)
    (root / "demo" / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")
    (root / "demo" / "references" / "rhosp.md").write_text(REF_TEXT, encoding="utf-8")
    (root / "demo" / "report-template.md").write_text("# template\n", encoding="utf-8")
    (root / "other").mkdir()
    (root / "other" / "SKILL.md").write_text("# other\n", encoding="utf-8")
    return root


def _refusal(code: int, message: str, tool: str) -> ToolResult:
    return ToolResult(exit_code=code, output=message.format(tool=tool))


def _no_echo(result: ToolResult, *inputs: str) -> None:
    for value in inputs:
        if value:
            assert value not in result.output


# --------------------------------------------------------------------------
# 1. SkillLibrary root and names()
# --------------------------------------------------------------------------


def test_root_is_resolved_and_absolute(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tree.parent)
    lib = SkillLibrary("skills")
    assert lib.root == tree.resolve()
    assert lib.root.is_absolute()
    assert SkillLibrary(tree).root == tree.resolve()


def test_bad_root_is_static_value_error(tmp_path: Path) -> None:
    missing = tmp_path / MARKER
    a_file = tmp_path / "file.md"
    a_file.write_text("x", encoding="utf-8")
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    for bad in (missing, a_file, link):
        with pytest.raises(ValueError) as info:
            SkillLibrary(bad)
        assert str(info.value) == INVALID_ROOT
        assert MARKER not in str(info.value) and str(tmp_path) not in str(info.value)


def test_root_type_checked() -> None:
    with pytest.raises(TypeError):
        SkillLibrary(42)  # type: ignore[arg-type]


def test_names_lists_only_safe_skill_directories(tree: Path, tmp_path: Path) -> None:
    (tree / "no-skill-file").mkdir()
    (tree / "Bad_Name").mkdir()
    (tree / "Bad_Name" / "SKILL.md").write_text("x", encoding="utf-8")
    (tree / "dir-as-skill" / "SKILL.md").mkdir(parents=True)
    (tree / "loose.md").write_text("x", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text("x", encoding="utf-8")
    (tree / "linked-dir").symlink_to(outside, target_is_directory=True)
    (tree / "linked-file").mkdir()
    (tree / "linked-file" / "SKILL.md").symlink_to(outside / "SKILL.md")
    assert SkillLibrary(tree).names() == ("demo", "other")


def test_shipped_skill_names() -> None:
    assert SkillLibrary(SHIPPED).names() == (
        "check-control-plane",
        "openstack-info",
        "openstack-rca",
        "trace-request-id",
    )


# --------------------------------------------------------------------------
# 2. load_skill
# --------------------------------------------------------------------------


def test_load_skill_returns_content(tree: Path) -> None:
    assert SkillLibrary(tree).load_skill("demo") == ToolResult(exit_code=0, output=SKILL_TEXT)


@pytest.mark.parametrize(
    "name",
    [
        "../x",
        "a/b",
        ".",
        "..",
        "A",
        "",
        "demo\x00",
        "démo",
        "demа",  # Cyrillic a
        "demo\n",
        "-demo",
        "a" * 65,
        "/etc",
        None,
        1,
        b"demo",
        ["demo"],
    ],
)
def test_load_skill_bad_name_is_usage_error(tree: Path, name: Any) -> None:
    result = SkillLibrary(tree).load_skill(name)
    assert result == ToolResult(exit_code=2, output=REFUSED_SKILL_NAME)
    if isinstance(name, str):
        _no_echo(result, name)


def test_load_skill_name_must_be_exact_str(tree: Path) -> None:
    class Sub(str):
        pass

    assert SkillLibrary(tree).load_skill(Sub("demo")).exit_code == 2


def test_load_skill_name_length_boundary(tree: Path) -> None:
    lib = SkillLibrary(tree)
    assert lib.load_skill("a" * 64) == ToolResult(exit_code=1, output=SKILL_NOT_FOUND)


def test_load_skill_missing_is_static_not_found(tree: Path) -> None:
    result = SkillLibrary(tree).load_skill(MARKER)
    assert result == ToolResult(exit_code=1, output=SKILL_NOT_FOUND)
    _no_echo(result, MARKER, str(tree))


def test_load_skill_directory_without_skill_file(tree: Path) -> None:
    (tree / "empty").mkdir()
    assert SkillLibrary(tree).load_skill("empty") == ToolResult(1, SKILL_NOT_FOUND)


def test_load_skill_on_a_file_instead_of_directory(tree: Path) -> None:
    (tree / "plain").write_text("x", encoding="utf-8")
    assert SkillLibrary(tree).load_skill("plain") == ToolResult(1, SKILL_NOT_FOUND)


# --------------------------------------------------------------------------
# 3. read_reference
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,expected",
    [
        ("demo/references/rhosp.md", REF_TEXT),
        ("demo/report-template.md", "# template\n"),
        ("demo/SKILL.md", SKILL_TEXT),
    ],
)
def test_read_reference_returns_content(tree: Path, path: str, expected: str) -> None:
    assert SkillLibrary(tree).read_reference(path) == ToolResult(exit_code=0, output=expected)


@pytest.mark.parametrize(
    "path",
    [
        "../secret.md",
        "demo/../other/SKILL.md",
        "./demo/SKILL.md",
        "/etc/passwd.md",
        "demo//SKILL.md",
        "demo/SKILL.md/",
        "demo\\SKILL.md",
        "demo/SKILL.txt",
        "demo/SKILL",
        "demo/.hidden.md",
        "demo/references/rhosp.md\x00",
        "demo/réf.md",
        "demo/a b.md",
        "demo/\nx.md",
        "a/b/c/d/e.md",
        "a" * 101 + ".md",
        "/".join(["a" * 99 + ".md"] * 3),  # 3 parts, but > 256 characters
        "",
        "~/x.md",
        None,
        5,
        ["demo", "SKILL.md"],
        b"demo/SKILL.md",
    ],
)
def test_read_reference_bad_path_is_usage_error(tree: Path, path: Any) -> None:
    result = SkillLibrary(tree).read_reference(path)
    assert result == ToolResult(exit_code=2, output=REFUSED_REFERENCE_PATH)
    if isinstance(path, str):
        _no_echo(result, path)


def test_read_reference_limits_accepted(tree: Path) -> None:
    deep = tree / "a" / "b" / "c"
    deep.mkdir(parents=True)
    (deep / "d.md").write_text("deep\n", encoding="utf-8")
    long_name = "x" * 97 + ".md"  # 100 characters
    (tree / long_name).write_text("long\n", encoding="utf-8")
    lib = SkillLibrary(tree)
    assert lib.read_reference("a/b/c/d.md") == ToolResult(0, "deep\n")
    assert lib.read_reference(long_name) == ToolResult(0, "long\n")


def test_read_reference_missing_is_static(tree: Path) -> None:
    lib = SkillLibrary(tree)
    for path in (f"demo/{MARKER}.md", f"{MARKER}/x.md", "demo/SKILL.md/x.md"):
        result = lib.read_reference(path)
        assert result == ToolResult(exit_code=1, output=REFERENCE_NOT_FOUND)
        _no_echo(result, MARKER, str(tree))


def test_read_reference_directory_is_not_regular(tree: Path) -> None:
    (tree / "demo" / "dir.md").mkdir()
    result = SkillLibrary(tree).read_reference("demo/dir.md")
    assert result == _refusal(1, REFUSED_NOT_REGULAR, "read_reference")


# --------------------------------------------------------------------------
# 4. symlinks, FIFOs, containment
# --------------------------------------------------------------------------


@pytest.fixture()
def outside(tmp_path: Path) -> Path:
    out = tmp_path / "outside"
    out.mkdir()
    (out / "SKILL.md").write_text(f"password={FAKE_SECRET}\n", encoding="utf-8")
    (out / "secret.md").write_text(f"password={FAKE_SECRET}\n", encoding="utf-8")
    return out


def _assert_symlink_refused(result: ToolResult, tool: str) -> None:
    assert result == _refusal(1, REFUSED_SYMLINK, tool)
    assert FAKE_SECRET not in result.output


def test_symlinked_file_outside_root(tree: Path, outside: Path) -> None:
    (tree / "demo" / "leak.md").symlink_to(outside / "secret.md")
    (tree / "evil").mkdir()
    (tree / "evil" / "SKILL.md").symlink_to(outside / "SKILL.md")
    lib = SkillLibrary(tree)
    _assert_symlink_refused(lib.read_reference("demo/leak.md"), "read_reference")
    _assert_symlink_refused(lib.load_skill("evil"), "load_skill")


def test_symlinked_directory_outside_root(tree: Path, outside: Path) -> None:
    (tree / "evil").symlink_to(outside, target_is_directory=True)
    (tree / "demo" / "refs").symlink_to(outside, target_is_directory=True)
    lib = SkillLibrary(tree)
    _assert_symlink_refused(lib.load_skill("evil"), "load_skill")
    _assert_symlink_refused(lib.read_reference("evil/secret.md"), "read_reference")
    _assert_symlink_refused(lib.read_reference("demo/refs/secret.md"), "read_reference")


def test_symlink_inside_root_is_refused_too(tree: Path) -> None:
    (tree / "alias").symlink_to(tree / "demo", target_is_directory=True)
    (tree / "demo" / "copy.md").symlink_to(tree / "demo" / "report-template.md")
    lib = SkillLibrary(tree)
    _assert_symlink_refused(lib.load_skill("alias"), "load_skill")
    _assert_symlink_refused(lib.read_reference("alias/SKILL.md"), "read_reference")
    _assert_symlink_refused(lib.read_reference("demo/copy.md"), "read_reference")


def test_dangling_symlink_is_refused(tree: Path) -> None:
    (tree / "demo" / "gone.md").symlink_to(tree / "nowhere.md")
    result = SkillLibrary(tree).read_reference("demo/gone.md")
    _assert_symlink_refused(result, "read_reference")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs mkfifo")
def test_fifo_is_never_opened(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os.mkfifo(tree / "demo" / "pipe.md")
    (tree / "fifo-skill").mkdir()
    os.mkfifo(tree / "fifo-skill" / "SKILL.md")
    opened = []
    real_open = Path.open

    def spy(self: Path, *args: Any, **kwargs: Any) -> Any:
        opened.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    lib = SkillLibrary(tree)
    assert lib.read_reference("demo/pipe.md") == _refusal(1, REFUSED_NOT_REGULAR, "read_reference")
    assert lib.load_skill("fifo-skill") == _refusal(1, REFUSED_NOT_REGULAR, "load_skill")
    assert opened == []
    assert "fifo-skill" not in lib.names()


def test_resolved_path_must_stay_inside_root(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Defense in depth: if resolution ever leaves the root, the file is refused.
    outside = tree.parent / "elsewhere.md"
    outside.write_text(f"password={FAKE_SECRET}\n", encoding="utf-8")
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: outside)
    lib = object.__new__(SkillLibrary)
    lib._root = tree  # type: ignore[attr-defined]
    result = lib.read_reference("demo/references/rhosp.md")
    assert result.exit_code == 1
    assert "outside the skills directory" in result.output
    assert FAKE_SECRET not in result.output


# --------------------------------------------------------------------------
# 5. size, encoding, redaction, output cap
# --------------------------------------------------------------------------


def test_file_at_limit_is_read_and_one_byte_more_is_refused(tree: Path) -> None:
    (tree / "demo" / "big.md").write_bytes(b"a" * MAX_SKILL_FILE_BYTES)
    (tree / "demo" / "huge.md").write_bytes(b"a" * (MAX_SKILL_FILE_BYTES + 1))
    lib = SkillLibrary(tree)
    ok = lib.read_reference("demo/big.md")
    assert ok.exit_code == 0
    assert ok.output.endswith(TRUNCATED_MARKER)  # 64 KiB > 32000 characters
    assert len(ok.output) == MAX_SKILL_OUTPUT_CHARS
    assert lib.read_reference("demo/huge.md") == _refusal(1, REFUSED_TOO_LARGE, "read_reference")


def test_read_is_bounded_even_if_size_check_is_bypassed(
    tree: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A file that grows after lstat is still read with read(limit + 1).
    (tree / "demo" / "huge.md").write_bytes(b"a" * (MAX_SKILL_FILE_BYTES * 2))
    sizes = []

    class FakeStat:
        st_size = 0

    real_lstat = Path.lstat

    def lstat(self: Path) -> Any:
        if self.name == "huge.md":
            sizes.append(self)
            return FakeStat()
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", lstat)
    result = SkillLibrary(tree).read_reference("demo/huge.md")
    assert sizes
    assert result == _refusal(1, REFUSED_TOO_LARGE, "read_reference")


def test_non_utf8_is_refused(tree: Path) -> None:
    (tree / "demo" / "bin.md").write_bytes(b"ok \xff\xfe bad")
    result = SkillLibrary(tree).read_reference("demo/bin.md")
    assert result == _refusal(1, REFUSED_NOT_UTF8, "read_reference")


def test_skill_content_is_redacted(tree: Path) -> None:
    (tree / "leaky").mkdir()
    (tree / "leaky" / "SKILL.md").write_text(f"# leaky\npassword={FAKE_SECRET}\n", encoding="utf-8")
    (tree / "demo" / "leak.md").write_text(
        f"transport_url = rabbit://guest:{FAKE_SECRET}@ctl:5672/\n", encoding="utf-8"
    )
    lib = SkillLibrary(tree)
    for result in (lib.load_skill("leaky"), lib.read_reference("demo/leak.md")):
        assert result.exit_code == 0
        assert FAKE_SECRET not in result.output


def test_output_cap_keeps_short_text() -> None:
    text = "x" * MAX_SKILL_OUTPUT_CHARS
    assert skills_mod.cap_skill_output(text) == text
    capped = skills_mod.cap_skill_output(text + "y")
    assert len(capped) == MAX_SKILL_OUTPUT_CHARS
    assert capped.endswith("\n" + TRUNCATED_MARKER)


def test_read_error_is_static(tree: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: Path, *args: Any, **kwargs: Any) -> Any:
        raise PermissionError(f"denied {self} {MARKER}")

    monkeypatch.setattr(Path, "open", boom)
    result = SkillLibrary(tree).load_skill("demo")
    assert result == ToolResult(1, "load_skill tool: cannot read the file")
    _no_echo(result, MARKER, str(tree))


# --------------------------------------------------------------------------
# 6. every shipped skill file is readable in full
# --------------------------------------------------------------------------


def test_every_shipped_markdown_file_is_readable() -> None:
    lib = SkillLibrary(SHIPPED)
    files = sorted(SHIPPED.rglob("*.md"))
    assert files
    for path in files:
        rel = path.relative_to(SHIPPED).as_posix()
        if path.name == "SKILL.md" and rel.count("/") == 1:
            result = lib.load_skill(path.parent.name)
        else:
            result = lib.read_reference(rel)
        assert result.exit_code == 0, rel
        assert TRUNCATED_MARKER not in result.output, rel
        assert result.output.strip(), rel
