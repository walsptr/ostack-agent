"""Locate the ``openstack`` binary (python-openstackclient) for the read tools.

This module only *resolves* the binary; it never runs it (``ostack os`` in a
later task does, through :func:`ostack_agent.readonly.check_openstack_argv`).

Resolution, done once per call and never through ``PATH``/``shutil.which``:

- ``openstack_cli`` in ``config.yaml`` (an absolute path) wins;
- otherwise ``<venv bin>/openstack``, the console script installed next to
  ``ostack`` by the ``[osc]`` extra (``pip install 'ostack-agent[osc]'``).

The result must be a regular file the current user can execute. When the
path is a symlink, the directory of its final target must not be writable by
group, other or the current user (a planted target could replace the
binary), and the resolved target is returned. Any failure raises
:class:`OscUnavailable` with one static line that never contains a path or
a config value.

Only the standard library is used, all file system calls are injectable for
tests, and neither the agent application modules nor the launcher are
imported (tests/test_osc.py checks the imports).
"""

import os
import stat
import sys
from typing import Callable, Optional

from ostack_agent.config import Config

OPENSTACK_BIN = "openstack"
UNAVAILABLE_MESSAGE = (
    "openstack CLI not available: install the [osc] extra "
    "(pip install 'ostack-agent[osc]') or set openstack_cli in config.yaml"
)
_WRITABLE_BY_OTHERS = stat.S_IWGRP | stat.S_IWOTH


class OscUnavailable(Exception):
    """The ``openstack`` binary cannot be used; ``str()`` is a static line."""

    def __init__(self) -> None:
        super().__init__(UNAVAILABLE_MESSAGE)


def default_venv_bin() -> str:
    """Directory of the running interpreter (the venv ``bin`` holding ``ostack``).

    Same rule as ``launcher.default_venv_bin`` (kept equal by a test; read
    tool modules do not import the launcher). No ``realpath``: in a venv
    ``sys.executable`` is a symlink into the venv ``bin``.
    """
    return os.path.dirname(sys.executable)


def _target_dir_is_safe(
    target: str,
    stat_fn: Callable[[str], os.stat_result],
    access_fn: Callable[[str, int], bool],
) -> bool:
    directory = os.path.dirname(target)
    st = stat_fn(directory)
    if not stat.S_ISDIR(st.st_mode) or st.st_mode & _WRITABLE_BY_OTHERS:
        return False
    return not access_fn(directory, os.W_OK)


def resolve_openstack(
    cfg: Config,
    *,
    venv_bin: Optional[str] = None,
    stat_fn: Callable[[str], os.stat_result] = os.stat,
    lstat_fn: Callable[[str], os.stat_result] = os.lstat,
    access_fn: Callable[[str, int], bool] = os.access,
    realpath_fn: Callable[[str], str] = os.path.realpath,
) -> str:
    """Absolute path of a usable ``openstack`` binary; raise :class:`OscUnavailable`."""
    if cfg.openstack_cli is not None:
        path = cfg.openstack_cli
    else:
        path = os.path.join(default_venv_bin() if venv_bin is None else venv_bin, OPENSTACK_BIN)
    try:
        if not isinstance(path, str) or not os.path.isabs(path) or "\x00" in path:
            raise OscUnavailable()
        if stat.S_ISLNK(lstat_fn(path).st_mode):
            path = realpath_fn(path)
            if not os.path.isabs(path) or not _target_dir_is_safe(path, stat_fn, access_fn):
                raise OscUnavailable()
        if not stat.S_ISREG(stat_fn(path).st_mode):
            raise OscUnavailable()
        if not access_fn(path, os.X_OK):
            raise OscUnavailable()
    except (OSError, ValueError):
        raise OscUnavailable() from None
    return path
