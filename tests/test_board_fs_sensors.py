"""Board temperature channels + filesystem capacity sources.

Both are local additions on top of 9.9.4 (see apply_local_sensors_patch.py).
Everything here is a pure unit test against fakes — no sysfs, no real mounts —
so it passes on any machine and in CI.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from trcc.adapters.sensors.filesystems import PsutilFilesystem, _slug as fs_slug
from trcc.adapters.sensors.hwmon import (
    HwmonBoardTemp,
    board_alias_keys,
    discover_board_temps,
    _slug as label_slug,
)


# ── slugs ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("label,expected", [
    ("System", "system"),
    ("CPU Socket", "cpu-socket"),
    ("VRM MOS", "vrm-mos"),
    ("M2_1", "m2-1"),
    ("PCIe x1", "pcie-x1"),
    ("  Spaced  Out  ", "spaced-out"),
])
def test_label_slug(label, expected):
    assert label_slug(label) == expected


@pytest.mark.parametrize("mount,expected", [
    ("/", "root"),
    ("/home", "home"),
    ("/var/lib/docker", "var-lib-docker"),
    ("/mnt/llm-models", "mnt-llm-models"),
])
def test_fs_slug(mount, expected):
    assert fs_slug(mount) == expected


# ── board temperature discovery ───────────────────────────────────────


class _FakeHwmon:
    """Minimal stand-in for HwmonDevice: a driver, a path, labelled temps."""

    def __init__(self, tmp_path: Path, driver: str, channels: dict[int, tuple[str, float | None]]):
        self.driver = driver
        self.path = tmp_path / driver
        self.path.mkdir(parents=True, exist_ok=True)
        self._channels = channels
        for idx, (label, _) in channels.items():
            (self.path / f"temp{idx}_label").write_text(label + "\n")

    def read_temp(self, idx: int = 1) -> float | None:
        entry = self._channels.get(idx)
        return None if entry is None else entry[1]


def test_discover_skips_non_superio_drivers(tmp_path):
    dev = _FakeHwmon(tmp_path, "k10temp", {1: ("Tctl", 55.0)})
    assert discover_board_temps([dev]) == []


def test_discover_returns_one_source_per_labelled_channel(tmp_path):
    dev = _FakeHwmon(tmp_path, "nct6686", {
        1: ("System", 42.0),
        2: ("VRM MOS", 33.5),
    })
    found = discover_board_temps([dev])
    assert {s.key for s in found} == {"system", "vrm-mos"}
    assert {s.name for s in found} == {"System", "VRM MOS"}
    assert dict((s.key, s.temp()) for s in found) == {"system": 42.0, "vrm-mos": 33.5}


def test_discover_drops_unpopulated_header_reading_zero(tmp_path):
    """A channel at exactly 0.0 is a header with nothing plugged in."""
    dev = _FakeHwmon(tmp_path, "nct6686", {
        1: ("CPU", 0.0),          # unpopulated on this board
        2: ("System", 42.0),
    })
    assert [s.key for s in discover_board_temps([dev])] == ["system"]


def test_discover_drops_unreadable_channel(tmp_path):
    dev = _FakeHwmon(tmp_path, "nct6686", {1: ("System", None)})
    assert discover_board_temps([dev]) == []


def test_discover_keeps_a_channel_pinned_high(tmp_path):
    """Deliberate: a floating input and a hot chipset are indistinguishable."""
    dev = _FakeHwmon(tmp_path, "nct6686", {1: ("PCIe x1", 86.0)})
    assert [s.key for s in discover_board_temps([dev])] == ["pcie-x1"]


# ── alias resolution ──────────────────────────────────────────────────


class _Src(HwmonBoardTemp):
    def __init__(self, label: str, value: float) -> None:  # noqa: D107
        self._label = label
        self._value = value

    @property
    def key(self) -> str:
        return label_slug(self._label)

    @property
    def name(self) -> str:
        return self._label

    def temp(self) -> float | None:
        return self._value


def test_board_alias_resolves_system():
    assert board_alias_keys([_Src("System", 42.0)]) == {"board:temp": "system"}


def test_case_alias_resolves_tsensor():
    aliases = board_alias_keys([_Src("T_SENSOR", 21.0)])
    assert aliases == {"case:temp": "t-sensor"}


def test_aliases_empty_when_board_mislabels_the_probe():
    """This machine's case: the T_SENSOR header reports as 'CPU Socket', so
    case:temp cannot resolve and callers must address board:cpu-socket:temp."""
    aliases = board_alias_keys([_Src("System", 42.0), _Src("CPU Socket", 21.0)])
    assert aliases == {"board:temp": "system"}
    assert "case:temp" not in aliases


# ── filesystem source ─────────────────────────────────────────────────


def test_filesystem_usage_returns_gib_triple(tmp_path):
    fs = PsutilFilesystem(str(tmp_path))
    used, free, total = fs.usage()
    assert total > 0
    assert used + free <= total * 1.05          # reserved blocks, not exact
    assert fs.name == str(tmp_path)


def test_filesystem_usage_is_none_for_missing_mount():
    fs = PsutilFilesystem("/definitely/not/mounted/xyzzy")
    assert fs.usage() is None


# ── presentation-time scaling on a metric element ─────────────────────
# A format spec can round but not convert, so scale/divisor live on the element.
# Real driver: a case fan hub sums six tachometers into one channel (6417 RPM is
# six fans at ~1070), and MB readings a panel wants in GB.

class _Surface:
    """Captures what draw_text was asked to render."""

    def __init__(self) -> None:
        self.drawn: list[str] = []


class _Renderer:
    """Fake renderer. `render()` draws onto a surface it asks us to CREATE, not
    onto the base it was handed, so the created one is what the test inspects."""

    def __init__(self) -> None:
        self.overlay: _Surface | None = None

    def surface_size(self, _s):
        return (480, 480)

    def create_surface(self, _w, _h):
        self.overlay = _Surface()
        return self.overlay

    def draw_text(self, surface, x, y, text, color, size, bold=False, italic=False):
        surface.drawn.append(text)

    def composite(self, base, _overlay, position=(0, 0), mask=False):
        return base


def _render_one(element: dict, sensors: dict[str, float]) -> list[str]:
    from trcc.services.overlay import OverlayService
    r = _Renderer()
    OverlayService(r).render(_Surface(),
                            {"overlay_enabled": True, "elements": [element]},
                            sensors)
    assert r.overlay is not None, "render() never created an overlay surface"
    return r.overlay.drawn


def _fan_element(**extra) -> dict:
    el = {"id": "el_0", "type": "metric", "x": 100, "y": 100, "size": 18,
          "color": "#ffffff", "metric": "fan:hub:rpm", "format": "{value:.0f}",
          "show_unit": False}
    el.update(extra)
    return el


def test_divisor_splits_a_summed_fan_hub_tach():
    assert _render_one(_fan_element(divisor=6), {"fan:hub:rpm": 6417.0}) == ["1070"]


def test_no_divisor_leaves_the_raw_reading():
    assert _render_one(_fan_element(), {"fan:hub:rpm": 6417.0}) == ["6417"]


def test_scale_multiplies():
    assert _render_one(_fan_element(scale=2), {"fan:hub:rpm": 500.0}) == ["1000"]


def test_scale_and_divisor_compose():
    assert _render_one(_fan_element(scale=3, divisor=6),
                       {"fan:hub:rpm": 600.0}) == ["300"]


def test_divisor_zero_is_ignored_not_a_crash():
    assert _render_one(_fan_element(divisor=0), {"fan:hub:rpm": 900.0}) == ["900"]


def test_non_numeric_scale_is_ignored():
    assert _render_one(_fan_element(divisor="six"), {"fan:hub:rpm": 900.0}) == ["900"]


def test_mb_to_gb_via_divisor():
    el = {"id": "el_0", "type": "metric", "x": 0, "y": 0, "size": 12,
          "color": "#fff", "metric": "memory:used", "format": "{value:.1f} GB",
          "show_unit": False, "divisor": 1024}
    assert _render_one(el, {"memory:used": 15881.9}) == ["15.5 GB"]
