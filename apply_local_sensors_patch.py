#!/usr/bin/env python3
"""Adds motherboard temperature channels and filesystem capacity sensors.

WHY
---
TRCC 9.9.4 exposes 90 sensor keys, and three things a desktop LCD dashboard
wants are not among them:

  1. Super-I/O board temperatures. `lm-sensors` reads seven channels off this
     board's nct6686 (System, VRM MOS, PCH, CPU Socket, PCIe x1, M2_1), and the
     T_SENSOR header a user physically installs lands on one of them — but the
     hwmon adapter only mines CPU, GPU, fan, disk and DRAM nodes, so none of it
     reaches a theme.
  2. Per-drive temperature. `discover_disk_temp` already builds one DiskSource
     per drive, then the aggregator deliberately folds them to the hottest
     (`disk:temp`) because the legacy model carried a single slot. The
     per-drive values are computed and thrown away.
  3. Filesystem capacity. No source of any kind: nothing reports how full a
     mount is, so a STORAGE panel has nothing to draw.

WHAT THIS ADDS
--------------
    board:<slug>:temp     every Super-I/O temp channel, e.g. board:system:temp,
                          board:cpu-socket:temp, board:pch:temp
    board:temp            convenience alias for the channel labelled System/SYSTIN
    case:temp             convenience alias for a channel labelled
                          T_SENSOR / ambient / temp_sensor
    disk:<i>:temp         per-drive, alongside the existing hottest-wins disk:temp
    fs:<slug>:used_gb     per-mount capacity, plus free_gb / total_gb / percent

A NOTE ON THE ALIASES
---------------------
Boards lie about these labels. On this ASRock X870 Taichi Creator the physical
T_SENSOR header reports as "CPU Socket" (21 °C with the probe in free air
between the GPUs, while the channel actually named "System" reads 42 °C because
it is a sensor on the PCB). So `case:temp` will NOT resolve here — the honest
key to use is `board:cpu-socket:temp`. Every channel is exposed individually for
exactly this reason: guessing which label means "case air" is not portable, but
addressing a channel by its own name always works.

Channels reading exactly 0.0 are dropped as unpopulated headers (this board's
"CPU" channel is one). A channel pinned near full scale is NOT filtered — this
board's "PCIe x1" sits at 84-85 °C regardless of GPU load, which looks like a
floating input, but that cannot be told from a genuinely hot chipset
programmatically. Judge it from the reading.

Idempotent: re-running detects the marker and stops.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src" / "trcc"
MARKER = "local-board-fs-sensors"

# ══ 1. core/ports.py — two new source protocols ═══════════════════════

PORTS_ANCHOR = '''# =========================================================================
# SensorEnumerator — the aggregate: composes one CPU + one memory + N GPUs + N fans
# ========================================================================='''

PORTS_ADD = '''# ── Motherboard temperature + filesystem capacity ────────────────────
# >>> ''' + MARKER + '''


class BoardTempSource(ABC):
    """One motherboard temperature channel on a Super-I/O chip.

    Distinct from :class:`DiskSource` / :class:`DramSource`, which fold to a
    single hottest value: board channels measure unrelated things (PCB near the
    chipset, VRM, an M.2 slot, a user-installed T_SENSOR probe), so folding them
    would be meaningless.  Each is addressed by its own key and the aggregator
    additionally aliases the two conventional roles into ``board:temp`` and
    ``case:temp`` when a label identifies them.
    """

    @property
    @abstractmethod
    def key(self) -> str:
        """Slug of the channel label, e.g. 'system', 'cpu-socket', 'pch'."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Raw label as the chip reports it, e.g. 'CPU Socket'."""

    @abstractmethod
    def temp(self) -> float | None:
        """Current temperature in °C, or None."""


class FilesystemSource(ABC):
    """One mounted filesystem's capacity.

    Capacity is not a hardware sensor, but a dashboard treats it like one, and
    routing it through the same enumerator keeps a single poll path and a single
    key namespace.
    """

    @property
    @abstractmethod
    def key(self) -> str:
        """Slug of the mountpoint, e.g. 'root', 'var-lib-docker'."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Mountpoint as mounted, e.g. '/var/lib/docker'."""

    @abstractmethod
    def usage(self) -> tuple[float, float, float] | None:
        """``(used_gb, free_gb, total_gb)``, or None when the mount is gone."""


'''

# ══ 2. hwmon.py — discover the Super-I/O channels ═════════════════════

HWMON_ANCHOR = '''# ── Memory channel clock (DDR5 SPD, rootless one-shot) ───────────────'''

HWMON_ADD = '''# ── Motherboard temperature channels (Super-I/O) ─────────────────────
# >>> ''' + MARKER + '''

# Super-I/O / embedded-controller drivers that expose labelled board channels.
# These are the chips that carry the T_SENSOR header, so they are also the only
# place a user-installed probe can appear.
_BOARD_DRIVERS = (
    "nct6683", "nct6686", "nct6687", "nct6775", "nct6779", "nct6791",
    "nct6792", "nct6793", "nct6795", "nct6796", "nct6797", "nct6798",
    "it87", "it8620", "it8628", "it8686", "it8688", "it8792",
)

# Labels that conventionally mean "the PCB's own ambient sensor".
_BOARD_ALIAS_LABELS = ("system", "systin", "mainboard", "motherboard")
# Labels that conventionally mean "a probe measuring air".
_CASE_ALIAS_LABELS = ("t_sensor", "tsensor", "temp_sensor", "ambient", "case")


def _slug(text: str) -> str:
    """'CPU Socket' -> 'cpu-socket'.  Stable, lowercase, theme-safe."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.strip().lower())).strip("-")


class HwmonBoardTemp(BoardTempSource):
    """One labelled ``tempN`` channel on a Super-I/O hwmon node."""

    def __init__(self, hwmon: HwmonDevice, idx: int, label: str) -> None:
        self._hwmon = hwmon
        self._idx = idx
        self._label = label

    @property
    def key(self) -> str:
        return _slug(self._label)

    @property
    def name(self) -> str:
        return self._label

    def temp(self) -> float | None:
        return self._hwmon.read_temp(self._idx)


def discover_board_temps(devices: list[HwmonDevice]) -> list[BoardTempSource]:
    """Every labelled temp channel on a Super-I/O node, minus dead headers.

    A channel reading exactly 0.0 is an unpopulated header (this board's "CPU"
    channel is one) and is dropped — a real sensor sitting at precisely 0.0 °C
    is not a case worth keeping a dead row for.  A channel pinned near full
    scale is deliberately NOT filtered: it may be a floating input or a
    genuinely hot chipset, and nothing in sysfs distinguishes them.
    """
    log.info("discover_board_temps: devices=%d", len(devices))
    found: list[BoardTempSource] = []
    for dev in devices:
        if dev.driver not in _BOARD_DRIVERS:
            continue
        for label_path in sorted(dev.path.glob("temp*_label")):
            m = re.fullmatch(r"temp(\\d+)_label", label_path.name)
            if m is None:
                continue
            idx = int(m.group(1))
            label = (_read_text(label_path) or "").strip()
            if not label:
                continue
            value = dev.read_temp(idx)
            if value is None:
                log.debug("discover_board_temps: %s temp%d (%s) unreadable — skip",
                          dev.driver, idx, label)
                continue
            if value == 0.0:
                log.debug("discover_board_temps: %s temp%d (%s) reads 0.0 — "
                          "unpopulated header, skip", dev.driver, idx, label)
                continue
            found.append(HwmonBoardTemp(dev, idx, label))
            log.debug("discover_board_temps: %s temp%d -> board:%s:temp (%.1f C)",
                      dev.driver, idx, _slug(label), value)
    log.info("discover_board_temps: %d channel(s)", len(found))
    return found


def board_alias_keys(sources: list[BoardTempSource]) -> dict[str, str]:
    """Map ``board:temp`` / ``case:temp`` onto whichever channels claim them.

    Returns ``{alias_key: source_key}`` for the aliases that resolve.  Boards
    mislabel these channels often enough that callers must tolerate an empty
    result and fall back to addressing a channel by its own key.
    """
    aliases: dict[str, str] = {}
    for src in sources:
        low = src.name.strip().lower()
        if "board:temp" not in aliases and low in _BOARD_ALIAS_LABELS:
            aliases["board:temp"] = src.key
        if "case:temp" not in aliases and low in _CASE_ALIAS_LABELS:
            aliases["case:temp"] = src.key
    log.info("board_alias_keys: %s", aliases or "none resolved")
    return aliases


'''

# ══ 3. new module: filesystem capacity ════════════════════════════════

FS_MODULE = '''"""Filesystem capacity as a sensor source.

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
'''

# ══ 4. aggregator.py wiring ═══════════════════════════════════════════

AGG_EDITS = [
    # imports
    ("    discover_disk_temp,\n",
     "    discover_board_temps,\n    discover_disk_temp,\n"),
    ("from .nvml import discover_nvidia_gpus\n",
     "from .filesystems import discover_filesystems\n"
     "from .hwmon import board_alias_keys\n"
     "from .nvml import discover_nvidia_gpus\n"),
    # constructor params
    ("                 dram: list[DramSource] | None = None,\n",
     "                 dram: list[DramSource] | None = None,\n"
     "                 board: list[BoardTempSource] | None = None,\n"
     "                 filesystems: list[FilesystemSource] | None = None,\n"),
    ("        self._dram: list[DramSource] = dram or []\n",
     "        self._dram: list[DramSource] = dram or []\n"
     "        # >>> " + MARKER + "\n"
     "        self._board: list[BoardTempSource] = board or []\n"
     "        self._filesystems: list[FilesystemSource] = filesystems or []\n"
     "        # board:temp / case:temp resolve only when a channel label claims\n"
     "        # them; boards mislabel often, so an empty map is normal.\n"
     "        self._board_aliases = board_alias_keys(self._board)\n"),
    # per-disk temps + board + filesystem storage
    ('        if disk_temps:\n            _store(r, "disk:temp", max(disk_temps))\n',
     '        if disk_temps:\n'
     '            _store(r, "disk:temp", max(disk_temps))\n'
     '        # >>> ' + MARKER + ' — the per-drive values were already read\n'
     '        # above and discarded by the fold; publish them too.\n'
     '        for i, disk in enumerate(self._disks):\n'
     '            _store(r, f"disk:{i}:temp",\n'
     '                   self._read(disk.temp, f"disk:{i}:temp"))\n'),
]

AGG_POLL_ANCHOR = "        # IO + time\n"
AGG_POLL_ADD = '''        # >>> ''' + MARKER + '''
        # Board channels: each addressed by its own slug, because they measure
        # unrelated things (PCB, VRM, an M.2 slot, a user T_SENSOR probe) and
        # folding them to one value would be meaningless.
        board_by_key: dict[str, float] = {}
        for src in self._board:
            value = self._read(src.temp, f"board:{src.key}:temp")
            if value is not None:
                board_by_key[src.key] = value
                _store(r, f"board:{src.key}:temp", value)
        for alias, src_key in self._board_aliases.items():
            if src_key in board_by_key:
                _store(r, alias, board_by_key[src_key])

        # Filesystem capacity — one poll per mount, three keys plus percent.
        for fs in self._filesystems:
            usage = self._read(fs.usage, f"fs:{fs.key}")
            if usage is None:
                continue
            used_gb, free_gb, total_gb = usage
            _store(r, f"fs:{fs.key}:used_gb", used_gb)
            _store(r, f"fs:{fs.key}:free_gb", free_gb)
            _store(r, f"fs:{fs.key}:total_gb", total_gb)
            if total_gb > 0:
                _store(r, f"fs:{fs.key}:percent", 100.0 * used_gb / total_gb)

'''

AGG_DESCRIBE_ANCHOR = ("        for key, cat, unit in _io_keys() + _time_keys():\n")
AGG_DESCRIBE_ADD = '''        # >>> ''' + MARKER + '''
        for i, disk in enumerate(self._disks):
            readings.append(SensorReading(
                sensor_id=f"disk:{i}:temp", category="temperature",
                value=current.get(f"disk:{i}:temp", 0.0), unit="°C",
                label=disk.name,
            ))
        for src in self._board:
            readings.append(SensorReading(
                sensor_id=f"board:{src.key}:temp", category="temperature",
                value=current.get(f"board:{src.key}:temp", 0.0), unit="°C",
                label=src.name,
            ))
        for alias in self._board_aliases:
            readings.append(SensorReading(
                sensor_id=alias, category="temperature",
                value=current.get(alias, 0.0), unit="°C",
            ))
        for fs in self._filesystems:
            for suffix, unit in (("used_gb", "GB"), ("free_gb", "GB"),
                                 ("total_gb", "GB"), ("percent", "%")):
                readings.append(SensorReading(
                    sensor_id=f"fs:{fs.key}:{suffix}", category="storage",
                    value=current.get(f"fs:{fs.key}:{suffix}", 0.0), unit=unit,
                    label=fs.name,
                ))

'''

AGG_FACTORY_EDITS = [
    ("    dram = discover_dram_temp(hwmon_devices)\n",
     "    dram = discover_dram_temp(hwmon_devices)\n"
     "    board = discover_board_temps(hwmon_devices)\n"
     "    filesystems = discover_filesystems()\n"),
    ('''    log.info("Linux sensors: cpu_temp=%s, gpus=%d, fans=%d, disks=%d, dram=%d, "
             "mem_clock=%s",
             "yes" if cpu.temp() is not None else "no",
             len(gpus), len(fans), len(disks), len(dram), spd_clock.clock())
    return BaselineSensors(cpu=cpu, memory=PsutilMemory(),
                           gpus=gpus, fans=fans, disks=disks, dram=dram,
                           spd_clock=spd_clock)''',
     '''    log.info("Linux sensors: cpu_temp=%s, gpus=%d, fans=%d, disks=%d, dram=%d, "
             "board=%d, fs=%d, mem_clock=%s",
             "yes" if cpu.temp() is not None else "no",
             len(gpus), len(fans), len(disks), len(dram), len(board),
             len(filesystems), spd_clock.clock())
    return BaselineSensors(cpu=cpu, memory=PsutilMemory(),
                           gpus=gpus, fans=fans, disks=disks, dram=dram,
                           board=board, filesystems=filesystems,
                           spd_clock=spd_clock)'''),
]


def patch(path: Path, edits: list[tuple[str, str]]) -> None:
    text = path.read_text()
    for old, new in edits:
        if new in text:
            continue
        if old not in text:
            raise SystemExit(f"anchor not found in {path.name}:\n  {old[:70]!r}")
        text = text.replace(old, new, 1)
    path.write_text(text)
    print(f"  patched {path.relative_to(ROOT)}")


def main() -> int:
    ports = SRC / "core" / "ports.py"
    hwmon = SRC / "adapters" / "sensors" / "hwmon.py"
    agg = SRC / "adapters" / "sensors" / "aggregator.py"
    fs_mod = SRC / "adapters" / "sensors" / "filesystems.py"

    if MARKER in agg.read_text():
        print("already patched — nothing to do")
        return 0

    print("applying:")
    patch(ports, [(PORTS_ANCHOR, PORTS_ADD + PORTS_ANCHOR)])

    # hwmon needs `re` and the new ABC
    htext = hwmon.read_text()
    if "\nimport re\n" not in htext:
        htext = htext.replace("import logging\n", "import logging\nimport re\n", 1)
    htext = htext.replace(
        "from ...core.ports import (", "from ...core.ports import (\n    BoardTempSource,", 1)
    hwmon.write_text(htext)
    patch(hwmon, [(HWMON_ANCHOR, HWMON_ADD + HWMON_ANCHOR)])

    fs_mod.write_text(FS_MODULE)
    print(f"  created {fs_mod.relative_to(ROOT)}")

    atext = agg.read_text()
    atext = atext.replace(
        "from ...core.ports import (", "from ...core.ports import (\n    BoardTempSource,\n    FilesystemSource,", 1)
    agg.write_text(atext)
    patch(agg, AGG_EDITS
          + [(AGG_POLL_ANCHOR, AGG_POLL_ADD + AGG_POLL_ANCHOR)]
          + [(AGG_DESCRIBE_ANCHOR, AGG_DESCRIBE_ADD + AGG_DESCRIBE_ANCHOR)]
          + AGG_FACTORY_EDITS)

    print("\nsyntax check:")
    for f in (ports, hwmon, agg, fs_mod):
        r = subprocess.run([sys.executable, "-m", "py_compile", str(f)],
                           capture_output=True, text=True)
        print(f"  {f.name:16} {'ok' if r.returncode == 0 else 'FAIL: ' + r.stderr[:200]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
