"""Tests for the build commit step of ``runtime/setup-runtime-user.sh``.

The commit of the checkout is read from ``.git`` by reading files only (git
is never run) and written as the agent to ``src/ostack_agent/BUILD_COMMIT``
of a new deploy copy before pip. ``resolve_build_commit`` runs from a probe
made of the script's own definitions (everything before the main program)
against fake ``.git`` trees under tmp_path; the whole script runs through
the fake-runner harness of ``test_runtime_setup_upgrade`` (no root, no real
user, no network). All hashes are made up.
"""

import os
import re
import shutil
import subprocess  # nosec B404 - test runs a local script with fixed argv
import time
from pathlib import Path

import pytest

from ostack_agent import version
from tests.test_runtime_setup_upgrade import (
    PARSE_LINE,
    SCRIPT,
    _agent,
    _home,
    _leftovers,
    _pip,
    _run,
)

BASH = shutil.which("bash") or "/bin/bash"
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)
HASH = "0123456789abcdef0123456789abcdef01234567"
OTHER = "89abcdef0123456789abcdef0123456789abcdef"
STALE = "fedcba9876543210fedcba9876543210fedcba98"
UNKNOWN_LINE = (
    "build commit: unknown (no usable git metadata); --version shows the package version only"
)
# Any git call of the script is visible on stderr (and in the call log).
GIT_FAKE = 'git() { printf "git called\\n" >&2; return 1; }\n'


def _code_lines():
    lines = []
    for raw in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        lines.append(re.sub(r"\s+#\s.*$", "", line))
    return lines


CODE = _code_lines()


def _function(name):
    """Code lines of one function of the script."""
    start = CODE.index(f"{name}() {{")
    end = CODE.index("}", start)
    return CODE[start + 1 : end]


# --------------------------------------------------------------------------
# 1. resolve_build_commit against fake .git trees
# --------------------------------------------------------------------------


def _resolve(tmp_path, repo):
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count(PARSE_LINE) == 1
    defs = text.split(PARSE_LINE, 1)[0]
    probe = tmp_path / "probe.sh"
    probe.write_text(
        defs + GIT_FAKE + 'REPO_DIR=$1\nresolve_build_commit\nprintf "%s" "$BUILD_COMMIT"\n',
        encoding="utf-8",
    )
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(probe), str(repo)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
        cwd=str(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return result.stdout


def _git(tmp_path, head=None, loose=None, packed=None, name="repo"):
    """A fake checkout whose .git has HEAD, loose refs and packed-refs."""
    repo = tmp_path / name
    git = repo / ".git"
    git.mkdir(parents=True)
    if head is not None:
        (git / "HEAD").write_bytes(head if isinstance(head, bytes) else head.encode())
    for ref, content in (loose or {}).items():
        path = git / "refs" / "heads" / ref
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    if packed is not None:
        (git / "packed-refs").write_bytes(packed if isinstance(packed, bytes) else packed.encode())
    return repo


def _packed(*lines):
    return "# pack-refs with: peeled fully-peeled sorted \n" + "".join(f"{x}\n" for x in lines)


def test_detached_head(tmp_path):
    assert _resolve(tmp_path, _git(tmp_path, head=HASH + "\n")) == HASH


def test_detached_head_without_newline_and_extra_lines(tmp_path):
    assert _resolve(tmp_path, _git(tmp_path, head=HASH)) == HASH
    repo = _git(tmp_path, head=HASH + "\nignored second line\n", name="repo2")
    assert _resolve(tmp_path, repo) == HASH


def test_branch_loose_ref(tmp_path):
    repo = _git(
        tmp_path,
        head="ref: refs/heads/main\n",
        loose={"main": HASH + "\n"},
        packed=_packed(f"{OTHER} refs/heads/main"),
    )
    # The loose ref wins over packed-refs.
    assert _resolve(tmp_path, repo) == HASH


def test_branch_loose_ref_with_slashes(tmp_path):
    repo = _git(
        tmp_path, head="ref: refs/heads/feature/m5.4-x_y\n", loose={"feature/m5.4-x_y": HASH}
    )
    assert _resolve(tmp_path, repo) == HASH


def test_branch_only_in_packed_refs(tmp_path):
    packed = _packed(
        f"{OTHER} refs/heads/main2",
        f"{OTHER} refs/remotes/origin/main",
        f"{OTHER} refs/tags/main",
        f"{HASH} refs/heads/main",
        f"^{OTHER}",
        f"{STALE} refs/heads/main",
    )
    repo = _git(tmp_path, head="ref: refs/heads/main\n", packed=packed)
    assert _resolve(tmp_path, repo) == HASH


@pytest.mark.parametrize(
    "line",
    [
        f"{HASH} refs/heads/main ",
        f"{HASH}  refs/heads/main",
        f"{HASH} refs/heads/main\r",
        f"x{HASH} refs/heads/main",
        f"^{HASH} refs/heads/main",
        f"# {HASH} refs/heads/main",
        f"{HASH.upper()} refs/heads/main",
        f"{HASH[:39]} refs/heads/main",
        f"{HASH}{HASH[:24]} refs/heads/main",
        f"{HASH} refs/heads/mainx",
        f"{HASH} refs/heads/xmain",
        f"{HASH} refs/heads/main/x",
        f"{HASH} refs/heads/ma.n",
    ],
)
def test_packed_refs_needs_the_exact_line(tmp_path, line):
    repo = _git(tmp_path, head="ref: refs/heads/main\n", packed=_packed(line))
    assert _resolve(tmp_path, repo) == ""


def test_branch_dot_is_literal_in_packed_refs(tmp_path):
    repo = _git(
        tmp_path,
        head="ref: refs/heads/v1.2\n",
        packed=_packed(f"{OTHER} refs/heads/v1x2", f"{HASH} refs/heads/v1.2"),
    )
    assert _resolve(tmp_path, repo) == HASH


def test_branch_missing_everywhere_is_unknown(tmp_path):
    repo = _git(tmp_path, head="ref: refs/heads/main\n", packed=_packed(f"{HASH} refs/heads/dev"))
    assert _resolve(tmp_path, repo) == ""
    assert _resolve(tmp_path, _git(tmp_path, head="ref: refs/heads/main\n", name="r2")) == ""


def test_packed_refs_too_large_is_unknown(tmp_path):
    filler = "# " + "x" * 1023 + "\n"
    body = filler * 1024 + f"{HASH} refs/heads/main\n"
    assert len(body) > 1048576
    repo = _git(tmp_path, head="ref: refs/heads/main\n", packed=body)
    assert _resolve(tmp_path, repo) == ""


def test_packed_refs_at_the_size_limit_is_read(tmp_path):
    tail = f"{HASH} refs/heads/main\n"
    filler = "#" * (1048576 - len(tail) - 1) + "\n"
    body = filler + tail
    assert len(body) == 1048576
    repo = _git(tmp_path, head="ref: refs/heads/main\n", packed=body)
    assert _resolve(tmp_path, repo) == HASH


def test_packed_refs_with_nul_bytes_does_not_fail(tmp_path):
    body = _packed(f"{OTHER}\0 refs/heads/main", f"{HASH} refs/heads/main").encode()
    repo = _git(tmp_path, head="ref: refs/heads/main\n", packed=body)
    assert _resolve(tmp_path, repo) == HASH


@pytest.mark.parametrize(
    "head",
    [
        HASH.upper(),
        HASH[:12],
        HASH[:39],
        HASH + "0",
        HASH + HASH[:24],  # SHA-256 repository
        " " + HASH,
        HASH + " ",
        HASH + "\r\n",
        HASH[:20] + "\0" + HASH[21:],
        HASH + "\0",
        "",
        "\n" + HASH,
        "ref: refs/tags/v1",
        "ref: refs/remotes/origin/main",
        "ref:refs/heads/main",
        "ref: refs/heads/main ",
        "ref: refs/heads/main\r",
        "ref: refs/heads/",
        "ref: refs/heads/ma in",
        "ref: refs/heads/ma~in",
        "ref: refs/heads/ma\\in",
        "ref: refs/heads/../../../HEAD",
        "ref: refs/heads/a..b",
        "ref: refs/heads/a//b",
        "ref: refs/heads//a",
        "ref: refs/heads/a/.b",
        "ref: refs/heads/.a",
        "ref: refs/heads/a/",
        "ref: refs/heads/main.lock",
    ],
)
def test_head_not_usable_is_unknown(tmp_path, head):
    names = ("main", "a/b", "a..b", "main.lock", "ma in", ".a", "a/.b")
    loose = {n: HASH + "\n" for n in names}
    packed = _packed(*(f"{HASH} refs/heads/{n}" for n in names))
    repo = _git(tmp_path, head=head + "\n", loose=loose, packed=packed)
    assert _resolve(tmp_path, repo) == ""


@pytest.mark.parametrize(
    "content",
    [HASH.upper(), HASH[:7], HASH + HASH[:24], "", "ref: refs/heads/dev", HASH[:39] + "\0"],
)
def test_loose_ref_not_a_hash_is_unknown_without_packed_fallback(tmp_path, content):
    repo = _git(
        tmp_path,
        head="ref: refs/heads/main\n",
        loose={"main": content + "\n", "dev": HASH + "\n"},
        packed=_packed(f"{HASH} refs/heads/main"),
    )
    assert _resolve(tmp_path, repo) == ""


def test_head_larger_than_256_bytes_is_unknown(tmp_path):
    head = HASH + "\n" + "x" * 215 + "\n"
    assert len(head) == 257
    assert _resolve(tmp_path, _git(tmp_path, head=head)) == ""
    ok = HASH + "\n" + "x" * 214 + "\n"
    assert len(ok) == 256
    assert _resolve(tmp_path, _git(tmp_path, head=ok, name="r2")) == HASH


def test_loose_ref_larger_than_256_bytes_is_unknown(tmp_path):
    repo = _git(
        tmp_path,
        head="ref: refs/heads/main\n",
        loose={"main": HASH + "\n" + "x" * 300},
        packed=_packed(f"{HASH} refs/heads/main"),
    )
    assert _resolve(tmp_path, repo) == ""


def test_no_git_dir_is_unknown(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert _resolve(tmp_path, repo) == ""


def test_git_file_of_worktree_or_submodule_is_unknown(tmp_path):
    real = _git(tmp_path, head=HASH + "\n", name="real")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").write_text(f"gitdir: {real / '.git'}\n", encoding="utf-8")
    assert _resolve(tmp_path, repo) == ""


def test_git_dir_symlink_is_unknown(tmp_path):
    real = _git(tmp_path, head=HASH + "\n", name="real")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".git").symlink_to(real / ".git")
    assert _resolve(tmp_path, repo) == ""


def test_head_symlink_is_unknown(tmp_path):
    other = tmp_path / "head-elsewhere"
    other.write_text(HASH + "\n", encoding="utf-8")
    repo = _git(tmp_path)
    (repo / ".git" / "HEAD").symlink_to(other)
    assert _resolve(tmp_path, repo) == ""


def test_head_directory_or_fifo_is_unknown(tmp_path):
    repo = _git(tmp_path)
    (repo / ".git" / "HEAD").mkdir()
    assert _resolve(tmp_path, repo) == ""
    repo2 = _git(tmp_path, name="r2")
    os.mkfifo(repo2 / ".git" / "HEAD")
    assert _resolve(tmp_path, repo2) == ""


def test_loose_ref_symlink_is_unknown_without_packed_fallback(tmp_path):
    other = tmp_path / "ref-elsewhere"
    other.write_text(HASH + "\n", encoding="utf-8")
    repo = _git(tmp_path, head="ref: refs/heads/main\n", packed=_packed(f"{HASH} refs/heads/main"))
    heads = repo / ".git" / "refs" / "heads"
    heads.mkdir(parents=True)
    (heads / "main").symlink_to(other)
    assert _resolve(tmp_path, repo) == ""
    # A dangling symlink is not "missing" either.
    repo2 = _git(
        tmp_path,
        head="ref: refs/heads/main\n",
        packed=_packed(f"{HASH} refs/heads/main"),
        name="r2",
    )
    heads2 = repo2 / ".git" / "refs" / "heads"
    heads2.mkdir(parents=True)
    (heads2 / "main").symlink_to(tmp_path / "missing")
    assert _resolve(tmp_path, repo2) == ""


@pytest.mark.parametrize("link", ["refs", "refs/heads", "refs/heads/feature"])
def test_symlinked_ref_directory_is_unknown(tmp_path, link):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "heads" / "feature").mkdir(parents=True)
    (elsewhere / "heads" / "feature" / "x").write_text(HASH + "\n", encoding="utf-8")
    repo = _git(
        tmp_path,
        head="ref: refs/heads/feature/x\n",
        packed=_packed(f"{HASH} refs/heads/feature/x"),
    )
    git = repo / ".git"
    target = {
        "refs": elsewhere,
        "refs/heads": elsewhere / "heads",
        "refs/heads/feature": elsewhere / "heads" / "feature",
    }[link]
    (git / link).parent.mkdir(parents=True, exist_ok=True)
    (git / link).symlink_to(target)
    assert _resolve(tmp_path, repo) == ""


def test_packed_refs_symlink_is_unknown(tmp_path):
    other = tmp_path / "packed-elsewhere"
    other.write_text(_packed(f"{HASH} refs/heads/main"), encoding="utf-8")
    repo = _git(tmp_path, head="ref: refs/heads/main\n")
    (repo / ".git" / "packed-refs").symlink_to(other)
    assert _resolve(tmp_path, repo) == ""


def test_loose_ref_directory_is_unknown(tmp_path):
    repo = _git(
        tmp_path,
        head="ref: refs/heads/feature\n",
        loose={"feature/x": HASH},
        packed=_packed(f"{HASH} refs/heads/feature"),
    )
    assert _resolve(tmp_path, repo) == ""


# --------------------------------------------------------------------------
# 1b. read_git_file: one O_NOFOLLOW|O_NONBLOCK open, size from bytes read
# --------------------------------------------------------------------------

PRECHECK = '[ ! -L "$1" ] && [ -f "$1" ] || return 1'


def _probe_run(tmp_path, body, args, bypass=False, timeout=30):
    """Run ``body`` after the script's definitions (git faked). With
    ``bypass`` the fast [ -L/-f ] rejection of read_git_file is removed, as
    if the file had been swapped after it passed (deterministic race)."""
    defs = SCRIPT.read_text(encoding="utf-8").split(PARSE_LINE, 1)[0]
    if bypass:
        assert defs.count(PRECHECK) == 1
        defs = defs.replace(PRECHECK, ":")
    probe = tmp_path / "probe-read.sh"
    probe.write_text(defs + GIT_FAKE + body, encoding="utf-8")
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(probe), *args],
        capture_output=True,
        timeout=timeout,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
        cwd=str(tmp_path),
    )


# set -e is on: the status is kept with || (never a probe exit).
READ = 'rc=0\nread_git_file "$1" "$2" || rc=$?\nprintf "<rc=%s>" "$rc"\n'


def _read(tmp_path, path, limit, bypass=False):
    result = _probe_run(tmp_path, READ, [str(path), str(limit)], bypass=bypass)
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    out, _, rc = result.stdout.rpartition(b"<rc=")
    return out, int(rc[:-1])


def _resolve_bypassed(tmp_path, repo):
    body = 'REPO_DIR=$1\nresolve_build_commit\nprintf "%s" "$BUILD_COMMIT"\n'
    result = _probe_run(tmp_path, body, [str(repo)], bypass=True)
    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    return result.stdout.decode("ascii")


@pytest.mark.parametrize("bypass", [False, True])
def test_read_git_file_reads_regular_file(tmp_path, bypass):
    path = tmp_path / "f"
    path.write_bytes(HASH.encode() + b"\n\n")
    assert _read(tmp_path, path, 256, bypass) == (HASH.encode() + b"\n\n", 0)
    path.write_bytes(b"a\0b\n")
    assert _read(tmp_path, path, 256, bypass) == (b"a?b\n", 0)
    path.write_bytes(b"")
    assert _read(tmp_path, path, 256, bypass) == (b"", 0)


@pytest.mark.parametrize("bypass", [False, True])
@pytest.mark.parametrize("limit", [256, 1048576])
def test_read_git_file_limit_from_bytes_read(tmp_path, bypass, limit):
    path = tmp_path / "f"
    exact = (HASH + "\n").encode().ljust(limit - 1, b"#") + b"\n"
    assert len(exact) == limit
    path.write_bytes(exact)
    assert _read(tmp_path, path, limit, bypass) == (exact, 0)
    path.write_bytes(exact + b"\n")
    assert _read(tmp_path, path, limit, bypass) == (b"", 1)
    # Trailing newlines count as bytes read (no command substitution loss).
    path.write_bytes(b"\n" * (limit + 1))
    assert _read(tmp_path, path, limit, bypass) == (b"", 1)


@pytest.mark.parametrize("bypass", [False, True])
def test_read_git_file_refuses_symlink(tmp_path, bypass):
    target = tmp_path / "target"
    target.write_text(HASH + "\n", encoding="utf-8")
    link = tmp_path / "link"
    link.symlink_to(target)
    assert _read(tmp_path, link, 256, bypass) == (b"", 1)


@pytest.mark.parametrize("bypass", [False, True])
def test_read_git_file_refuses_directory(tmp_path, bypass):
    path = tmp_path / "d"
    path.mkdir()
    assert _read(tmp_path, path, 256, bypass) == (b"", 1)


def test_read_git_file_fifo_never_blocks(tmp_path):
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    # No writer: the open and the read return at once (empty).
    for bypass in (False, True):
        out, rc = _read(tmp_path, fifo, 256, bypass)
        assert out == b""
    # A writer that never writes: the non-blocking read fails at once.
    fd = os.open(str(fifo), os.O_RDWR | os.O_NONBLOCK)
    try:
        assert _read(tmp_path, fifo, 256, True) == (b"", 1)
        assert _read(tmp_path, fifo, 256, False) == (b"", 1)
    finally:
        os.close(fd)


REL = {"HEAD": "HEAD", "ref": "refs/heads/main", "packed-refs": "packed-refs"}


def _fifo_repo(tmp_path, where, name="repo"):
    repo = _git(tmp_path, head="ref: refs/heads/main\n", name=name)
    git = repo / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    if where == "HEAD":
        (git / "HEAD").unlink()
    os.mkfifo(git / REL[where])
    return repo


@pytest.mark.parametrize("where", ["HEAD", "ref", "packed-refs"])
def test_fifo_in_git_metadata_is_unknown_and_quick(tmp_path, where):
    assert _resolve(tmp_path, _fifo_repo(tmp_path, where)) == ""
    assert _resolve_bypassed(tmp_path, _fifo_repo(tmp_path, where, name="r2")) == ""


@pytest.mark.parametrize("where", ["HEAD", "ref", "packed-refs"])
def test_swapped_to_symlink_after_precheck_is_unknown(tmp_path, where):
    """The [ -L/-f ] test passed, then the file became a symlink to a file
    holding a valid hash: the O_NOFOLLOW open refuses it."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_text(
        HASH + "\n" if where != "packed-refs" else _packed(f"{HASH} refs/heads/main"),
        encoding="utf-8",
    )
    repo = _git(tmp_path, head="ref: refs/heads/main\n")
    git = repo / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    rel = REL[where]
    if where == "HEAD":
        (git / "HEAD").unlink()
    (git / rel).symlink_to(elsewhere)
    assert _resolve_bypassed(tmp_path, repo) == ""
    # Control: the same tree with regular files resolves through the bypass.
    (git / rel).unlink()
    (git / rel).write_bytes(elsewhere.read_bytes())
    assert _resolve_bypassed(tmp_path, repo) == HASH


@pytest.mark.parametrize("where", ["HEAD", "ref", "packed-refs"])
def test_directory_in_git_metadata_is_unknown(tmp_path, where):
    repo = _git(tmp_path, head="ref: refs/heads/main\n")
    git = repo / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    rel = REL[where]
    if where == "HEAD":
        (git / "HEAD").unlink()
    (git / rel).mkdir()
    assert _resolve(tmp_path, repo) == ""
    assert _resolve_bypassed(tmp_path, repo) == ""


def test_read_git_file_one_open_by_dd_only():
    body = _function("read_git_file")
    joined = "\n".join(body)
    assert PRECHECK in body
    assert (
        'data=$(/usr/bin/timeout -k 1 5 /usr/bin/dd if="$1" iflag=nofollow,nonblock,fullblock \\'
        in body
    )
    assert (
        "bs=$(($2 + 1)) count=1 status=none 2>/dev/null | tr '\\000' '?' && printf x) || return 1"
        in body
    )
    assert '[ "${#data}" -le "$2" ] || return 1' in body
    assert "export LC_ALL=C" in CODE
    # The file is named only in the pre-check and the dd open.
    assert [x for x in body if '"$1"' in x] == [PRECHECK, body[2]]
    for word in ("git ", "cat ", "head ", "stat ", "python", "eval", "sh -c", "bash", "<"):
        assert word not in joined.replace("2>/dev/null", ""), word
    # Commands of the function: the [ tests, timeout + dd, tr, printf.
    logical = joined.replace("\\\n", " ")
    used = set(re.findall(r"(?:^|\$\(|\| |&& |\|\| )\s*([^\s(=]+)", logical, re.M))
    assert used <= {"local", "[", "/usr/bin/timeout", "tr", "printf", "return", "data"}, used


# --------------------------------------------------------------------------
# 2. static checks of the script
# --------------------------------------------------------------------------


def test_script_never_runs_git():
    command = re.compile(
        r"(^|[;&|({]\s*|\b(then|do|else|if|elif|while|until)\s+|!\s+|\$\(\s*|as_agent\s+"
        r"|runuser\s.*--\s+|env\s.*\s)(\S*/)?git(\s|$|\))"
    )
    assert [line for line in CODE if command.search(line)] == []
    assert not any(
        re.search(r"\bgit\s+(rev-parse|log|show|describe|symbolic-ref)", x) for x in CODE
    )
    assert "safe.directory" not in "\n".join(CODE)


def test_git_command_pattern_catches_calls():
    command = re.compile(
        r"(^|[;&|({]\s*|\b(then|do|else|if|elif|while|until)\s+|!\s+|\$\(\s*|as_agent\s+"
        r"|runuser\s.*--\s+|env\s.*\s)(\S*/)?git(\s|$|\))"
    )
    for line in (
        "git rev-parse HEAD",
        'BUILD_COMMIT=$(git -C "$REPO_DIR" rev-parse HEAD)',
        "x && /usr/bin/git log",
        "as_agent git status",
        "if ! git describe; then",
    ):
        assert command.search(line), line
    for line in ('local git="$REPO_DIR/.git"', 'say "no usable git metadata"'):
        assert not command.search(line), line


def test_source_build_commit_always_excluded_from_tar():
    assert "readonly BUILD_COMMIT_REL=src/ostack_agent/BUILD_COMMIT" in CODE
    tars = [line for line in CODE if 'tar -C "$REPO_DIR"' in line]
    assert len(tars) == 2
    for line in tars:
        assert '--exclude="$BUILD_COMMIT_REL"' in line, line


def test_resolved_once_after_repo_dir_before_any_change():
    repo = CODE.index("readonly REPO_DIR")
    resolve = CODE.index("resolve_build_commit")
    assert repo < resolve < CODE.index('fail 1 "repo checkout not found next to this script"') + 3
    assert CODE[resolve + 1] == "readonly BUILD_COMMIT"
    assert resolve < CODE.index("sudoers_files=(/etc/sudoers /etc/sudoers.d/*)")
    assert [x for x in CODE if x == "resolve_build_commit"] == ["resolve_build_commit"]


def test_limits_and_patterns_are_fixed_constants():
    for line in (
        "readonly GIT_HEAD_MAX_BYTES=256",
        "readonly GIT_PACKED_REFS_MAX_BYTES=1048576",
        "readonly GIT_HASH_RE='^[0-9a-f]{40}$'",
        "readonly GIT_BRANCH_RE='^ref: refs/heads/([A-Za-z0-9._/-]+)$'",
    ):
        assert line in CODE, line
    body = _function("resolve_build_commit")
    assert "*..* | *//* | */.* | */ | *.lock) return 0 ;;" in body


def test_write_build_commit_only_as_agent():
    body = _function("write_build_commit")
    joined = "\n".join(body)
    # The only file access is through as_agent/agent_exists; no shell, no
    # content but the validated hash.
    assert (
        'as_agent test -d "$dir" && ! as_agent test -L "$dir" && ! agent_exists "$dest" &&' in body
    )
    assert (
        'printf \'%s\\n\' "$BUILD_COMMIT" | as_agent tee -- "$dest" >/dev/null || return 1' in body
    )
    assert 'if [[ ! "${BUILD_COMMIT:-}" =~ $GIT_HASH_RE ]]; then' in body
    assert "sh -c" not in joined and "bash" not in joined and "eval" not in joined
    for line in body:
        if re.search(r"\$(dir|dest|1)\b", line) and not line.startswith("local "):
            for seg in re.split(r"&&|\|\||\|", line):
                seg = seg.strip().lstrip("! ").strip()
                if re.search(r"\$\{?(dir|dest|1)\b", seg):
                    assert seg.startswith(("as_agent ", "agent_exists ")), seg


def test_write_happens_before_pip_in_both_paths():
    tar_first = CODE.index('as_agent tar -C "$DEPLOY_DIR" --no-same-permissions -xf -')
    write_first = CODE.index('write_build_commit "$DEPLOY_DIR" ||')
    assert tar_first < write_first < CODE.index("setup_venv", write_first)
    body = _function("upgrade_deploy_copy")
    write_up = body.index('if ! write_build_commit "$tmp"; then')
    assert body[write_up + 1] == 'as_agent rm -rf -- "$tmp"'
    assert body.index('as_agent tar -C "$tmp" --no-same-permissions -xf -; then') < write_up
    assert write_up < next(i for i, x in enumerate(body) if 'mv -T -- "$DEPLOY_DIR"' in x)


def test_header_and_usage_document_build_commit(tmp_path):
    text = SCRIPT.read_text(encoding="utf-8")
    header = " ".join(
        line.lstrip("#").strip() for line in text.split("set -euo pipefail", 1)[0].splitlines()
    )
    for phrase in (
        "src/ostack_agent/BUILD_COMMIT of the checkout is never deployed",
        "git is never run",
        "a .git file of a worktree or submodule is not used",
        "at most 256 bytes, first line only",
        '"ref: refs/heads/<name>"',
        'no "..", "//", "/.", final "/" or ".lock"',
        "1 MiB",
        "before pip",
        '"build commit: <first 12 hex>"',
        "metadata); --version shows the package version only",
        "An existing deploy copy skipped by a first run is not touched",
    ):
        assert phrase in header, phrase
    result = subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env={"PATH": "/usr/bin:/bin"},
        cwd=str(tmp_path),
    )
    assert result.returncode == 0
    flat = " ".join(result.stdout.split())
    assert "src/ostack_agent/BUILD_COMMIT with the commit of this checkout" in flat
    assert "read from .git without running git" in flat


# --------------------------------------------------------------------------
# 3. the whole script (fake runner): --upgrade and first run
# --------------------------------------------------------------------------


def _with_git(head=HASH + "\n", stale=True, pkg_link=False):
    def prepare(repo):
        git = repo / ".git"
        git.mkdir()
        (git / "HEAD").write_text(head, encoding="utf-8")
        if stale:
            # A stale or foreign file in the source tree is never deployed.
            (repo / "src" / "ostack_agent" / "BUILD_COMMIT").write_text(STALE + "\n")
        if pkg_link:
            pkg = repo / "src" / "ostack_agent"
            pkg.rename(repo / "src" / "real_pkg")
            pkg.symlink_to("real_pkg")

    return prepare


def _tee(agent):
    return [c for c in agent if c[0] == "tee"]


def _assert_written(path):
    assert path.read_text(encoding="ascii") == HASH + "\n"
    assert (path.stat().st_mode & 0o777) == 0o600
    assert path.stat().st_uid == os.getuid()
    commit = version.read_build_commit(str(path))
    assert commit == HASH[:12]
    assert version.version_line("ostack-agent", "0.1.0", commit) == (
        f"ostack-agent 0.1.0 (commit {HASH[:12]})"
    )


@NOT_ROOT
def test_upgrade_writes_build_commit_in_temp_dir_before_swap_and_pip(tmp_path):
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, prepare=_with_git(), overrides=GIT_FAKE)
    assert result.returncode == 0, result.stderr
    assert "git called" not in result.stderr
    assert result.stderr == ""
    deploy = home / "ostack-agent"
    _assert_written(deploy / "src" / "ostack_agent" / "BUILD_COMMIT")
    assert f"build commit: {HASH[:12]}\n" in result.stdout
    assert HASH not in result.stdout and STALE not in result.stdout
    agent = _agent(calls, home)
    tees = _tee(agent)
    assert len(tees) == 1
    dest = tees[0][2]
    assert tees[0][:2] == ["tee", "--"]
    assert dest.startswith(f"{home}/.ostack-agent.new.")
    assert dest.endswith("/src/ostack_agent/BUILD_COMMIT")
    tmp = dest[: -len("/src/ostack_agent/BUILD_COMMIT")]
    # Checked absent (incl. symlink) as the agent before the write.
    checks = [["test", "-e", dest], ["test", "-L", dest]]
    assert all(agent.index(c) < agent.index(tees[0]) for c in checks)
    tee_at = agent.index(tees[0])
    swap = agent.index(["mv", "-T", "--", tmp, str(deploy)])
    assert tee_at < agent.index(["mv", "-T", "--", str(deploy), f"{home}/ostack-agent.previous"])
    assert tee_at < swap < agent.index(_pip(agent, home)[0])
    assert not any(c[0] == "git" for c in calls)
    # The new copy has the written file, never the stale one of the source.
    assert _leftovers(home) == []
    assert not (home / "ostack-agent.previous").exists()


@NOT_ROOT
def test_upgrade_without_git_metadata_deploys_no_build_commit(tmp_path):
    home = _home(tmp_path)
    prepare = _with_git()

    def no_git(repo):
        prepare(repo)
        shutil.rmtree(repo / ".git")

    result, calls, _ = _run(tmp_path, prepare=no_git, overrides=GIT_FAKE)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert UNKNOWN_LINE + "\n" in result.stdout
    assert not (home / "ostack-agent" / "src" / "ostack_agent" / "BUILD_COMMIT").exists()
    assert _tee(_agent(calls, home)) == []
    assert STALE not in result.stdout


@NOT_ROOT
@pytest.mark.parametrize("where", ["HEAD", "ref", "packed-refs"])
def test_upgrade_with_fifo_in_git_metadata_finishes_unknown(tmp_path, where):
    home = _home(tmp_path)

    def fifo(repo):
        git = repo / ".git"
        (git / "refs" / "heads").mkdir(parents=True)
        if where != "HEAD":
            (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        os.mkfifo(git / REL[where])

    start = time.monotonic()
    result, calls, _ = _run(tmp_path, prepare=fifo, overrides=GIT_FAKE)
    assert time.monotonic() - start < 10
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert UNKNOWN_LINE + "\n" in result.stdout
    assert not (home / "ostack-agent" / "src" / "ostack_agent" / "BUILD_COMMIT").exists()
    assert _tee(_agent(calls, home)) == []


@NOT_ROOT
@pytest.mark.parametrize(
    "head", [HASH.upper() + "\n", HASH + HASH[:24] + "\n", "ref: refs/heads/main\n"]
)
def test_upgrade_unknown_commit_is_not_an_error(tmp_path, head):
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, prepare=_with_git(head=head))
    assert result.returncode == 0, result.stderr
    assert UNKNOWN_LINE in result.stdout
    assert not (home / "ostack-agent" / "src" / "ostack_agent" / "BUILD_COMMIT").exists()
    assert len(_pip(_agent(calls, home), home)) == 2


@NOT_ROOT
def test_upgrade_failed_write_removes_temp_dir_and_keeps_old_copy(tmp_path):
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, prepare=_with_git(pkg_link=True))
    assert result.returncode == 1
    assert (
        "writing the build commit into the new deploy copy failed; temporary directory"
        " removed; the deploy copy is not changed" in " ".join(result.stderr.split())
    )
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert not (home / "ostack-agent.previous").exists()
    assert _leftovers(home) == []
    agent = _agent(calls, home)
    assert _tee(agent) == []
    assert not any(c[0] == "mv" for c in agent)
    assert _pip(agent, home) == []
    assert "OK:" not in result.stdout
    # The source tree is only read.
    assert (tmp_path / "repo" / "src" / "real_pkg" / "BUILD_COMMIT").read_text() == STALE + "\n"


FIRST_RUN_OVERRIDES = (
    GIT_FAKE
    + "publish_pubkey() { fake_log publish_pubkey; }\n"
    + "setup_provider_cli() { fake_log setup_provider_cli; }\n"
)


@NOT_ROOT
def test_first_run_writes_build_commit_after_tar_before_venv(tmp_path):
    home = _home(tmp_path, deploy=False, venv=False)
    result, calls, _ = _run(tmp_path, (), prepare=_with_git(), overrides=FIRST_RUN_OVERRIDES)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    deploy = home / "ostack-agent"
    _assert_written(deploy / "src" / "ostack_agent" / "BUILD_COMMIT")
    assert f"build commit: {HASH[:12]}\n" in result.stdout
    out = result.stdout
    assert (
        out.index("deploy copy created in")
        < out.index("build commit:")
        < out.index("venv created in")
    )
    agent = _agent(calls, home)
    tees = _tee(agent)
    assert tees == [["tee", "--", f"{deploy}/src/ostack_agent/BUILD_COMMIT"]]
    tar = next(i for i, c in enumerate(agent) if c[:3] == ["tar", "-C", str(deploy)])
    venv = next(i for i, c in enumerate(agent) if c[0] == "/usr/bin/python3")
    assert tar < agent.index(tees[0]) < venv < agent.index(_pip(agent, home)[0])
    assert not any(c[0] == "git" for c in calls)


@NOT_ROOT
def test_first_run_without_git_metadata_skips_stale_source_file(tmp_path):
    home = _home(tmp_path, deploy=False, venv=False)
    prepare = _with_git()

    def no_git(repo):
        prepare(repo)
        shutil.rmtree(repo / ".git")

    result, calls, _ = _run(tmp_path, (), prepare=no_git, overrides=FIRST_RUN_OVERRIDES)
    assert result.returncode == 0, result.stderr
    assert UNKNOWN_LINE + "\n" in result.stdout
    assert not (home / "ostack-agent" / "src" / "ostack_agent" / "BUILD_COMMIT").exists()
    assert (home / "ostack-agent" / "src" / "ostack_agent" / "__init__.py").exists()
    assert _tee(_agent(calls, home)) == []


@NOT_ROOT
def test_first_run_existing_deploy_copy_is_not_touched(tmp_path):
    home = _home(tmp_path, deploy=True, venv=True)
    result, calls, _ = _run(tmp_path, (), prepare=_with_git(), overrides=FIRST_RUN_OVERRIDES)
    assert result.returncode == 0, result.stderr
    assert "deploy copy" in result.stdout and "exists; skipped" in result.stdout
    assert "build commit" not in result.stdout
    assert not (home / "ostack-agent" / "src" / "ostack_agent" / "BUILD_COMMIT").exists()
    assert _tee(_agent(calls, home)) == []


@NOT_ROOT
def test_first_run_failed_write_stops_before_venv(tmp_path):
    home = _home(tmp_path, deploy=False, venv=False)
    result, calls, _ = _run(
        tmp_path, (), prepare=_with_git(pkg_link=True), overrides=FIRST_RUN_OVERRIDES
    )
    assert result.returncode == 1
    assert (
        f"writing the build commit into {home}/ostack-agent failed; remove that deploy copy"
        " as ostack-agent and rerun" in " ".join(result.stderr.split())
    )
    agent = _agent(calls, home)
    assert _tee(agent) == []
    assert not any(c[0] == "/usr/bin/python3" for c in agent)
    assert _pip(agent, home) == []
    assert not (home / "venv").exists()


# --------------------------------------------------------------------------
# 4. README and CHANGELOG
# --------------------------------------------------------------------------


ROOT = Path(__file__).resolve().parent.parent


def test_readme_documents_build_commit_from_setup():
    text = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    for phrase in (
        "`runtime/setup-runtime-user.sh` writes `BUILD_COMMIT` into a new deploy copy",
        "the build commit is written into the temporary directory before the swap",
        "from the `.git` directory of the checkout, without running `git`",
        f"`{UNKNOWN_LINE}`",
    ):
        assert phrase in text, phrase


def test_changelog_unreleased_mentions_setup_build_commit():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = text.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    assert "setup-runtime-user.sh" in unreleased
    assert "BUILD_COMMIT" in unreleased
