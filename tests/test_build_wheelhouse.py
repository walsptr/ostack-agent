"""Tests for ``runtime/build-wheelhouse.sh`` (offline dependency bundle).

No network: a probe copy of the script lives in ``tmp_path/runtime`` (so its
repository is ``tmp_path``, with a small ``pyproject.toml``, ``README.md``
and ``src/``) and only its ``SYSTEM_PYTHON`` and ``STAGING_PARENT``
constants are replaced: the first by a fake interpreter script that records
its argv, writes build metadata into the project directory it was given
(as pip does) and writes the wheel files named in ``FAKE_WHEELS`` into the
``--dest`` directory; the second by a directory next to (not inside)
``tmp_path``. The real script has no option or variable that selects the
interpreter or the staging parent. The
root refusal uses a fake ``id`` function in the probe; usage errors and
``--help`` run the real script, which stops before any change.
"""

import hashlib
import os
import re
import shutil
import stat
import subprocess  # nosec B404 - test runs a local script with fixed argv
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "runtime" / "build-wheelhouse.sh"
BASH = shutil.which("bash") or "/bin/bash"
PYTHON_LINE = "readonly SYSTEM_PYTHON=/usr/bin/python3\n"
STAGING_LINE = "readonly STAGING_PARENT=/tmp\n"
MARKER = "m4rker-value"

CORE_WHEELS = [
    "PyYAML-6.0.1-cp39-cp39-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
    "openstacksdk-3.0.0-py3-none-any.whl",
    "setuptools-70.0.0-py3-none-any.whl",
    "typer-0.12.3-py3-none-any.whl",
    "wheel-0.43.0-py3-none-any.whl",
]
EXTRA_WHEELS = ["prompt_toolkit-3.0.47-py3-none-any.whl", "keystoneauth1-5.6.0-py3-none-any.whl"]

FAKE_PYTHON = r"""#!/bin/bash
printf '%s\037' "$@" >>"$FAKE_LOG"
printf '\n' >>"$FAKE_LOG"
dest=
proj=
while [ "$#" -gt 0 ]; do
    if [ "$1" = --dest ]; then dest=$2; fi
    case "$1" in *'[osc,tui]') proj=${1%\[osc,tui\]} ;; esac
    shift
done
{
    stat -c '%a' -- "$proj"
    (cd -- "$proj" && find . -mindepth 1 | LC_ALL=C sort)
} >"$FAKE_LOG.stage"
mkdir -p -- "$proj/src/ostack_agent.egg-info" "$proj/build"
echo "PKG-INFO" >"$proj/src/ostack_agent.egg-info/PKG-INFO"
if [ -n "${FAKE_LOCK:-}" ]; then
    mkdir -- "$proj/locked"
    echo x >"$proj/locked/file"
    chmod 0500 -- "$proj/locked"
fi
echo "fake pip output"
for w in $FAKE_WHEELS; do
    printf 'wheel %s\n' "$w" >"$dest/$w"
done
exit "${FAKE_PIP_RC:-0}"
"""

FAKE_ID = """
id() {
    [ "$*" = -u ] || return 1
    printf '%s\\n' "$FAKE_EUID"
}
"""


def _code_lines():
    lines = []
    for raw in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(re.sub(r"\s+#\s.*$", "", line))
    return lines


CODE = _code_lines()


def _staging_parent(tmp_path):
    return tmp_path.parent / f"{tmp_path.name}-staging"


def _probe(tmp_path, fake_id=False, staging_parent=None):
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count(PYTHON_LINE) == 1
    assert text.count(STAGING_LINE) == 1
    if staging_parent is None:
        staging_parent = _staging_parent(tmp_path)
    staging_parent.mkdir(exist_ok=True)
    text = text.replace(STAGING_LINE, f"readonly STAGING_PARENT={staging_parent}\n")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'probe'\n", encoding="utf-8")
    (tmp_path / "README.md").write_text("probe\n", encoding="utf-8")
    (tmp_path / "src" / "ostack_agent").mkdir(parents=True)
    (tmp_path / "src" / "ostack_agent" / "__init__.py").write_text("", encoding="utf-8")
    fake = tmp_path / "fakebin" / "python"
    fake.parent.mkdir()
    fake.write_text(FAKE_PYTHON, encoding="utf-8")
    fake.chmod(0o755)
    new = f"readonly SYSTEM_PYTHON={fake}\n"
    if fake_id:
        new += FAKE_ID
    text = text.replace(PYTHON_LINE, new)
    probe = tmp_path / "runtime" / "build-wheelhouse.sh"
    probe.parent.mkdir()
    probe.write_text(text, encoding="utf-8")
    return probe


def _run(tmp_path, args=(), wheels=None, rc=0, euid=None, script=None, cwd=None, lock=False):
    if script is None:
        script = _probe(tmp_path, fake_id=euid is not None)
    log = tmp_path / "pip.log"
    env = {
        "FAKE_LOCK": "1" if lock else "",
        "PATH": "/usr/bin:/bin",
        "FAKE_LOG": str(log),
        "FAKE_WHEELS": " ".join(CORE_WHEELS + EXTRA_WHEELS if wheels is None else wheels),
        "FAKE_PIP_RC": str(rc),
        "FAKE_EUID": str(euid if euid is not None else 1000),
    }
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(script), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
        cwd=str(cwd or tmp_path),
    )
    calls = []
    if log.exists():
        for line in log.read_text(encoding="utf-8").splitlines():
            calls.append(line.split("\037")[:-1])
    return result, calls


def _expected_argv(project, dest):
    return [
        "-m",
        "pip",
        "download",
        "--disable-pip-version-check",
        "--no-input",
        "--only-binary=:all:",
        "--implementation",
        "cp",
        "--python-version",
        "3.9",
        "--abi",
        "cp39",
        "--platform",
        "manylinux_2_34_x86_64",
        "--platform",
        "manylinux_2_28_x86_64",
        "--platform",
        "manylinux_2_24_x86_64",
        "--platform",
        "manylinux_2_17_x86_64",
        "--platform",
        "manylinux2014_x86_64",
        "--dest",
        str(dest),
        "--",
        f"{project}[osc,tui]",
        "setuptools>=61",
        "wheel",
    ]


# 1. static checks


def test_shellcheck_clean():
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        venv = ROOT / ".venv" / "bin" / "shellcheck"
        shellcheck = str(venv) if venv.exists() else None
    if shellcheck is None:
        pytest.skip("shellcheck not installed")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [shellcheck, "-s", "bash", str(SCRIPT)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_executable_strict_mode_path_locale():
    assert SCRIPT.stat().st_mode & stat.S_IXUSR
    assert SCRIPT.read_text(encoding="utf-8").splitlines()[0] == "#!/bin/bash"
    assert "set -euo pipefail" in CODE
    assert "export PATH=/usr/bin:/bin" in CODE
    assert "export LC_ALL=C" in CODE
    assert "umask 022" in CODE


def test_no_eval_shell_or_interpreter_override():
    text = "\n".join(CODE)
    for bad in ("eval ", "sh -c", "bash -c", "$PIP", "${PIP", "PYTHON=${", "dev]"):
        assert bad not in text, bad
    assert "dev" not in re.findall(r"\[([a-z,]+)\]", text)
    assert '"${STAGING}[osc,tui]"' in text
    assert '"${REPO}[' not in text
    assert "TMPDIR" not in text


# 2. usage errors, help, root


@pytest.mark.parametrize(
    "args",
    [
        ["--bogus"],
        [MARKER],
        ["--output"],
        ["--output", ""],
        ["--output", f"out-{MARKER}-a", "--output", f"out-{MARKER}-b"],
        ["--help", MARKER],
        [f"--output={MARKER}"],
    ],
)
def test_usage_errors_exit_2_without_echo(tmp_path, args):
    result, calls = _run(tmp_path, args=args)
    assert result.returncode == 2
    assert MARKER not in result.stdout + result.stderr
    assert result.stderr.startswith("build-wheelhouse: ")
    assert calls == []
    assert not (tmp_path / "wheelhouse").exists()


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help(tmp_path, flag):
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(SCRIPT), flag],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        cwd=str(tmp_path),
    )
    assert result.returncode == 0
    assert result.stdout.startswith("usage: build-wheelhouse.sh [--output DIR] [-h|--help]")


def test_root_refused(tmp_path):
    result, calls = _run(tmp_path, euid=0)
    assert result.returncode == 1
    assert "must not be run as root" in result.stderr
    assert calls == []
    assert not (tmp_path / "wheelhouse").exists()


# 3. success


def test_success_default_output_in_repo(tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    result, calls = _run(tmp_path, cwd=other)
    out = tmp_path / "wheelhouse"
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1
    project = Path(calls[0][-3][: -len("[osc,tui]")])
    assert calls == [_expected_argv(project, out)]
    assert project.parent == _staging_parent(tmp_path)
    assert project.name.startswith("build-wheelhouse.")
    assert not (other / "wheelhouse").exists()
    assert stat.S_IMODE(out.stat().st_mode) == 0o755
    assert "fake pip output" in result.stdout
    assert f"wheelhouse: 7 wheels and SHA256SUMS in {out}" in result.stdout
    names = sorted(CORE_WHEELS + EXTRA_WHEELS)
    expected = "".join(
        f"{hashlib.sha256((out / n).read_bytes()).hexdigest()}  {n}\n" for n in names
    )
    assert (out / "SHA256SUMS").read_text(encoding="utf-8") == expected


def test_sha256sums_only_wheels(tmp_path):
    wheels = CORE_WHEELS + ["notes.txt", "foo-1.0.tar.gz"]
    result, _ = _run(tmp_path, wheels=wheels)
    assert result.returncode == 0, result.stderr
    sums = (tmp_path / "wheelhouse" / "SHA256SUMS").read_text(encoding="utf-8")
    listed = [line.split("  ", 1)[1] for line in sums.splitlines()]
    assert listed == sorted(CORE_WHEELS)
    assert "wheelhouse: 5 wheels" in result.stdout


def test_output_option_relative_and_absolute(tmp_path):
    probe = _probe(tmp_path)
    result, calls = _run(tmp_path, args=["--output", "bundle"], script=probe)
    assert result.returncode == 0, result.stderr
    assert calls[0][calls[0].index("--dest") + 1] == str(tmp_path / "bundle")
    (tmp_path / "pip.log").unlink()
    absolute = tmp_path / "abs-bundle"
    result, calls = _run(tmp_path, args=["--output", str(absolute)], script=probe)
    assert result.returncode == 0, result.stderr
    assert calls[0][calls[0].index("--dest") + 1] == str(absolute)
    assert (absolute / "SHA256SUMS").is_file()


def test_prefers_repo_venv_python(tmp_path):
    probe = _probe(tmp_path)
    venv = tmp_path / ".venv" / "bin" / "python"
    venv.parent.mkdir(parents=True)
    venv.write_text(FAKE_PYTHON.replace('"$FAKE_LOG"', '"$FAKE_LOG.venv"'), encoding="utf-8")
    venv.chmod(0o755)
    result, calls = _run(tmp_path, script=probe)
    assert result.returncode == 0, result.stderr
    assert calls == []
    assert (tmp_path / "pip.log.venv").is_file()


# 4. existing output, failures


@pytest.mark.parametrize("kind", ["dir", "empty_dir", "file", "symlink", "dangling"])
def test_existing_output_refused_unchanged(tmp_path, kind):
    probe = _probe(tmp_path)
    out = tmp_path / "wheelhouse"
    target = tmp_path / "target"
    target.mkdir()
    (target / "old.whl").write_text("old")
    if kind == "dir":
        out.mkdir()
        (out / "old.whl").write_text("old")
    elif kind == "empty_dir":
        out.mkdir()
    elif kind == "file":
        out.write_text("x")
    elif kind == "symlink":
        out.symlink_to(target)
    else:
        out.symlink_to(tmp_path / "missing")
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    result, calls = _run(tmp_path, script=probe)
    assert result.returncode == 1
    assert "already exists" in result.stderr
    assert calls == []
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before
    assert (target / "old.whl").read_text() == "old"
    assert out.is_symlink() == (kind in ("symlink", "dangling"))


def test_missing_parent_fails(tmp_path):
    result, calls = _run(tmp_path, args=["--output", str(tmp_path / "no" / "such")])
    assert result.returncode == 1
    assert "cannot create the output directory" in result.stderr
    assert calls == []


def test_pip_failure_removes_created_dir_only(tmp_path):
    keep = tmp_path / "keep"
    keep.mkdir()
    result, calls = _run(tmp_path, rc=1)
    assert result.returncode == 1
    assert len(calls) == 1
    assert "fake pip output" in result.stdout
    assert "pip download failed" in result.stderr
    assert not (tmp_path / "wheelhouse").exists()
    assert keep.is_dir()
    assert (tmp_path / "runtime" / "build-wheelhouse.sh").is_file()


def test_no_wheels_fails(tmp_path):
    result, _ = _run(tmp_path, wheels=[])
    assert result.returncode == 1
    assert "no wheel" in result.stderr
    assert not (tmp_path / "wheelhouse").exists()


@pytest.mark.parametrize("missing", ["openstacksdk", "PyYAML", "typer", "setuptools", "wheel"])
def test_missing_core_wheel_fails(tmp_path, missing):
    wheels = [w for w in CORE_WHEELS if not w.startswith(missing + "-")] + EXTRA_WHEELS
    assert len(wheels) == len(CORE_WHEELS) + len(EXTRA_WHEELS) - 1
    result, _ = _run(tmp_path, wheels=wheels)
    assert result.returncode == 1
    assert f"lacks a required wheel ({missing.lower()})" in result.stderr
    assert not (tmp_path / "wheelhouse").exists()


def test_pyyaml_match_is_case_insensitive(tmp_path):
    wheels = [w.replace("PyYAML", "pyyaml") for w in CORE_WHEELS]
    result, _ = _run(tmp_path, wheels=wheels)
    assert result.returncode == 0, result.stderr


def test_similar_names_do_not_count(tmp_path):
    wheels = [w for w in CORE_WHEELS if not w.startswith("wheel-")]
    wheels.append("wheelhouse_tool-1.0-py3-none-any.whl")
    result, _ = _run(tmp_path, wheels=wheels)
    assert result.returncode == 1
    assert "(wheel)" in result.stderr


# 5. Makefile, .gitignore, README, CHANGELOG


def test_makefile_target():
    text = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^\.PHONY:.*\bwheelhouse\b", text, re.M)
    assert re.search(r"^wheelhouse:\n\truntime/build-wheelhouse\.sh\n", text, re.M)
    assert re.search(r"^check: test lint format-check bandit$", text, re.M)


def test_make_dry_run():
    make = shutil.which("make")
    if make is None:
        pytest.skip("make not installed")
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [make, "-n", "-s", "-C", str(ROOT), "wheelhouse"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == ["runtime/build-wheelhouse.sh"]


def test_gitignore():
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/wheelhouse/" in lines


def _readme_section():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    start = text.index("#### Offline bundle: `make wheelhouse`")
    end = text.index("\n#", start + 1)
    return text[start:end]


def test_readme_offline_bundle_section():
    section = _readme_section()
    for needle in (
        "make wheelhouse",
        "runtime/build-wheelhouse.sh",
        "--output DIR",
        "CPython 3.9",
        "x86_64",
        "manylinux",
        "--only-binary=:all:",
        "SHA256SUMS",
        "sha256sum -c SHA256SUMS",
        "setuptools",
        "osc",
        "tui",
        "root",
        "never overwritten or merged",
        "--wheelhouse",
        "scp -r wheelhouse admin@director:ostack-agent-wheelhouse\n",
        "must not exist yet",
    ):
        assert needle in section, needle


def test_changelog_mentions_wheelhouse():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = text[text.index("## [Unreleased]") : text.index("## [0.1.0]")]
    assert "make wheelhouse" in unreleased
    assert "runtime/build-wheelhouse.sh" in unreleased


# 6. staging copy of the project (no build metadata in the checkout)


def _stage_record(tmp_path):
    lines = (tmp_path / "pip.log.stage").read_text(encoding="utf-8").splitlines()
    return lines[0], lines[1:]


def _project_arg(calls):
    assert len(calls) == 1
    arg = calls[0][-3]
    assert arg.endswith("[osc,tui]")
    return Path(arg[: -len("[osc,tui]")])


def _egg_infos(root):
    return sorted(str(p) for p in Path(root).rglob("*.egg-info"))


def test_staging_copy_outside_repo_holds_only_project_files(tmp_path):
    (tmp_path / "notes.txt").write_text("not copied", encoding="utf-8")
    result, calls = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    project = _project_arg(calls)
    assert tmp_path not in project.parents
    assert project.parent == _staging_parent(tmp_path)
    mode, entries = _stage_record(tmp_path)
    assert mode == "700"
    assert entries == [
        "./README.md",
        "./pyproject.toml",
        "./src",
        "./src/ostack_agent",
        "./src/ostack_agent/__init__.py",
    ]
    assert not project.exists()
    assert list(_staging_parent(tmp_path).iterdir()) == []


@pytest.mark.parametrize("rc", [0, 1])
def test_build_metadata_never_written_to_checkout(tmp_path, rc):
    result, calls = _run(tmp_path, rc=rc)
    assert result.returncode == rc, result.stderr
    assert len(calls) == 1
    assert _egg_infos(tmp_path) == []
    assert not (tmp_path / "build").exists()
    assert not (tmp_path / "src" / "build").exists()
    assert list(_staging_parent(tmp_path).iterdir()) == []


def test_staging_removed_when_core_wheel_missing(tmp_path):
    wheels = [w for w in CORE_WHEELS if not w.startswith("typer-")]
    result, calls = _run(tmp_path, wheels=wheels)
    assert result.returncode == 1
    assert len(calls) == 1
    assert not _project_arg(calls).exists()
    assert list(_staging_parent(tmp_path).iterdir()) == []
    assert _egg_infos(tmp_path) == []


@pytest.mark.parametrize("args", [["--help"], ["--bogus"], ["--output"]])
def test_help_and_usage_create_no_staging(tmp_path, args):
    result, calls = _run(tmp_path, args=args)
    assert result.returncode in (0, 2)
    assert calls == []
    assert list(_staging_parent(tmp_path).iterdir()) == []


def test_root_and_existing_output_create_no_staging(tmp_path):
    result, calls = _run(tmp_path, euid=0)
    assert result.returncode == 1
    (tmp_path / "wheelhouse").mkdir()
    probe = tmp_path / "runtime" / "build-wheelhouse.sh"
    result, calls = _run(tmp_path, script=probe)
    assert result.returncode == 1
    assert calls == []
    assert list(_staging_parent(tmp_path).iterdir()) == []


def test_staging_inside_repo_refused(tmp_path):
    inside = tmp_path / "inside"
    probe = _probe(tmp_path, staging_parent=inside)
    result, calls = _run(tmp_path, script=probe)
    assert result.returncode == 1
    assert "staging directory is inside the repository" in result.stderr
    assert calls == []
    assert list(inside.iterdir()) == []
    assert not (tmp_path / "wheelhouse").exists()


def test_missing_project_file_fails_and_cleans_up(tmp_path):
    probe = _probe(tmp_path)
    (tmp_path / "README.md").unlink()
    result, calls = _run(tmp_path, script=probe)
    assert result.returncode == 1
    assert "cannot copy the project to the staging directory" in result.stderr
    assert calls == []
    assert list(_staging_parent(tmp_path).iterdir()) == []
    assert not (tmp_path / "wheelhouse").exists()


def test_staging_removal_failure_warns_exit_unchanged(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root can remove a read-only directory")
    result, calls = _run(tmp_path, lock=True)
    project = _project_arg(calls)
    try:
        assert result.returncode == 0, result.stderr
        warning = (
            "build-wheelhouse: cannot remove the temporary copy of the project; "
            "remove it manually\n"
        )
        assert result.stderr.endswith(warning)
        assert result.stderr.count("build-wheelhouse:") == 1
        assert (tmp_path / "wheelhouse" / "SHA256SUMS").is_file()
        assert _egg_infos(tmp_path) == []
    finally:
        if (project / "locked").exists():
            (project / "locked").chmod(0o700)
        shutil.rmtree(project, ignore_errors=True)


def test_staging_removed_on_signal(tmp_path):
    probe = _probe(tmp_path)
    fake = tmp_path / "fakebin" / "python"
    fake.write_text(
        FAKE_PYTHON.replace(
            'echo "fake pip output"\n',
            'echo "fake pip output"\nkill -TERM "$PPID"\nexit 0\n',
        ),
        encoding="utf-8",
    )
    result, calls = _run(tmp_path, script=probe)
    assert result.returncode != 0
    assert len(calls) == 1
    assert list(_staging_parent(tmp_path).iterdir()) == []
    assert not (tmp_path / "wheelhouse").exists()
    assert _egg_infos(tmp_path) == []


def test_staging_symlink_never_followed_by_cleanup():
    lines = [line for line in CODE if "rm -rf" in line]
    assert lines == ['rm -rf -- "$STAGING" ||', 'rm -rf -- "$OUTPUT" ||']
    joined = "\n".join(CODE)
    assert '[ "$STAGED" = 1 ] && [ -d "$STAGING" ] && [ ! -L "$STAGING" ]' in joined
    assert 'STAGING=$(mktemp -d -- "$STAGING_PARENT/build-wheelhouse.XXXXXXXXXX"' in joined
