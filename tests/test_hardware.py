"""Tests for best-effort hardware detection and disk guardrails."""

from __future__ import annotations

import json
import shutil
from collections import namedtuple

import pytest

import core.hardware as hw
from core.disk_guard import DiskGuard, DiskSpaceError
from core.hardware import HardwareInfo, detect_hardware, format_report

_Usage = namedtuple("usage", "total used free")
_GIB = 1024**3


# ---------------------------------------------------------------------------
# hardware detection
# ---------------------------------------------------------------------------
def test_injected_values_are_preserved_and_tier_resolved() -> None:
    info = detect_hardware(
        ram_gb=32.0,
        vram_mb=8188.0,
        gpu_name="NVIDIA GeForce RTX 4060 Laptop GPU",
        disk_free_gb=182.4,
    )
    assert info.ram_gb == 32.0
    assert info.vram_mb == 8188.0
    assert info.gpu_name == "NVIDIA GeForce RTX 4060 Laptop GPU"
    assert info.primary_disk_free_gb == 182.4
    assert info.detected_tier == "tier_2_32gb_8vram"
    assert info.cpu_threads >= 1
    assert info.os_name
    assert info.os_version


@pytest.mark.parametrize(
    ("ram", "vram", "tier"),
    [
        (8.0, 4096.0, "tier_1_16gb_8vram"),
        (16.0, 8192.0, "tier_1_16gb_8vram"),
        (32.0, 8192.0, "tier_2_32gb_8vram"),
        (64.0, 16384.0, "tier_3_64gb_desktop"),
    ],
)
def test_tier_resolution(ram: float, vram: float, tier: str) -> None:
    info = detect_hardware(ram_gb=ram, vram_mb=vram, gpu_name="gpu", disk_free_gb=100.0)
    assert info.detected_tier == tier


def test_unknown_gpu_is_labelled() -> None:
    info = detect_hardware(ram_gb=16.0, vram_mb=0.0, disk_free_gb=50.0)
    assert info.gpu_name == "unknown"
    assert info.vram_mb == 0.0


def test_detect_hardware_never_raises_without_probes() -> None:
    info = detect_hardware(ram_gb=16.0, vram_mb=8192.0, gpu_name="gpu", disk_free_gb=80.0)
    assert isinstance(info, HardwareInfo)
    assert info.notes == ()


def test_gpu_probe_failure_is_recorded_as_note(monkeypatch) -> None:
    def boom() -> tuple[str, float]:
        raise FileNotFoundError("nvidia-smi is not on PATH")

    monkeypatch.setattr(hw, "_probe_gpu", boom)
    info = detect_hardware(ram_gb=16.0, disk_free_gb=80.0)
    assert any("GPU probe unavailable" in note for note in info.notes)
    assert info.vram_mb == 0.0
    assert info.detected_tier == "tier_1_16gb_8vram"


def test_disk_probe_failure_is_recorded(monkeypatch) -> None:
    def boom(_path: str) -> _Usage:
        raise OSError("drive went away")

    monkeypatch.setattr(hw.shutil, "disk_usage", boom)
    info = detect_hardware(ram_gb=16.0, vram_mb=8192.0, gpu_name="gpu")
    assert info.primary_disk_free_gb is None
    assert any("disk probe failed" in note for note in info.notes)


def test_psutil_requested_but_missing_is_noted(monkeypatch) -> None:
    monkeypatch.setattr(hw.importlib.util, "find_spec", lambda _name: None)
    info = detect_hardware(
        ram_gb=None, vram_mb=8192.0, gpu_name="gpu", disk_free_gb=80.0, ensure_psutil=True
    )
    assert any("psutil requested but not installed" in note for note in info.notes)


def test_stdlib_ram_probe_returns_positive_value() -> None:
    info = detect_hardware(vram_mb=8192.0, gpu_name="gpu", disk_free_gb=80.0)
    assert info.ram_gb > 0.0


def test_report_contains_all_sections() -> None:
    info = HardwareInfo(
        os_name="Windows",
        os_version="10.0.22631",
        cpu_threads=16,
        ram_gb=15.7,
        gpu_name="RTX 4060 Laptop GPU",
        vram_mb=8188.0,
        primary_disk_free_gb=182.4,
        is_windows=True,
        detected_tier="tier_1_16gb_8vram",
        notes=("nvidia-smi unavailable",),
    )
    report = format_report(info)
    assert "Vespera hardware report" in report
    assert "Windows (10.0.22631)" in report
    assert "CPU threads:   16" in report
    assert "15.7 GB" in report
    assert "8188 MB" in report
    assert "Detected tier: tier_1_16gb_8vram" in report
    assert "nvidia-smi unavailable" in report


def test_report_handles_unknown_disk() -> None:
    info = HardwareInfo(
        os_name="Linux",
        os_version="6.1",
        cpu_threads=8,
        ram_gb=16.0,
        gpu_name="unknown",
        vram_mb=0.0,
        primary_disk_free_gb=None,
        is_windows=False,
        detected_tier="tier_1_16gb_8vram",
    )
    report = format_report(info)
    assert "Primary disk:  unknown" in report
    assert "Notes:" not in report


def test_hardware_info_dict_is_json_safe() -> None:
    info = detect_hardware(ram_gb=16.0, vram_mb=8192.0, gpu_name="gpu", disk_free_gb=50.0)
    payload = info.as_dict()
    json.dumps(payload)
    assert payload["detected_tier"] == "tier_1_16gb_8vram"
    assert isinstance(payload["notes"], list)


# ---------------------------------------------------------------------------
# disk guard
# ---------------------------------------------------------------------------
def _usage(free_gb: float) -> _Usage:
    return _Usage(total=500 * _GIB, used=int((500 - free_gb) * _GIB), free=int(free_gb * _GIB))


def test_disk_guard_ok() -> None:
    guard = DiskGuard("C:\\", 25.0, disk_usage=lambda _p: _usage(120.0))
    status = guard.check()
    assert status.ok is True
    assert status.deficit_gb == 0.0
    assert status.free_gb == 120.0
    assert guard.assert_ok().ok is True


def test_disk_guard_low_reports_deficit() -> None:
    guard = DiskGuard("C:\\", 25.0, disk_usage=lambda _p: _usage(10.0))
    status = guard.check()
    assert status.ok is False
    assert status.deficit_gb == 15.0
    assert status.as_dict()["deficit_gb"] == 15.0


def test_disk_guard_assert_raises_with_actionable_message() -> None:
    guard = DiskGuard("C:\\", 25.0, disk_usage=lambda _p: _usage(10.0))
    with pytest.raises(DiskSpaceError, match="needs at least 25 GB"):
        guard.assert_ok()


def test_disk_guard_probe_error_fails_closed() -> None:
    def boom(_path: str) -> _Usage:
        raise PermissionError("access denied")

    guard = DiskGuard("C:\\", 25.0, disk_usage=boom)
    status = guard.check()
    assert status.ok is False
    assert status.probe_error is not None
    assert "access denied" in status.probe_error
    assert status.deficit_gb == 25.0
    with pytest.raises(DiskSpaceError, match="cannot read free space"):
        guard.assert_ok()


def test_disk_guard_default_probe_uses_real_filesystem() -> None:
    status = DiskGuard(".").check()
    # CI runners always have a readable working directory with some free space.
    assert status.probe_error is None
    assert status.free_gb >= 0.0
    assert status.min_free_gb == 25.0


def test_disk_guard_cleanup_plan_is_frozen_and_ordered() -> None:
    plan = DiskGuard.plan_cleanup()
    assert len(plan) >= 4
    assert "temp" in plan[0].lower()
    assert any("external HDD" in item for item in plan)


def test_disk_guard_as_dict_includes_cleanup() -> None:
    guard = DiskGuard("C:\\", 25.0, disk_usage=lambda _p: _usage(120.0))
    payload = guard.as_dict()
    json.dumps(payload)
    assert payload["status"]["ok"] is True
    assert isinstance(payload["cleanup"], list)


def test_disk_guard_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError):
        DiskGuard("C:\\", -1)
    with pytest.raises(ValueError):
        DiskGuard("   ")


def test_usage_probe_receives_configured_path() -> None:
    seen: list[str] = []

    def probe(path: str) -> _Usage:
        seen.append(path)
        return _usage(50.0)

    DiskGuard("D:\\Vespera", disk_usage=probe).check()
    assert seen == ["D:\\Vespera"]


def test_shutil_default_is_usable() -> None:
    assert callable(shutil.disk_usage)
