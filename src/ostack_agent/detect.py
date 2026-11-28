"""Platform detection (config always wins).

Only local, read-only markers are used: no network, no ssh, no subprocess.
For now the only marker is RHOSP's ``/etc/rhosp-release``; RHOSO (M4) and
kolla (M5) are never detected and resolve to ``unknown`` unless set in
config.yaml.

The marker path is a constant: it cannot be changed through environment
variables or CLI arguments. Its content is never shown as-is; only the
version captured by :data:`RHOSP_RELEASE_RE` is reported.
"""

import os
import re
import stat
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from ostack_agent.config import Config

RHOSP_RELEASE_PATH = "/etc/rhosp-release"
MAX_RELEASE_BYTES = 256
RHOSP_RELEASE_RE = re.compile(r"Red Hat OpenStack Platform release (\d{1,2}\.\d{1,2})\b")

UNKNOWN = "unknown"
SOURCE_CONFIG = "config"
SOURCE_DETECTED = "detected"
SOURCE_NONE = "none"


@dataclass(frozen=True)
class Detection:
    """Detected platform.

    ``platform`` is one of rhosp, rhoso, kolla, unknown; ``source`` is one of
    config, detected, none; ``evidence`` lists the marker paths that matched.
    """

    platform: str
    source: str
    version: Optional[str] = None
    evidence: Tuple[str, ...] = ()


def read_release(path: str) -> Optional[bytes]:
    """First MAX_RELEASE_BYTES bytes of a regular file, or None.

    Symlinks are followed (the marker is a root-owned system file); anything
    that is not a regular file (directory, FIFO, device) is ignored, and
    ``O_NONBLOCK`` keeps a FIFO from blocking the open.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        return os.read(fd, MAX_RELEASE_BYTES)
    except OSError:
        return None
    finally:
        os.close(fd)


def parse_rhosp_release(data: Optional[bytes]) -> Optional[str]:
    """RHOSP version (e.g. "17.1") from the marker content, or None.

    Only the first line is used. Binary or non-ASCII content, a first line
    that does not fit in MAX_RELEASE_BYTES, and text that does not start
    with the expected release string are rejected.
    """
    if not data:
        return None
    data = data[:MAX_RELEASE_BYTES]
    line, newline, _ = data.partition(b"\n")
    if not newline and len(data) >= MAX_RELEASE_BYTES:
        return None  # first line longer than the read limit
    try:
        text = line.decode("ascii")
    except UnicodeDecodeError:
        return None
    text = text.rstrip("\r")
    if not text.isprintable():
        return None  # control characters, NUL, ...
    match = RHOSP_RELEASE_RE.match(text)
    return match.group(1) if match else None


def detect(
    cfg: Config,
    read_file: Callable[[str], Optional[bytes]] = read_release,
    exists: Callable[[str], bool] = os.path.exists,
) -> Detection:
    """Resolve the platform: config.yaml first, then local markers."""
    if cfg.platform != "auto":
        return Detection(platform=cfg.platform, source=SOURCE_CONFIG)
    version = _rhosp_version(read_file, exists)
    if version is not None:
        return Detection(
            platform="rhosp",
            source=SOURCE_DETECTED,
            version=version,
            evidence=(RHOSP_RELEASE_PATH,),
        )
    return Detection(platform=UNKNOWN, source=SOURCE_NONE)


def _rhosp_version(
    read_file: Callable[[str], Optional[bytes]], exists: Callable[[str], bool]
) -> Optional[str]:
    try:
        if not exists(RHOSP_RELEASE_PATH):
            return None
        data = read_file(RHOSP_RELEASE_PATH)
    except (OSError, ValueError):
        return None
    if not isinstance(data, bytes):
        return None
    return parse_rhosp_release(data)


def major_version(version: Optional[str]) -> Optional[str]:
    """Major part of a "X.Y" version string, or None."""
    if not version:
        return None
    return version.split(".", 1)[0]
