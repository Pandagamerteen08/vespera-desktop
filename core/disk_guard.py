"""Keep the Windows system drive above the safety buffer.

Model caches, KV files and pagefile growth can quietly consume the last free
gigabytes on the 256 GB NVMe. The application ceiling leaves Windows enough room
to breathe; this guard is the single place that decides whether the machine is
below the policy minimum (25 GB on ``C:`` for tier 1) and what to do about it.

Pure logic with an injectable ``disk_usage`` so the behaviour is testable
without touching a real filesystem.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_GIB = 1024**3
UsageProbe = Callable[[str], Any]


class DiskSpaceError(RuntimeError):
    """Raised when free space is below the configured safety buffer."""


@dataclass(frozen=True, slots=True)
class DiskStatus:
    path: str
    free_gb: float
    min_free_gb: float
    probe_error: str | None = None

    @property
    def ok(self) -> bool:
        return self.probe_error is None and self.free_gb >= self.min_free_gb

    @property
    def deficit_gb(self) -> float:
        if self.probe_error is not None:
            # Unknown free space is treated as a full shortfall so callers fail
            # closed instead of assuming there is room.
            return self.min_free_gb
        return round(max(0.0, self.min_free_gb - self.free_gb), 2)

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "free_gb": round(self.free_gb, 2),
            "min_free_gb": self.min_free_gb,
            "ok": self.ok,
            "deficit_gb": self.deficit_gb,
            "probe_error": self.probe_error,
        }


class DiskGuard:
    """Evaluates free space against the policy minimum."""

    def __init__(
        self,
        path: str,
        min_free_gb: float = 25.0,
        *,
        disk_usage: UsageProbe = shutil.disk_usage,
    ) -> None:
        if min_free_gb < 0:
            raise ValueError("min_free_gb must be >= 0")
        if not str(path).strip():
            raise ValueError("path must not be empty")
        self.path = str(path)
        self.min_free_gb = float(min_free_gb)
        self._disk_usage = disk_usage

    def check(self) -> DiskStatus:
        try:
            usage = self._disk_usage(self.path)
            free_gb = round(float(usage.free) / _GIB, 2)
        except Exception as exc:
            return DiskStatus(
                path=self.path,
                free_gb=0.0,
                min_free_gb=self.min_free_gb,
                probe_error=f"{type(exc).__name__}: {exc}",
            )
        return DiskStatus(path=self.path, free_gb=free_gb, min_free_gb=self.min_free_gb)

    def assert_ok(self) -> DiskStatus:
        status = self.check()
        if not status.ok:
            if status.probe_error is not None:
                raise DiskSpaceError(
                    f"cannot read free space for {status.path}: {status.probe_error}"
                )
            raise DiskSpaceError(
                f"{status.path} has {status.free_gb:.1f} GB free; "
                f"Vespera needs at least {status.min_free_gb:.0f} GB "
                f"({status.deficit_gb:.1f} GB short)"
            )
        return status

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.check().as_dict(), "cleanup": list(self.plan_cleanup())}

    @staticmethod
    def plan_cleanup() -> tuple[str, ...]:
        """Ordered suggestions, least destructive first."""

        return (
            "Empty the Windows Temp folder and Vespera's temp/ directory.",
            "Rotate Vespera logs older than 30 days (C:\\Vespera\\logs).",
            "Remove downloaded installer payloads from installer/downloads.",
            "Delete model files not used by the active tier from C:\\Vespera\\models.",
            "Move raw .blend/.fbx source archives and cold backups to the external HDD.",
            "Run Storage Sense or 'Disk Cleanup' for Windows Update leftovers.",
        )
