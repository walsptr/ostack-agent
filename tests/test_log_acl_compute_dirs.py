"""Log ACLs on the compute-only directories `libvirt/` and `openvswitch/`.

M5.4 item 4d: install.yml (step 5) grants `rX` and default `rX` on them,
skips them when they are missing (controllers) or symlinked, and
uninstall.yml removes the `ostack-ro` entries again. The tasks run for real
on a tmp tree with setfacl/getfacl (skipped without ansible.posix or ACL
support), with the current user standing in for `ostack-ro`.
"""

import os
import pwd
import shutil
from pathlib import Path
from typing import Dict, List

from tests import test_install_playbook as inst
from tests import test_uninstall_playbook as uninst

COMPUTE_DIRS = ("libvirt", "openvswitch")


def test_compute_dirs_are_in_the_acl_list() -> None:
    dirs = inst._vars()["ostack_log_dirs"]
    assert dirs == [
        "nova",
        "placement",
        "neutron",
        "keystone",
        "glance",
        "cinder",
        "libvirt",
        "openvswitch",
    ]


def _me() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _reset_root(root: Path) -> None:
    """Empties the log root built by inst._acl_run_setup (symlinks unlinked)."""
    for child in root.iterdir():
        if child.is_symlink() or not child.is_dir():
            child.unlink()
        else:
            shutil.rmtree(str(child))


def _write(path: Path, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("log\n", encoding="utf-8")
    path.chmod(mode)


def _compute_tree(root: Path) -> Dict[str, Path]:
    _write(root / "nova" / "nova-compute.log")
    _write(root / "libvirt" / "virtqemud.log")
    _write(root / "libvirt" / "qemu" / "instance-00000001.log", 0o640)
    _write(root / "openvswitch" / "ovn-controller.log")
    for path in (root / "nova", root / "libvirt", root / "libvirt" / "qemu", root / "openvswitch"):
        path.chmod(0o755)
    return {
        "libvirt": root / "libvirt",
        "qemu": root / "libvirt" / "qemu",
        "openvswitch": root / "openvswitch",
    }


def _access(path: Path) -> List[str]:
    return [e for e in inst._entries(path) if not e.startswith("default:")]


def _default(path: Path) -> List[str]:
    return [e for e in inst._entries(path) if e.startswith("default:")]


def test_install_grants_rx_on_libvirt_and_openvswitch_and_uninstall_removes_it(
    tmp_path: Path,
) -> None:
    me = _me()
    t, argv, env = inst._acl_run_setup(tmp_path, me)
    _reset_root(t["root"])
    c = _compute_tree(t["root"])
    named = f"user:{me}:"

    granted = inst._run(argv, env)
    assert granted.returncode == 0, granted.stdout + granted.stderr
    for name in ("libvirt", "qemu", "openvswitch"):
        assert named + "r-x" in _access(c[name]), name
        assert "default:" + named + "r-x" in _default(c[name]), name
    for path in (
        c["libvirt"] / "virtqemud.log",
        c["qemu"] / "instance-00000001.log",
        c["openvswitch"] / "ovn-controller.log",
    ):
        assert named + "r--" in _access(path), path
        assert _default(path) == []
    # A file created later (log rotation) inherits the default ACL: entry
    # r-x, masked to an effective r-- by the file mode.
    _write(c["libvirt"] / "virtqemud.log.new", 0o644)
    rotated = _access(c["libvirt"] / "virtqemud.log.new")
    assert named + "r-x" in rotated and "mask::r--" in rotated, rotated

    run = inst._sshd_run(
        tmp_path, uninst._acl_slice(), {"ostack_log_root": str(t["root"]), "ostack_ro_user": me}
    )
    removed = run()
    assert removed.returncode == 0, removed.stdout + removed.stderr
    assert inst._changed(removed.stdout) > 0, removed.stdout
    for name in COMPUTE_DIRS:
        for dirpath, dirnames, filenames in os.walk(str(t["root"] / name)):
            for entry in [""] + dirnames + filenames:
                path = Path(dirpath) / entry if entry else Path(dirpath)
                entries = inst._entries(path)
                assert not any(e.startswith((named, "default:" + named)) for e in entries), path


def test_install_skips_missing_compute_dirs(tmp_path: Path) -> None:
    # A controller has neither libvirt/ nor openvswitch/: nothing is created.
    me = _me()
    t, argv, env = inst._acl_run_setup(tmp_path, me)
    _reset_root(t["root"])
    _write(t["root"] / "nova" / "nova-api.log")
    (t["root"] / "nova").chmod(0o755)

    result = inst._run(argv, env)
    assert result.returncode == 0, result.stdout + result.stderr
    for name in COMPUTE_DIRS:
        path = t["root"] / name
        assert not path.exists() and not path.is_symlink(), name
    assert f"user:{me}:r-x" in _access(t["root"] / "nova")


def test_install_skips_a_symlinked_libvirt_dir(tmp_path: Path) -> None:
    me = _me()
    t, argv, env = inst._acl_run_setup(tmp_path, me)
    _reset_root(t["root"])
    outside = tmp_path / "elsewhere"
    _write(outside / "virtqemud.log")
    outside.chmod(0o755)
    (t["root"] / "libvirt").symlink_to(outside, target_is_directory=True)
    _write(t["root"] / "openvswitch" / "ovn-controller.log")
    (t["root"] / "openvswitch").chmod(0o755)
    outside_before = inst._getfacl(outside)

    result = inst._run(argv, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (t["root"] / "libvirt").is_symlink()
    assert inst._getfacl(outside) == outside_before
    named = f"user:{me}:"
    for path in (outside, outside / "virtqemud.log"):
        assert not any(e.startswith(named) for e in inst._entries(path)), path
    assert named + "r-x" in _access(t["root"] / "openvswitch")
