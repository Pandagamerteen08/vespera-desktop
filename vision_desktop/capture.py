"""Screen capture layer for Vespera's local vision.

The production path is DXGI Desktop Duplication (Windows only, via the optional
``dxcam`` package). Everything that can be reasoned about without a GPU — frame
buffering, capture throttling, monitor metadata — lives in dependency-free code
so it is unit-testable on any host.

Capture is intentionally *cheap by default*: one frame every ``1/target_fps``
seconds (default 0.5 FPS), a two-frame ring buffer, and no JPEG encoding unless
a consumer asks for bytes. The VLM time-slices on top of this; the renderer must
never be starved by screen sampling.
"""

from __future__ import annotations

import io
import logging
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

log = logging.getLogger(__name__)

DEFAULT_TARGET_FPS = 0.5
"""Idle screen-sampling rate. Triggers may force a capture on demand."""


@dataclass(frozen=True, slots=True)
class Frame:
    """One captured desktop frame.

    ``raw`` is BGRA (as delivered by DXGI) and ``jpeg`` is an optional encoded
    copy for the VLM backend. Only one of them may be present for very large
    frames; consumers should prefer ``jpeg`` when both exist.
    """

    width: int
    height: int
    timestamp: float
    sequence: int
    jpeg: bytes | None = None
    raw: bytes | None = None
    monitor_index: int = 0

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def age_s(self) -> float:
        return max(0.0, time.time() - self.timestamp)

    def as_dict(self) -> dict[str, object]:
        """JSON-safe metadata (never includes pixel payloads)."""

        return {
            "width": self.width,
            "height": self.height,
            "timestamp": self.timestamp,
            "sequence": self.sequence,
            "monitor_index": self.monitor_index,
            "bytes": len(self.jpeg or self.raw or b""),
        }


@dataclass(frozen=True, slots=True)
class MonitorInfo:
    index: int
    left: int
    top: int
    width: int
    height: int
    is_primary: bool = False
    name: str = ""

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def resolution(self) -> str:
        return f"{self.width}x{self.height}"

    def as_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
            "is_primary": self.is_primary,
            "name": self.name,
            "resolution": self.resolution,
        }


@dataclass(frozen=True, slots=True)
class CaptureStats:
    captured: int = 0
    dropped: int = 0
    maxlen: int = 1
    depth: int = 0
    latest_sequence: int = 0

    @property
    def healthy(self) -> bool:
        return self.captured == 0 or self.depth > 0


class FrameRing:
    """Thread-safe latest-frame buffer with drop-oldest semantics.

    The VLM wants the freshest frame and never a backlog, so pushing into a full
    ring evicts the oldest entry immediately. Readers never block for more than
    a pointer copy.
    """

    def __init__(self, maxlen: int = 2) -> None:
        if maxlen < 1:
            raise ValueError("maxlen must be >= 1")
        self._frames: deque[Frame] = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._captured = 0
        self._dropped = 0
        self._last_push_ts: float | None = None

    def push(self, frame: Frame) -> None:
        with self._lock:
            if len(self._frames) == self._frames.maxlen:
                self._dropped += 1
            self._frames.append(frame)
            self._captured += 1
            self._last_push_ts = frame.timestamp

    def latest(self) -> Frame | None:
        with self._lock:
            return self._frames[-1] if self._frames else None

    def snapshot(self) -> tuple[Frame, ...]:
        with self._lock:
            return tuple(self._frames)

    def clear(self) -> None:
        with self._lock:
            self._frames.clear()

    @property
    def duration_s(self) -> float:
        with self._lock:
            if len(self._frames) < 2:
                return 0.0
            return self._frames[-1].timestamp - self._frames[0].timestamp

    def stats(self) -> CaptureStats:
        with self._lock:
            latest = self._frames[-1].sequence if self._frames else 0
            return CaptureStats(
                captured=self._captured,
                dropped=self._dropped,
                maxlen=self._frames.maxlen or 1,
                depth=len(self._frames),
                latest_sequence=latest,
            )


class CaptureBudget:
    """Rate limiter for screen grabs, with an injectable monotonic clock.

    ``tick()`` is the only mutating call: it returns ``True`` and records the
    capture instant when the interval has elapsed. ``due()`` is read-only.
    """

    def __init__(
        self,
        target_fps: float = DEFAULT_TARGET_FPS,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if target_fps <= 0:
            raise ValueError("target_fps must be > 0")
        self.target_fps = float(target_fps)
        self.interval = 1.0 / float(target_fps)
        self._clock = clock
        self._last_capture: float | None = None

    @property
    def last_capture_at(self) -> float | None:
        return self._last_capture

    def due(self, now: float | None = None) -> bool:
        if self._last_capture is None:
            return True
        current = self._clock() if now is None else now
        return (current - self._last_capture) >= self.interval

    def mark(self, now: float | None = None) -> None:
        self._last_capture = self._clock() if now is None else now

    def tick(self, now: float | None = None) -> bool:
        if not self.due(now):
            return False
        self.mark(now)
        return True


@runtime_checkable
class ScreenCapturer(Protocol):
    """Minimal capture interface used by the orchestrator and VLM."""

    def capture(self, *, force: bool = False) -> Frame | None: ...

    def monitors(self) -> list[MonitorInfo]: ...

    def close(self) -> None: ...


def _encode_jpeg(raw: bytes, width: int, height: int, quality: int) -> bytes | None:
    """Encode BGRA bytes to JPEG. Returns ``None`` when Pillow is unavailable."""

    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        image = Image.frombytes("RGBA", (width, height), raw).convert("RGB")
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        return buffer.getvalue()
    except Exception:  # pragma: no cover - defensive, corrupt frame shapes
        log.debug("JPEG encode failed", exc_info=True)
        return None


class DXGICapturer:
    """DXGI Desktop Duplication capture (primary 1440p display by default).

    ``dxcam`` is imported lazily on first use. On non-Windows hosts, or when the
    package/driver is missing, the capturer reports ``available == False`` and
    :meth:`capture` returns ``None`` instead of raising — the vision subsystem
    simply stays idle.
    """

    def __init__(
        self,
        monitor_index: int = 0,
        *,
        target_fps: float = DEFAULT_TARGET_FPS,
        jpeg_quality: int = 78,
        include_jpeg: bool = True,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.monitor_index = monitor_index
        self.include_jpeg = include_jpeg
        self.jpeg_quality = jpeg_quality
        self._budget = CaptureBudget(target_fps, clock=clock)
        self._camera: object | None = None
        self._unavailable_reason: str | None = None
        self._sequence = 0
        self._monitors: list[MonitorInfo] = []

    @property
    def available(self) -> bool:
        return self._ensure_camera() is not None

    @property
    def unavailable_reason(self) -> str | None:
        return self._unavailable_reason

    def _ensure_camera(self) -> object | None:
        if self._camera is not None:
            return self._camera
        if self._unavailable_reason is not None:
            return None
        if sys.platform != "win32":
            self._unavailable_reason = "DXGI capture requires Windows 11"
            return None
        try:
            import dxcam  # type: ignore[import-not-found]
        except ImportError:
            self._unavailable_reason = "dxcam is not installed"
            return None
        try:
            self._camera = dxcam.create(
                device_idx=0,
                output_idx=self.monitor_index,
                output_color="BGRA",
            )
        except Exception as exc:
            self._unavailable_reason = f"dxcam.create failed: {exc}"
            log.warning("DXGI camera unavailable: %s", exc)
            return None
        if self._camera is None:
            self._unavailable_reason = "no DXGI output available"
        return self._camera

    def monitors(self) -> list[MonitorInfo]:
        if not self._monitors:
            self._monitors = enumerate_monitors()
        return list(self._monitors)

    def capture(self, *, force: bool = False) -> Frame | None:
        camera = self._ensure_camera()
        if camera is None:
            return None
        if not force and not self._budget.tick():
            return None
        try:
            array = camera.grab()  # type: ignore[attr-defined]
        except Exception:
            log.debug("DXGI grab failed", exc_info=True)
            return None
        if array is None:
            return None
        try:
            height, width = int(array.shape[0]), int(array.shape[1])
            raw = array.tobytes()
        except AttributeError:
            log.debug("unexpected DXGI frame type %r", type(array))
            return None
        self._sequence += 1
        jpeg = _encode_jpeg(raw, width, height, self.jpeg_quality) if self.include_jpeg else None
        return Frame(
            width=width,
            height=height,
            timestamp=time.time(),
            sequence=self._sequence,
            jpeg=jpeg,
            raw=raw if jpeg is None else None,
            monitor_index=self.monitor_index,
        )

    def close(self) -> None:
        camera, self._camera = self._camera, None
        release = getattr(camera, "release", None)
        if callable(release):
            try:
                release()
            except Exception:  # pragma: no cover - driver teardown
                log.debug("DXGI release failed", exc_info=True)


class MockCapturer:
    """Deterministic capturer for tests and headless development."""

    def __init__(
        self,
        width: int = 64,
        height: int = 36,
        *,
        target_fps: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
        monitor_index: int = 0,
        monitor_count: int = 2,
    ) -> None:
        self.width = width
        self.height = height
        self.monitor_index = monitor_index
        self._budget = CaptureBudget(target_fps, clock=clock)
        self._sequence = 0
        self.frames: list[Frame] = []
        self.skipped = 0
        self._clock = clock
        self._monitors = [
            MonitorInfo(
                index=index,
                left=0 if index == 0 else 2560,
                top=0,
                width=2560 if index == 0 else 1920,
                height=1440 if index == 0 else 1080,
                is_primary=index == 0,
                name=f"\\\\.\\DISPLAY{index + 1}",
            )
            for index in range(monitor_count)
        ]

    def _synthetic_frame(self) -> Frame:
        self._sequence += 1
        # Cheap non-uniform pattern so consumers can detect a *new* frame.
        seed = bytes((self._sequence * 37 % 256, 0, 0, 255))
        raw = (seed * (self.width * self.height))[: self.width * self.height * 4]
        return Frame(
            width=self.width,
            height=self.height,
            timestamp=time.time(),
            sequence=self._sequence,
            raw=raw,
            monitor_index=self.monitor_index,
        )

    def capture(self, *, force: bool = False) -> Frame | None:
        if not force and not self._budget.tick():
            self.skipped += 1
            return None
        frame = self._synthetic_frame()
        self.frames.append(frame)
        if len(self.frames) > 32:
            del self.frames[: len(self.frames) - 32]
        return frame

    def monitors(self) -> list[MonitorInfo]:
        return list(self._monitors)

    def close(self) -> None:  # pragma: no cover - nothing to release
        return None


def enumerate_monitors() -> list[MonitorInfo]:
    """Enumerate physical displays on Windows, primary first.

    Returns an empty list on other platforms or if Win32 enumeration fails.
    """

    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)

        class MONITORINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        monitors: list[MonitorInfo] = []
        monitor_enum_proc = ctypes.WINFUNCTYPE(
            ctypes.c_int,
            wintypes.HMONITOR,
            wintypes.HDC,
            ctypes.POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _callback(hmonitor, _hdc, _rect, _lparam):  # type: ignore[no-untyped-def]
            info = MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                monitors.append(
                    MonitorInfo(
                        index=len(monitors),
                        left=info.rcMonitor.left,
                        top=info.rcMonitor.top,
                        width=info.rcMonitor.right - info.rcMonitor.left,
                        height=info.rcMonitor.bottom - info.rcMonitor.top,
                        is_primary=bool(info.dwFlags & 1),
                        name=info.szDevice,
                    )
                )
            return 1

        user32.EnumDisplayMonitors(None, None, monitor_enum_proc(_callback), 0)
        monitors.sort(key=lambda m: (not m.is_primary, m.left))
        for index, monitor in enumerate(monitors):
            object.__setattr__(monitor, "index", index)
        return monitors
    except Exception:  # pragma: no cover - Win32 only
        log.debug("monitor enumeration failed", exc_info=True)
        return []
