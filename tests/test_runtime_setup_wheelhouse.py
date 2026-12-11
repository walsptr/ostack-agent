"""Tests for ``runtime/setup-runtime-user.sh --wheelhouse DIR``.

The bundle built by ``make wheelhouse`` is validated by root before any host
change, streamed (tar, only SHA256SUMS and the wheels it names) into a new
temporary directory of the agent, verified there with ``sha256sum -c`` and
given to every pip command as ``--no-index --find-links <copy>``; the copy
is always removed. The whole script runs through the fake-runner harness of
``test_runtime_setup_upgrade`` (no root, no real user, no network, pip is
answered by the fake); usage errors and the validation run the real script
too. All wheels are made-up files.
"""

import hashlib
import os
import shutil
import stat
import subprocess  # nosec B404 - test runs a local script with fixed argv
import tempfile
from pathlib import Path

import pytest

from tests.test_runtime_setup_build_commit import FIRST_RUN_OVERRIDES
from tests.test_runtime_setup_upgrade import (
    SCRIPT,
    _agent,
    _home,
    _pip,
    _root,
    _run,
    _snapshot,
)

ROOT = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash") or "/bin/bash"
NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="must run as non-root"
)
MARK = "MARKER-9b41e7"
CORE_WHEELS = (
    "openstacksdk-4.1.0-py3-none-any.whl",
    "PyYAML-6.0.2-cp39-cp39-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
    "typer-0.15.1-py3-none-any.whl",
    "setuptools-75.8.0-py3-none-any.whl",
    "wheel-0.45.1-py3-none-any.whl",
)
EXTRA_WHEELS = ("python_openstackclient-7.2.1-py3-none-any.whl", "keystoneauth1-5.9.1+x.whl")
STAGE_PREFIX = ".ostack-agent.wheels."
NOTHING = "; nothing was changed\n"
HINT = "with --wheelhouse, rebuild the bundle with 'make wheelhouse' from this same checkout"
STAGE_FAILED = (
    "setup-runtime-user: copying or verifying the wheelhouse (SHA256SUMS) failed; temporary"
    " copy removed, pip not run (rebuild the bundle with 'make wheelhouse' and rerun)\n"
)
# Lists the agent's copy just before it is removed (after pip, or from the
# EXIT trap) into stage.list: "<name> <mode> <type>" per entry.
STAGE_SPY = r"""
eval "orig_$(declare -f remove_wheel_stage)"
remove_wheel_stage() {
    if [ -n "${WHEEL_STAGE:-}" ]; then
        (cd -- "$WHEEL_STAGE" && /usr/bin/stat -c '%n %a %F' -- * >>"$STAGE_LIST")
        printf -- '--\n' >>"$STAGE_LIST"
    fi
    orig_remove_wheel_stage
}
"""


def _restore_owner_access(root):
    """Give the owner rwx back on every directory under ``root`` (no symlink
    is followed), so pytest can remove a tree a test made read-only."""
    pending = [str(root)]
    while pending:
        path = pending.pop()
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            continue
        if st.st_uid == os.getuid():
            os.chmod(path, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        with os.scandir(path) as entries:
            pending.extend(entry.path for entry in entries if entry.is_dir(follow_symlinks=False))


def _not_owner_writable(root):
    """Directories under ``root`` owned by the test user that lack owner rwx."""
    bad = []
    for top, dirs, _ in os.walk(root):
        for name in dirs:
            path = os.path.join(top, name)
            st = os.lstat(path)
            if (
                stat.S_ISDIR(st.st_mode)
                and st.st_uid == os.getuid()
                and stat.S_IMODE(st.st_mode) & stat.S_IRWXU != stat.S_IRWXU
            ):
                bad.append(path)
    return bad


@pytest.fixture(autouse=True)
def _owner_access_restored(tmp_path):
    """Teardown (before tmp_path's own): directories a test left without
    owner write (e.g. a 0555 parent) get it back, so pytest can clean
    /tmp/pytest-of-*; checked."""
    yield
    _restore_owner_access(tmp_path)
    assert _not_owner_writable(tmp_path) == []


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _bundle(tmp_path, names=CORE_WHEELS + EXTRA_WHEELS, sums=None, mode=0o755, base=None):
    """A made-up bundle: one file per name, SHA256SUMS (``sums`` overrides
    its text) and one file SHA256SUMS does not name; in ``base`` (default
    ``tmp_path``)."""
    bundle = (tmp_path if base is None else base) / "bundle"
    bundle.mkdir()
    lines = []
    for name in names:
        data = f"fake wheel {name}\n".encode()
        (bundle / name).write_bytes(data)
        (bundle / name).chmod(0o644)
        lines.append(f"{_sha(data)}  {name}\n")
    (bundle / "SHA256SUMS").write_text("".join(lines) if sums is None else sums, encoding="utf-8")
    (bundle / "SHA256SUMS").chmod(0o644)
    (bundle / "unlisted-1.0-py3-none-any.whl").write_bytes(b"not named\n")
    bundle.chmod(mode)
    return bundle


def _sums_for(names):
    return "".join(f"{_sha(f'fake wheel {n}'.encode() + bytes([10]))}  {n}\n" for n in names)


def _spy(tmp_path, extra=""):
    return f"STAGE_LIST='{tmp_path / 'stage.list'}'\n" + STAGE_SPY + extra


def _stage_list(tmp_path):
    path = tmp_path / "stage.list"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _staged(agent, home):
    """The agent's copy named by its mktemp/tar/sha256sum calls, checked."""
    mk = [c for c in agent if c[:2] == ["mktemp", "-d"] and STAGE_PREFIX in c[-1]]
    assert mk == [["mktemp", "-d", "--", f"{home}/{STAGE_PREFIX}XXXXXX"]]
    tars = [c for c in agent if c[0] == "tar" and STAGE_PREFIX in c[2]]
    assert len(tars) == 1
    stage = tars[0][2]
    assert tars[0] == ["tar", "-C", stage, "--no-same-permissions", "-xf", "-"]
    assert stage.startswith(f"{home}/{STAGE_PREFIX}")
    assert len(stage) == len(f"{home}/{STAGE_PREFIX}") + 6
    return stage


def _verify_call(stage):
    return ["env", "-C", stage, "sha256sum", "-c", "--strict", "--quiet", "--", "SHA256SUMS"]


def _stage_leftovers(home):
    return sorted(p.name for p in home.iterdir() if p.name.startswith(STAGE_PREFIX))


def _assert_root_only_home_itself(calls, home):
    assert _root(calls) == [["chown", "ostack-agent:", str(home)], ["chmod", "0700", str(home)]]


# --------------------------------------------------------------------------
# 1. --upgrade --wheelhouse: staged, verified, every pip offline, removed
# --------------------------------------------------------------------------


def test_upgrade_wheelhouse_every_pip_offline_from_verified_copy(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(
        tmp_path, ("--upgrade", "--wheelhouse", str(bundle)), overrides=_spy(tmp_path)
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    deploy = f"{home}/ostack-agent"
    offline = ["--no-index", "--find-links", stage]
    pip = _pip(agent, home)
    assert pip == [
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", *offline, "--upgrade",
         f"{deploy}[osc,tui]"],
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", *offline,
         "--force-reinstall", "--no-deps", deploy],
    ]  # fmt: skip
    # Verified before the deploy copy is touched, removed after pip.
    verify = agent.index(_verify_call(stage))
    deploy_mktemp = next(i for i, c in enumerate(agent) if ".ostack-agent.new." in c[-1])
    assert verify < deploy_mktemp < agent.index(pip[0])
    remove = agent.index(["rm", "-rf", "--", stage])
    assert remove > agent.index(pip[-1])
    assert not Path(stage).exists()
    assert _stage_leftovers(home) == []
    # Only SHA256SUMS and the named wheels were copied, as regular files.
    names = sorted(("SHA256SUMS", *CORE_WHEELS, *EXTRA_WHEELS))
    assert _stage_list(tmp_path) == [f"{n} 600 regular file" for n in names] + ["--"]
    n = len(CORE_WHEELS + EXTRA_WHEELS)
    assert f"wheelhouse: {n} wheels verified\n" in result.stdout
    assert "wheelhouse: temporary copy removed\n" in result.stdout
    assert str(bundle) not in result.stdout + result.stderr
    # The bundle is only read.
    assert sorted(p.name for p in bundle.iterdir()) == sorted(
        (*names, "unlisted-1.0-py3-none-any.whl")
    )
    assert _snapshot(home) == before
    _assert_root_only_home_itself(calls, home)


def test_upgrade_wheelhouse_with_no_extras(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--wheelhouse", str(bundle), "--no-extras", "--upgrade"))
    assert result.returncode == 0, result.stderr
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    deploy = f"{home}/ostack-agent"
    pip = _pip(agent, home)
    assert pip[0][4:] == ["--no-index", "--find-links", stage, "--upgrade", deploy]
    assert pip[1][4:] == ["--no-index", "--find-links", stage, "--force-reinstall", "--no-deps",
                          deploy]  # fmt: skip
    assert _stage_leftovers(home) == []


def test_upgrade_wheelhouse_missing_venv_created_offline(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path, venv=False)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    assert result.returncode == 0, result.stderr
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert _pip(agent, home) == [
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", "--no-index",
         "--find-links", stage, f"{home}/ostack-agent[osc,tui]"],
    ]  # fmt: skip
    assert _stage_leftovers(home) == []


def test_upgrade_without_wheelhouse_pip_argv_unchanged(tmp_path):
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade",))
    assert result.returncode == 0, result.stderr
    agent = _agent(calls, home)
    deploy = f"{home}/ostack-agent"
    assert _pip(agent, home) == [
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", "--upgrade",
         f"{deploy}[osc,tui]"],
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", "--force-reinstall",
         "--no-deps", deploy],
    ]  # fmt: skip
    assert not any(STAGE_PREFIX in " ".join(c) for c in agent)
    assert "wheelhouse" not in result.stdout + result.stderr


# --------------------------------------------------------------------------
# 2. First run
# --------------------------------------------------------------------------


@NOT_ROOT
def test_first_run_wheelhouse_venv_created_offline(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path, deploy=False, venv=False)
    result, calls, _ = _run(tmp_path, ("--wheelhouse", str(bundle)), overrides=FIRST_RUN_OVERRIDES)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    pip = _pip(agent, home)
    assert pip == [
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", "--no-index",
         "--find-links", stage, f"{home}/ostack-agent[osc,tui]"],
    ]  # fmt: skip
    deploy_tar = next(
        i for i, c in enumerate(agent) if c[:3] == ["tar", "-C", f"{home}/ostack-agent"]
    )
    assert deploy_tar < agent.index(_verify_call(stage)) < agent.index(pip[0])
    assert agent.index(["rm", "-rf", "--", stage]) > agent.index(pip[0])
    assert _stage_leftovers(home) == []
    assert f"wheelhouse: {len(CORE_WHEELS + EXTRA_WHEELS)} wheels verified\n" in result.stdout


@NOT_ROOT
def test_first_run_wheelhouse_with_claude_options_and_no_extras(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path, deploy=False, venv=False)
    args = ("--no-extras", "--claude-version", "latest", "--wheelhouse", str(bundle))
    result, calls, _ = _run(tmp_path, args, overrides=FIRST_RUN_OVERRIDES)
    assert result.returncode == 0, result.stderr
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert _pip(agent, home)[0][4:] == ["--no-index", "--find-links", stage, f"{home}/ostack-agent"]
    assert ["setup_provider_cli"] in calls
    assert _stage_leftovers(home) == []


@NOT_ROOT
def test_first_run_existing_venv_stages_nothing(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path, deploy=True, venv=True)
    result, calls, _ = _run(tmp_path, ("--wheelhouse", str(bundle)), overrides=FIRST_RUN_OVERRIDES)
    assert result.returncode == 0, result.stderr
    agent = _agent(calls, home)
    assert not any(STAGE_PREFIX in " ".join(c) for c in agent)
    assert not any(c[0] in ("sha256sum", "env") for c in agent)
    assert _pip(agent, home) == []
    assert "wheelhouse: not used (the existing venv is kept; no pip is run)\n" in result.stdout
    assert "wheels verified" not in result.stdout
    assert _stage_leftovers(home) == []


# --------------------------------------------------------------------------
# 3. Staging failures: copy removed, no pip, old deploy copy intact
# --------------------------------------------------------------------------


def _assert_stage_failed(result, calls, home, before):
    assert result.returncode == 1
    assert result.stderr == STAGE_FAILED
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert ["rm", "-rf", "--", stage] in agent
    assert _pip(agent, home) == []
    assert not any(".ostack-agent.new." in " ".join(c) for c in agent)
    assert not any(c[0] == "mv" for c in agent)
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert _stage_leftovers(home) == []
    assert "wheels verified" not in result.stdout
    assert _snapshot(home) == before
    _assert_root_only_home_itself(calls, home)
    return agent, stage


def test_upgrade_checksum_mismatch_removes_copy_before_any_change(tmp_path):
    bundle = _bundle(tmp_path)
    (bundle / CORE_WHEELS[2]).write_bytes(b"tampered\n")
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    agent, stage = _assert_stage_failed(result, calls, home, before)
    assert _verify_call(stage) in agent


@NOT_ROOT
def test_upgrade_unreadable_wheel_fails_copy(tmp_path):
    bundle = _bundle(tmp_path)
    (bundle / CORE_WHEELS[0]).chmod(0)
    home = _home(tmp_path)
    before = _snapshot(home)
    try:
        result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    finally:
        (bundle / CORE_WHEELS[0]).chmod(0o644)
    agent, stage = _assert_stage_failed(result, calls, home, before)
    assert _verify_call(stage) not in agent


def test_upgrade_failed_extraction_removes_copy(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)), tar="fail")
    agent, stage = _assert_stage_failed(result, calls, home, before)
    assert _verify_call(stage) not in agent


def test_upgrade_non_regular_entry_in_copy_fails(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    before = _snapshot(home)
    # A symlink appearing in the copy (e.g. a wheel swapped after the check).
    swap = (
        'tar() { if [ "$2" = "$WHEELHOUSE" ]; then /usr/bin/rm -f -- "$2/'
        + CORE_WHEELS[1]
        + '"; /usr/bin/ln -s -- /etc/hostname "$2/'
        + CORE_WHEELS[1]
        + '"; fi; /usr/bin/tar "$@"; }\n'
    )
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)), overrides=swap)
    agent, stage = _assert_stage_failed(result, calls, home, before)
    assert ["find", stage, "-mindepth", "1", "!", "-type", "f", "-print", "-quit"] in agent
    assert _verify_call(stage) not in agent


@pytest.mark.parametrize(
    "name", [".ostack-agent.wheels.ab/cd1", "/elsewhere/.ostack-agent.wheels.abcdef"]
)
def test_upgrade_unexpected_stage_name_stops_before_any_change(tmp_path, name):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    before = _snapshot(home)
    fake = name if name.startswith("/") else f"{home}/{name}"
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)), mktemp=fake)
    assert result.returncode == 1
    assert result.stderr == (
        "setup-runtime-user: unexpected temporary directory name for the wheelhouse; pip not run\n"
    )
    agent = _agent(calls, home)
    assert not any(c[0] in ("tar", "rm", "mv") for c in agent)
    assert _pip(agent, home) == []
    assert (home / "ostack-agent" / "OLD_ONLY").exists()
    assert _snapshot(home) == before


# --------------------------------------------------------------------------
# 4. The copy is removed on every later failure; pip failures name the bundle
# --------------------------------------------------------------------------


@pytest.mark.parametrize("pip_rc", [1, "force"])
def test_upgrade_pip_failure_removes_copy_and_keeps_previous(tmp_path, pip_rc):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    result, calls, _ = _run(
        tmp_path, ("--upgrade", "--wheelhouse", str(bundle)), pip_rc=pip_rc,
        overrides=_spy(tmp_path),
    )  # fmt: skip
    assert result.returncode == 1
    flat = " ".join(result.stderr.split())
    assert f"previous deploy copy kept in {home}/ostack-agent.previous" in flat
    assert HINT in flat
    assert (home / "ostack-agent.previous" / "OLD_ONLY").exists()
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert agent[-1] == ["rm", "-rf", "--", stage]
    assert _stage_leftovers(home) == []
    assert _stage_list(tmp_path)[-1] == "--"
    assert "wheelhouse: temporary copy removed\n" in result.stdout


def test_upgrade_missing_venv_pip_failure_names_bundle(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path, venv=False)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)), pip_rc=1)
    assert result.returncode == 1
    flat = " ".join(result.stderr.split())
    assert "partial venv removed; " + HINT in flat
    assert _stage_leftovers(home) == []


@NOT_ROOT
@pytest.mark.parametrize("args", [(), ("--no-extras",)])
def test_first_run_pip_failure_removes_copy_and_names_bundle(tmp_path, args):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path, deploy=False, venv=False)
    result, calls, _ = _run(
        tmp_path, (*args, "--wheelhouse", str(bundle)), pip_rc=1, overrides=FIRST_RUN_OVERRIDES
    )
    assert result.returncode == 1
    assert HINT in " ".join(result.stderr.split())
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert ["rm", "-rf", "--", stage] in agent
    assert _stage_leftovers(home) == []


@pytest.mark.parametrize("args", [(), ("--no-extras",)])
def test_pip_failure_without_wheelhouse_has_no_bundle_hint(tmp_path, args):
    _home(tmp_path)
    result, _, _ = _run(tmp_path, ("--upgrade", *args), pip_rc=1)
    assert result.returncode == 1
    assert "make wheelhouse" not in result.stderr


def test_upgrade_claude_version_failure_after_pip_copy_already_removed(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    result, calls, _ = _run(
        tmp_path, ("--upgrade", "--claude-version", "2.1.7", "--wheelhouse", str(bundle)),
        curl="offline",
    )  # fmt: skip
    assert result.returncode == 1
    assert "provider CLI not upgraded" in result.stderr
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert agent.count(["rm", "-rf", "--", stage]) == 1
    assert len(_pip(agent, home)) == 2
    assert _stage_leftovers(home) == []


def test_upgrade_doctor_failure_copy_removed(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)), doctor=1)
    assert result.returncode == 1
    assert "doctor reported FAIL" in result.stderr
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert agent.count(["rm", "-rf", "--", stage]) == 1
    assert _stage_leftovers(home) == []


def test_upgrade_deploy_copy_failure_after_staging_removes_copy(tmp_path):
    bundle = _bundle(tmp_path)
    home = _home(tmp_path)
    (home / "ostack-agent.previous").mkdir()
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    assert result.returncode == 1
    assert "ostack-agent.previous exists" in result.stderr
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    assert agent[-1] == ["rm", "-rf", "--", stage]
    assert _pip(agent, home) == []
    assert _stage_leftovers(home) == []


# --------------------------------------------------------------------------
# 5. Validation before any host change (exit 1, nothing echoed, no command)
# --------------------------------------------------------------------------


def _invalid_sums(text):
    def prepare(bundle):
        (bundle / "SHA256SUMS").write_bytes(text.encode("latin-1"))

    return prepare


def _remove(name):
    def prepare(bundle):
        (bundle / name).unlink()

    return prepare


def _symlink_wheel(bundle):
    (bundle / CORE_WHEELS[0]).unlink()
    (bundle / CORE_WHEELS[0]).symlink_to(bundle / "unlisted-1.0-py3-none-any.whl")


def _dir_wheel(bundle):
    (bundle / CORE_WHEELS[0]).unlink()
    (bundle / CORE_WHEELS[0]).mkdir()


def _symlink_sums(bundle):
    (bundle / "real-sums").write_bytes((bundle / "SHA256SUMS").read_bytes())
    (bundle / "SHA256SUMS").unlink()
    (bundle / "SHA256SUMS").symlink_to(bundle / "real-sums")


def _sums_mode(mode):
    def prepare(bundle):
        (bundle / "SHA256SUMS").chmod(mode)

    return prepare


GOOD = _sums_for(CORE_WHEELS)
H = "0" * 64
FORMAT = "--wheelhouse SHA256SUMS is not in the expected format"
NO_SUMS = "--wheelhouse has no usable SHA256SUMS"
MISSING = "--wheelhouse SHA256SUMS names a wheel that is missing, a symlink or not a regular file"


@pytest.mark.parametrize(
    ("prepare", "message"),
    [
        (_remove("SHA256SUMS"), NO_SUMS),
        (_symlink_sums, NO_SUMS),
        (_sums_mode(0o664), NO_SUMS),
        (_sums_mode(0o646), NO_SUMS),
        (_invalid_sums(""), NO_SUMS),
        (_invalid_sums(GOOD + "#" * (1024 * 1024)), NO_SUMS),
        (_invalid_sums(GOOD.rstrip("\n")), FORMAT),
        (_invalid_sums(GOOD + "\n"), FORMAT),
        (_invalid_sums("\n" + GOOD), FORMAT),
        (_invalid_sums(GOOD.replace("\n", "\r\n")), FORMAT),
        (_invalid_sums(GOOD + GOOD.splitlines(keepends=True)[0]), FORMAT),
        (_invalid_sums(GOOD + f"{'A' * 64}  x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H[:63]}  x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H} x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H} *x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}   x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  x-1.whl \n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  sub/x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  ../x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  .x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  -x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  x-1.tar.gz\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  SHA256SUMS\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  x 1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  x-1.whl\x00\n"), FORMAT),
        (_invalid_sums(GOOD + f"{H}  xé-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + f"\\{H}  x-1.whl\n"), FORMAT),
        (_invalid_sums(GOOD + "".join(f"{H}  x{i}-1.whl\n" for i in range(996))), FORMAT),
        (_invalid_sums(GOOD + f"{H}  missing-1.0-py3-none-any.whl\n"), MISSING),
        (_symlink_wheel, MISSING),
        (_dir_wheel, MISSING),
    ],
)
def test_invalid_sums_or_wheels_change_nothing(tmp_path, prepare, message):
    bundle = _bundle(tmp_path, names=CORE_WHEELS)
    prepare(bundle)
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    assert result.returncode == 1
    assert result.stderr.startswith("setup-runtime-user: " + message)
    assert result.stderr.endswith(NOTHING)
    assert str(bundle) not in result.stderr + result.stdout
    assert calls == []
    assert _snapshot(home) == before
    assert (home / "ostack-agent" / "OLD_ONLY").exists()


@pytest.mark.parametrize("missing", CORE_WHEELS)
def test_missing_core_wheel_changes_nothing(tmp_path, missing):
    names = tuple(n for n in CORE_WHEELS + EXTRA_WHEELS if n != missing)
    bundle = _bundle(tmp_path, names=names)
    _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    assert result.returncode == 1
    core = missing.split("-")[0].lower()
    assert result.stderr == (
        f"setup-runtime-user: --wheelhouse lacks a required wheel ({core}){NOTHING}"
    )
    assert calls == []


@pytest.mark.parametrize(
    "names",
    [
        # Similar names do not count as the core wheel.
        (*[n for n in CORE_WHEELS if not n.startswith("typer")], "typer_cli-1.0-py3-none-any.whl"),
        (*[n for n in CORE_WHEELS if not n.startswith("wheel")], "wheelhouse-1.0-py3-none-any.whl"),
    ],
)
def test_similar_names_do_not_count_as_core(tmp_path, names):
    bundle = _bundle(tmp_path, names=names)
    _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    assert result.returncode == 1
    assert "lacks a required wheel" in result.stderr
    assert calls == []


def test_core_match_is_case_insensitive_and_1000_lines_accepted(tmp_path):
    names = tuple(n.upper().replace(".WHL", ".whl") for n in CORE_WHEELS)
    names += tuple(f"x{i}-1.0-py3-none-any.whl" for i in range(995))
    bundle = _bundle(tmp_path, names=names)
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    assert result.returncode == 0, result.stderr
    assert "wheelhouse: 1000 wheels verified\n" in result.stdout
    assert _stage_leftovers(home) == []


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("relative", "--wheelhouse must be an absolute path"),
        ("symlink", "--wheelhouse is a symlink; give the directory itself"),
        ("file", "--wheelhouse is not a directory"),
        ("missing", "--wheelhouse is not a directory"),
        ("group-writable", "--wheelhouse is not owned by root or the invoking user (SUDO_UID)"),
        ("other-writable", "--wheelhouse is not owned by root or the invoking user (SUDO_UID)"),
        ("other-owner", "--wheelhouse is not owned by root or the invoking user (SUDO_UID)"),
    ],
)
def test_invalid_directory_changes_nothing(tmp_path, kind, message):
    bundle = _bundle(tmp_path)
    overrides = ""
    arg = str(bundle)
    if kind == "relative":
        arg = "bundle"
    elif kind == "symlink":
        (tmp_path / MARK).symlink_to(bundle)
        arg = str(tmp_path / MARK)
    elif kind == "file":
        arg = str(bundle / "SHA256SUMS")
    elif kind == "missing":
        arg = str(tmp_path / MARK)
    elif kind == "group-writable":
        bundle.chmod(0o775)
    elif kind == "other-writable":
        bundle.chmod(0o757)
    else:
        overrides = f"SUDO_UID={os.getuid() + 1}\n"
    home = _home(tmp_path)
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", arg), overrides=overrides)
    assert result.returncode == 1
    assert result.stderr.startswith("setup-runtime-user: " + message)
    assert result.stderr.endswith(NOTHING)
    assert MARK not in result.stderr + result.stdout
    assert arg not in result.stderr + result.stdout
    assert calls == []
    assert _snapshot(home) == before


# --------------------------------------------------------------------------
# 5b. Canonical path and trusted parent directories (item 3f)
# --------------------------------------------------------------------------

CANONICAL = (
    "setup-runtime-user: --wheelhouse is not a canonical path (no symlink component, '.',"
    " '..', '//' or trailing '/'); nothing was changed\n"
)
PARENT = (
    "setup-runtime-user: a parent directory of --wheelhouse is not owned by root or the"
    " invoking user (SUDO_UID) or is writable by group or others (a sticky directory such"
    " as /tmp is allowed); nothing was changed\n"
)
# The real root-owned sticky /tmp, as a parent of the bundle.
SYSTEM_TMP = "/tmp"  # noqa: S108  # nosec B108 - sticky-dir acceptance test
RUN_MODES = (
    pytest.param(("--upgrade",), "", id="upgrade"),
    pytest.param((), FIRST_RUN_OVERRIDES, id="first-run"),
)


def _fake_stat(path, answer):
    """A stat function that runs the shell ``answer`` for ``path`` only."""
    return (
        "stat() {\n"
        f"    if [ \"${{*: -1}}\" = '{path}' ]; then {answer}; fi\n"
        '    /usr/bin/stat "$@"\n'
        "}\n"
    )


def _fake_owner(path, uid, mode="755"):
    """A stat that reports ``uid`` and ``mode`` for ``path`` (only there)."""
    return _fake_stat(path, f"printf '%s\\n' '{uid}:{mode}'; return 0")


def _assert_refused(tmp_path, args, overrides, arg, stderr):
    home = tmp_path / "home"
    before = _snapshot(home)
    result, calls, _ = _run(tmp_path, (*args, "--wheelhouse", arg), overrides=overrides)
    assert result.returncode == 1
    assert result.stderr == stderr
    assert result.stdout == ""
    assert arg not in result.stderr
    assert MARK not in result.stderr
    # No host change: no useradd, runuser, tar, mktemp, chown ... at all.
    assert calls == []
    assert _snapshot(home) == before


def _parent(tmp_path, mode):
    parent = tmp_path / MARK
    parent.mkdir()
    bundle = _bundle(tmp_path, base=parent)
    parent.chmod(mode)
    return parent, bundle


@NOT_ROOT
@pytest.mark.parametrize(("args", "extra"), RUN_MODES)
@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757, 0o2775, 0o770])
def test_writable_parent_refused(tmp_path, args, extra, mode):
    _, bundle = _parent(tmp_path, mode)
    _home(tmp_path, deploy=not extra, venv=not extra)
    _assert_refused(tmp_path, args, extra, str(bundle), PARENT)


@NOT_ROOT
@pytest.mark.parametrize(("args", "extra"), RUN_MODES)
def test_parent_owned_by_other_uid_refused(tmp_path, args, extra):
    parent, bundle = _parent(tmp_path, 0o755)
    _home(tmp_path, deploy=not extra, venv=not extra)
    overrides = extra + _fake_owner(str(parent), os.getuid() + 4242)
    _assert_refused(tmp_path, args, overrides, str(bundle), PARENT)


@NOT_ROOT
def test_sticky_parent_owned_by_other_uid_refused(tmp_path):
    parent, bundle = _parent(tmp_path, 0o1777)
    _home(tmp_path)
    overrides = _fake_owner(str(parent), os.getuid() + 7, "1777")
    _assert_refused(tmp_path, ("--upgrade",), overrides, str(bundle), PARENT)


@NOT_ROOT
def test_failing_parent_stat_refused(tmp_path):
    parent, bundle = _parent(tmp_path, 0o755)
    _home(tmp_path)
    overrides = _fake_stat(str(parent), "return 1")
    _assert_refused(tmp_path, ("--upgrade",), overrides, str(bundle), PARENT)


@NOT_ROOT
@pytest.mark.parametrize(("args", "extra"), RUN_MODES)
@pytest.mark.parametrize("kind", ["symlink-parent", "trailing-slash", "dotdot", "dot", "double"])
def test_non_canonical_path_refused(tmp_path, args, extra, kind):
    bundle = _bundle(tmp_path)
    _home(tmp_path, deploy=not extra, venv=not extra)
    if kind == "symlink-parent":
        (tmp_path / MARK).symlink_to(tmp_path)
        arg = f"{tmp_path}/{MARK}/bundle"
    elif kind == "trailing-slash":
        arg = f"{bundle}/"
    elif kind == "dotdot":
        (tmp_path / MARK).mkdir()
        arg = f"{tmp_path}/{MARK}/../bundle"
    elif kind == "dot":
        arg = f"{tmp_path}/./bundle"
    else:
        arg = f"{tmp_path}//bundle"
    _assert_refused(tmp_path, args, extra, arg, CANONICAL)


@NOT_ROOT
def test_last_component_symlink_message_unchanged(tmp_path):
    bundle = _bundle(tmp_path)
    _home(tmp_path)
    (tmp_path / MARK).symlink_to(bundle)
    _assert_refused(
        tmp_path,
        ("--upgrade",),
        "",
        str(tmp_path / MARK),
        "setup-runtime-user: --wheelhouse is a symlink; give the directory itself" + NOTHING,
    )


def _assert_accepted(tmp_path, bundle):
    home = _home(tmp_path)
    result, calls, _ = _run(tmp_path, ("--upgrade", "--wheelhouse", str(bundle)))
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    agent = _agent(calls, home)
    stage = _staged(agent, home)
    deploy = f"{home}/ostack-agent"
    assert _pip(agent, home) == [
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", "--no-index",
         "--find-links", stage, "--upgrade", f"{deploy}[osc,tui]"],
        [f"{home}/venv/bin/pip", "install", "--quiet", "--no-input", "--no-index",
         "--find-links", stage, "--force-reinstall", "--no-deps", deploy],
    ]  # fmt: skip
    assert _stage_leftovers(home) == []
    _assert_root_only_home_itself(calls, home)


@NOT_ROOT
@pytest.mark.parametrize("mode", [0o755, 0o700, 0o555, 0o1777, 0o1755])
def test_trusted_parent_accepted(tmp_path, mode):
    _, bundle = _parent(tmp_path, mode)
    _assert_accepted(tmp_path, bundle)


@NOT_ROOT
@pytest.mark.skipif(
    not os.path.isdir(SYSTEM_TMP)
    or os.path.islink(SYSTEM_TMP)
    or os.stat(SYSTEM_TMP).st_uid != 0
    or (os.stat(SYSTEM_TMP).st_mode & 0o7777) != 0o1777,
    reason="needs /tmp owned by root with mode 1777",
)
def test_root_sticky_tmp_parent_accepted(tmp_path):
    base = Path(tempfile.mkdtemp(prefix="ostack-wh-", dir=SYSTEM_TMP))
    try:
        bundle = _bundle(tmp_path, base=base)
        _assert_accepted(tmp_path, bundle)
    finally:
        shutil.rmtree(base)


@NOT_ROOT
def test_restore_owner_access_makes_read_only_tree_writable(tmp_path):
    parent, bundle = _parent(tmp_path, 0o755)
    inner = bundle / "inner"
    inner.mkdir()
    inner.chmod(0)
    bundle.chmod(0o500)
    parent.chmod(0o555)
    assert set(_not_owner_writable(tmp_path)) == {str(parent), str(bundle), str(inner)}
    _restore_owner_access(tmp_path)
    assert _not_owner_writable(tmp_path) == []
    (inner / "probe").write_text("x", encoding="utf-8")


@NOT_ROOT
def test_real_script_writable_parent_refused(tmp_path):
    _, bundle = _parent(tmp_path, 0o777)
    work = tmp_path / "work"
    work.mkdir()
    result = _run_real(["--upgrade", "--wheelhouse", str(bundle)], work)
    assert result.returncode == 1
    assert result.stderr == PARENT
    assert result.stdout == ""
    assert list(work.iterdir()) == []


@NOT_ROOT
def test_real_script_non_canonical_refused(tmp_path):
    bundle = _bundle(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    result = _run_real(["--wheelhouse", f"{bundle}/"], work)
    assert result.returncode == 1
    assert result.stderr == CANONICAL
    assert list(work.iterdir()) == []


def test_parent_check_text_in_script_and_readme():
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'real=$(realpath -e -- "$dir" 2>/dev/null) && [ "$real" = "$dir" ] ||\n' in text
    assert 'id=$(stat -c %u:%a -- "$path" 2>/dev/null) || return 1\n' in text
    flat_script = " ".join(text.replace('" \\\n', " ").replace('"', " ").split())
    for message in (CANONICAL, PARENT):
        body = message[len("setup-runtime-user: ") : -len(NOTHING)]
        assert " ".join(body.split()) in flat_script, body
    main = text[text.index("check_wheelhouse() {") :]
    main = main[: main.index("\n}\n")]
    assert main.index("realpath -e") < main.index("wheelhouse_parents_ok")
    assert main.index("wheelhouse_parents_ok") < main.index('sums="$dir/$WHEEL_SUMS"')
    flat = " ".join(_readme_section().split())
    for needle in (
        "`realpath -e`",
        "no symlink component, `.`, `..`, `//` or trailing `/`",
        "every parent directory from `/` down must be owned by root or by the user who runs"
        " `sudo` and not writable by group or others",
        "a sticky directory such as `/tmp` (mode 1777) is allowed",
        # The README quotes the start of the script's message.
        '"a parent directory of --wheelhouse is not owned by root or the invoking user"',
    ):
        assert needle in flat, needle
    assert "a parent directory of --wheelhouse is not owned by root or the invoking user" in PARENT


# --------------------------------------------------------------------------
# 6. Real script: usage errors (exit 2) and validation before the root check
# --------------------------------------------------------------------------


def _run_real(args, cwd):
    env = {
        "HOME": str(cwd),
        "TMPDIR": str(cwd),
        "PATH": "/usr/sbin:/usr/bin:/bin",
        "SUDO_UID": str(os.getuid()),
    }
    return subprocess.run(  # noqa: S603  # nosec B603 - fixed argv, no shell
        [BASH, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=env,
        cwd=str(cwd),
    )


TWICE = "setup-runtime-user: --wheelhouse given more than once\n"
NO_VALUE = "setup-runtime-user: --wheelhouse needs a value (see --help)\n"


@pytest.mark.parametrize(
    ("args", "stderr"),
    [
        (["--wheelhouse", f"/{MARK}", "--wheelhouse", f"/{MARK}"], TWICE),
        (["--upgrade", "--wheelhouse", f"/{MARK}", "--wheelhouse", f"/{MARK}"], TWICE),
        (["--wheelhouse"], NO_VALUE),
        (["--upgrade", "--wheelhouse"], NO_VALUE),
        (["--wheelhouse", ""], NO_VALUE),
        (["--wheelhouse", "", "--upgrade"], NO_VALUE),
        ([f"--wheelhouse=/{MARK}"], "setup-runtime-user: unknown argument (see --help)\n"),
    ],
)
def test_usage_errors_exit_2_not_echoed(tmp_path, args, stderr):
    work = tmp_path / "work"
    work.mkdir()
    result = _run_real(args, work)
    assert result.returncode == 2
    assert result.stderr == stderr
    assert result.stdout == ""
    assert MARK not in result.stderr
    assert list(work.iterdir()) == []


@NOT_ROOT
def test_real_script_relative_path_not_echoed(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    result = _run_real(["--upgrade", "--wheelhouse", MARK], work)
    assert result.returncode == 1
    assert result.stderr == (f"setup-runtime-user: --wheelhouse must be an absolute path{NOTHING}")
    assert MARK not in result.stdout + result.stderr
    assert list(work.iterdir()) == []


@NOT_ROOT
@pytest.mark.parametrize(
    "args",
    [
        [],
        ["--no-extras"],
        ["--claude-version", "stable"],
        ["--claude-binary", "{claude}"],
        ["--upgrade"],
        ["--upgrade", "--no-extras"],
        ["--upgrade", "--claude-version", "2.1.7"],
        ["--upgrade", "--claude-binary", "{claude}"],
    ],
)
def test_valid_bundle_accepted_with_every_option(tmp_path, args):
    """A valid bundle passes the checks; the real script then stops at the
    root check (exit 2) without any change."""
    bundle = _bundle(tmp_path)
    claude = tmp_path / "claude"
    claude.write_text("#!/bin/sh\n", encoding="utf-8")
    claude.chmod(0o755)
    work = tmp_path / "work"
    work.mkdir()
    argv = [a.format(claude=claude) for a in args]
    result = _run_real(["--wheelhouse", str(bundle), *argv], work)
    assert result.returncode == 2, result.stderr
    assert result.stderr == "setup-runtime-user: must be run as root; nothing was changed\n"
    result = _run_real([*argv, "--wheelhouse", str(bundle)], work)
    assert result.returncode == 2, result.stderr
    assert list(work.iterdir()) == []


# --------------------------------------------------------------------------
# 7. Script text: fixed template, help, header, README, CHANGELOG
# --------------------------------------------------------------------------


def test_stage_template_is_a_fixed_constant():
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'readonly WHEEL_STAGE_TEMPLATE="$AGENT_HOME/.ostack-agent.wheels.XXXXXX"\n' in text
    assert text.count("WHEEL_STAGE_TEMPLATE=") == 1
    assert "readonly WHEEL_CORE=(openstacksdk pyyaml typer setuptools wheel)\n" in text
    build = (ROOT / "runtime" / "build-wheelhouse.sh").read_text(encoding="utf-8")
    assert "readonly CORE=(openstacksdk pyyaml typer setuptools wheel)\n" in build
    # Root only streams the validated names; no shell, sha256sum as the agent.
    assert (
        'if ! { tar -C "$WHEELHOUSE" -cf - -- "$WHEEL_SUMS" "${WHEEL_NAMES[@]}" 2>/dev/null |\n'
    ) in text
    assert 'as_agent env -C "$tmp" sha256sum -c --strict --quiet -- "$WHEEL_SUMS"' in text
    assert "trap remove_wheel_stage EXIT\n" in text
    assert text.count("trap ") == 1


def test_validation_runs_before_root_check():
    text = SCRIPT.read_text(encoding="utf-8")
    main = text[text.index('parse_args "$@"\n') :]
    assert main.index("check_wheelhouse\n") < main.index('if [ "$(id -u)" -ne 0 ]; then')


def test_help_and_header_document_wheelhouse(tmp_path):
    result = _run_real(["--help"], tmp_path)
    assert result.returncode == 0
    lines = result.stdout.splitlines()
    assert lines[2] == "                             [--wheelhouse DIR]"
    assert lines[5] == "                             [--wheelhouse DIR]"
    help_text = " ".join(result.stdout.split())
    assert "--wheelhouse DIR install the Python packages offline from this bundle" in help_text
    assert "every pip gets --no-index --find-links" in help_text
    assert "verified against DIR/SHA256SUMS" in help_text
    header = []
    for line in SCRIPT.read_text(encoding="utf-8").splitlines()[1:]:
        if not line.startswith("#"):
            break
        header.append(line)
    text = " ".join(" ".join(header).replace("#", " ").split())
    for phrase in (
        "--wheelhouse DIR (first run and --upgrade)",
        '"--no-index --find-links <copy>"',
        ".ostack-agent.wheels.XXXXXX",
        "owned by root or the sudo caller (SUDO_UID)",
        '"sha256sum -c --strict"',
        "The copy is always removed by the agent",
        "A first run that keeps an existing venv runs no pip and stages nothing.",
        "Without --wheelhouse the pip commands are unchanged.",
    ):
        assert phrase in text, phrase


def _readme_section():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    start = text.index("#### Offline bundle: `make wheelhouse`")
    end = text.index("\n#", start + 1)
    return text[start:end]


def test_readme_documents_wheelhouse_install():
    section = _readme_section()
    flat = " ".join(section.split())
    assert "item 3d" not in section
    for needle in (
        "sudo runtime/setup-runtime-user.sh --wheelhouse /home/stack/ostack-agent-wheelhouse\n",
        "sudo runtime/setup-runtime-user.sh --upgrade \\\n"
        "    --wheelhouse /home/stack/ostack-agent-wheelhouse\n",
        "--no-index --find-links",
        "owned by root or by the user who runs `sudo`",
        "not writable by group or others",
        "sha256sum -c --strict",
        "wheelhouse: <N> wheels verified",
        "always removed",
    ):
        assert needle in section or needle in flat, needle


def test_changelog_mentions_wheelhouse_option():
    text = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = text[text.index("## [Unreleased]") : text.index("## [0.1.0]")]
    assert "--wheelhouse DIR" in unreleased
