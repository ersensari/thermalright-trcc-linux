"""Filesystem capacity as a sensor source.

Not hardware, but a dashboard wants "how full is this disk" next to its
temperature, and routing it through the same enumerator keeps one poll path and
one key namespace.  Deliberately excludes pseudo and package-image mounts
(tmpfs, overlay, squashfs/snap, /proc, /sys, /run) — they either report the same
RAM twice or are read-only images whose fullness means nothing.

Two mounts backed by the same device are BOTH kept: btrfs subvolumes (``/`` and
``/home`` here) are separate things a user tracks separately.
"""
from __future__ import annotations

import logging
import re
import shutil

from ...core.ports import FilesystemSource

log = logging.getLogger(__name__)

_GIB = 1024.0 ** 3

# Filesystem types that are not real capacity: RAM-backed, image-backed, or
# kernel bookkeeping.
_SKIP_FSTYPES = frozenset({
    "tmpfs", "devtmpfs", "ramfs", "squashfs", "overlay", "autofs", "proc",
    "sysfs", "devpts", "cgroup", "cgroup2", "pstore", "bpf", "tracefs",
    "debugfs", "configfs", "securityfs", "efivarfs", "fusectl", "mqueue",
    "hugetlbfs", "binfmt_misc", "nsfs", "rpc_pipefs",
})
_SKIP_PREFIXES = ("/snap", "/proc", "/sys", "/run", "/dev", "/var/snap")


def _slug(mountpoint: str) -> str:
    """'/' -> 'root'; '/var/lib/docker' -> 'var-lib-docker'."""
    if mountpoint == "/":
        return "root"
    return re.sub(r"-+", "-",
                  re.sub(r"[^a-z0-9]+", "-", mountpoint.strip().lower())).strip("-")


class PsutilFilesystem(FilesystemSource):
    """One mounted filesystem, measured with :func:`shutil.disk_usage`."""

    def __init__(self, mountpoint: str, fstype: str = "") -> None:
        self._mountpoint = mountpoint
        self._fstype = fstype

    @property
    def key(self) -> str:
        return _slug(self._mountpoint)

    @property
    def name(self) -> str:
        return self._mountpoint

    def usage(self) -> tuple[float, float, float] | None:
        try:
            u = shutil.disk_usage(self._mountpoint)
        except OSError as e:
            # An unmount between discovery and poll is normal, not exceptional.
            log.debug("PsutilFilesystem(%s): usage failed (%s)", self._mountpoint, e)
            return None
        return (u.used / _GIB, u.free / _GIB, u.total / _GIB)


def discover_filesystems() -> list[FilesystemSource]:
    """Every real mounted filesystem, root first then mountpoint order."""
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a hard dependency
        log.warning("discover_filesystems: psutil unavailable")
        return []

    found: list[FilesystemSource] = []
    for part in psutil.disk_partitions(all=False):
        if part.fstype in _SKIP_FSTYPES:
            continue
        if any(part.mountpoint.startswith(p) for p in _SKIP_PREFIXES):
            continue
        src = PsutilFilesystem(part.mountpoint, part.fstype)
        if src.usage() is None:
            continue
        found.append(src)
        log.debug("discover_filesystems: %s (%s) -> fs:%s:*",
                  part.mountpoint, part.fstype, src.key)

    # root first, then alphabetical: a stable order keeps theme keys stable
    found.sort(key=lambda s: (s.name != "/", s.name))
    log.info("discover_filesystems: %d mount(s)", len(found))
    return found
