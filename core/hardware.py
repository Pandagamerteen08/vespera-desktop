"""Best-effort hardware detection with zero hard dependencies.

Used by the installer preflight, ``vespera doctor`` and the orchestrator's tier
selection. Every probe is individually guarded: a missing ``nvidia-smi``, an
unreadable ``/proc/meminfo`` or a permission error on the disk must degrade to a
recorded note, never an exception.

All values can be injected, which is how the tests stay deterministic and how
the installer can be exercised on a build machine that is not the target.
"""

from __future__ import annotations

import ctypes
import importlib.util
import os
import platform
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from core.config import detect_tier

_GIB = 1024**3
_TIMEOUT_S = 3.0
_FALLBACK_TIER = "tier_1_16gb_8vram"


@dataclass(frozen=True, slots=True)
class HardwareInfo:
    os_name: str
    os_version: str
    cpu_threads: int
    ram_gb: float
    gpu_name: str
    vram_mb: float
    primary_disk_free_gb: float | None
    is_windows: bool
    detected_tier: str
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "os_name": self.os_name,
            "os_version": self.os_version,
            "cpu_threads": self.cpu_threads,
            "ram_gb": self.ram_gb,
            "gpu_name": self.gpu_name,
            "vram_mb": self.vram_mb,
            "primary_disk_free_gb": self.primary_disk_free_gb,
            "is_windows": self.is_windows,
            "detected_tier": self.detected_tier,
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# probes
# ---------------------------------------------------------------------------
class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


def _probe_ram_windows() -> float:
    status = _MemoryStatusEx()
    status.dwLength = ctypes.sizeof(_MemoryStatusEx)
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx failed")
    return float(status.ullTotalPhys) / _GIB


def _probe_ram_linux() -> float:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        raise OSError("/proc/meminfo is not available")
    for line in meminfo.read_text(encoding="utf-8").splitlines():
        if line.startswith("MemTotal:"):
            kibibytes = float(line.split()[1])
            return kibibytes * 1024 / _GIB
    raise OSError("/proc/meminfo has no MemTotal entry")


def _probe_ram(ensure_psutil: bool, notes: list[str]) -> float:
    is_windows = platform.system() == "Windows"
    if ensure_psutil:
        if importlib.util.find_spec("psutil") is None:
            notes.append("psutil requested but not installed; using the standard-library probe")
        else:
            try:
                import psutil  # type: ignore[import-not-found]

                return float(psutil.virtual_memory().total) / _GIB
            except Exception as exc:  # pragma: no cover - optional dependency
                notes.append(f"psutil RAM probe failed ({exc}); using the standard-library probe")
    try:
        return _probe_ram_windows() if is_windows else _probe_ram_linux()
    except Exception as exc:
        notes.append(f"RAM probe failed ({exc}); reporting 0 GB")
        return 0.0


def _probe_gpu() -> tuple[str, float]:
    """Return ``(gpu_name, vram_mb)`` from nvidia-smi, or raise."""

    executable = shutil.which("nvidia-smi")
    if executable is None:
        raise FileNotFoundError("nvidia-smi is not on PATH")
    result = subprocess.run(  # noqa: S603 - fixed executable, no shell
        [
            executable,
            "--query-gpu=name,memory.total",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=_TIMEOUT_S,
        check=False,
    )
    if result.returncode != 0:
        raise OSError(f"nvidia-smi exited with {result.returncode}")
    line = next((item for item in result.stdout.splitlines() if item.strip()), "")
    if not line:
        raise ValueError("nvidia-smi returned no GPU rows")
    name, _, vram = line.rpartition(",")
    if not name:
        raise ValueError(f"unexpected nvidia-smi row: {line!r}")
    return name.strip(), float(vram.strip())


def _probe_disk_free_gb(path: str | Path, notes: list[str]) -> float | None:
    try:
        return round(shutil.disk_usage(str(path)).free / _GIB, 2)
    except Exception as exc:
        notes.append(f"disk probe failed for {path} ({exc})")
        return None


def _default_disk_root(is_windows: bool) -> Path:
    if is_windows:
        # Windows environment variables are case-insensitive; uppercase keeps
        # the linter and subprocess environments happy.
        return Path(os.environ.get("SYSTEMDRIVE", "C:") + "\\")
    return Path("/")


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------
def detect_hardware(
    *,
    ram_gb: float | None = None,
    vram_mb: float | None = None,
    gpu_name: str | None = None,
    disk_free_gb: float | None = None,
    ensure_psutil: bool = False,
) -> HardwareInfo:
    """Collect a :class:`HardwareInfo`. Never raises for a failed probe."""

    notes: list[str] = []
    system = platform.system()
    is_windows = system == "Windows"

    detected_ram = float(ram_gb) if ram_gb is not None else _probe_ram(ensure_psutil, notes)

    detected_name = gpu_name or ""
    detected_vram = float(vram_mb) if vram_mb is not None else None
    if detected_vram is None:
        try:
            probed_name, probed_vram = _probe_gpu()
        except Exception as exc:
            notes.append(f"GPU probe unavailable ({exc}); VRAM reported as 0 MB")
            probed_name, probed_vram = "", 0.0
        if not detected_name:
            detected_name = probed_name
        detected_vram = probed_vram
        if probed_vram <= 0.0 and not probed_name:
            notes.append("install NVIDIA drivers so nvidia-smi can report VRAM")
    if detected_vram is None:  # defensive; cannot happen after the branch above
        detected_vram = 0.0

    detected_disk = (
        float(disk_free_gb)
        if disk_free_gb is not None
        else _probe_disk_free_gb(_default_disk_root(is_windows), notes)
    )

    try:
        tier = detect_tier(system_ram_gb=detected_ram, vram_mb=detected_vram)
    except Exception as exc:
        notes.append(f"tier detection failed ({exc}); assuming {_FALLBACK_TIER}")
        tier = _FALLBACK_TIER

    return HardwareInfo(
        os_name=system or "unknown",
        os_version=platform.version() or platform.release() or "unknown",
        cpu_threads=max(1, os.cpu_count() or 1),
        ram_gb=round(detected_ram, 1),
        gpu_name=detected_name or "unknown",
        vram_mb=round(detected_vram, 0),
        primary_disk_free_gb=(
            round(float(detected_disk), 2) if detected_disk is not None else None
        ),
        is_windows=is_windows,
        detected_tier=tier,
        notes=tuple(notes),
    )


def format_report(info: HardwareInfo) -> str:
    """Human-readable multi-line report used by ``vespera doctor``."""

    disk = (
        f"{info.primary_disk_free_gb:.1f} GB free"
        if info.primary_disk_free_gb is not None
        else "unknown"
    )
    lines = [
        "Vespera hardware report",
        "-----------------------",
        f"OS:            {info.os_name} ({info.os_version})",
        f"CPU threads:   {info.cpu_threads}",
        f"System RAM:    {info.ram_gb:.1f} GB",
        f"GPU:           {info.gpu_name}",
        f"VRAM:          {info.vram_mb:.0f} MB",
        f"Primary disk:  {disk}",
        f"Detected tier: {info.detected_tier}",
    ]
    if info.notes:
        lines.append("Notes:")
        lines.extend(f"  - {note}" for note in info.notes)
    return "\n".join(lines)
