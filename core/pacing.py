"""Adaptive frame-pacing governor for the always-on-top 3D overlay.

The RTX 4060 also drives both displays, so rendering must yield instead of
fighting the compositor. Policy:

* Downshifts are immediate — when a VLM burst starts, a fullscreen game appears
  or measured GPU load stays above the down threshold, the cap drops to 30 FPS.
* Upshifts are deliberately slow: the governor needs a full cooldown with low
  load and no active burst before restoring the user's preferred cap.
* A fixed user choice (30/60/120 from the right-click menu) always wins.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from core.events import EventBus, EventType, make_event

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PacingSample:
    """One frame-time observation, normally sampled once per second."""

    gpu_load: float = 0.0
    """0..1 utilisation reported by NVML/D3DKMT."""
    frame_time_ms: float = 16.6
    fullscreen_game: bool = False
    vlm_active: bool = False
    vram_pressure: float = 0.0
    user_speaking: bool = False

    def clamped(self) -> PacingSample:
        return PacingSample(
            gpu_load=min(1.0, max(0.0, self.gpu_load)),
            frame_time_ms=max(0.0, self.frame_time_ms),
            fullscreen_game=self.fullscreen_game,
            vlm_active=self.vlm_active,
            vram_pressure=min(1.0, max(0.0, self.vram_pressure)),
            user_speaking=self.user_speaking,
        )


@dataclass(frozen=True, slots=True)
class PacingChange:
    fps: int
    previous_fps: int
    reason: str
    at: float


class FramePacingGovernor:
    """Chooses the overlay's frame cap from live GPU pressure."""

    def __init__(
        self,
        *,
        default_fps: int = 60,
        downshift_fps: int = 30,
        mode: str | int = "adaptive",
        fps_options: tuple[int, ...] = (30, 60, 120),
        bus: EventBus | None = None,
        clock: Callable[[], float] | None = None,
        cooldown_s: float = 4.0,
        load_down: float = 0.85,
        load_up: float = 0.55,
        vram_down: float = 0.92,
        load_window: int = 5,
    ) -> None:
        if default_fps not in fps_options:
            raise ValueError(f"default_fps must be one of {fps_options}")
        if downshift_fps not in fps_options:
            raise ValueError(f"downshift_fps must be one of {fps_options}")
        self.fps_options = tuple(sorted(fps_options))
        self.default_fps = default_fps
        self.downshift_fps = downshift_fps
        self.cooldown_s = cooldown_s
        self.load_down = load_down
        self.load_up = load_up
        self.vram_down = vram_down
        self._bus = bus
        self._clock = clock or (lambda: 0.0)
        self._loads: deque[float] = deque(maxlen=load_window)
        self._mode = "adaptive"
        self._current_fps = default_fps
        self._last_change = -1e9
        self._reason = "startup"
        self._last_sample: PacingSample | None = None
        self.set_mode(mode, reason="startup")

    # -- configuration ------------------------------------------------------
    @property
    def mode(self) -> str:
        return self._mode

    @property
    def current_fps(self) -> int:
        return self._current_fps

    @property
    def reason(self) -> str:
        return self._reason

    def set_mode(self, mode: str | int, *, reason: str = "user") -> int:
        normalized = str(mode).strip().lower()
        if normalized in {"adaptive", "auto"}:
            self._mode = "adaptive"
            self._apply(self.default_fps, f"{reason}:adaptive", force=True)
        else:
            try:
                fps = int(normalized.rstrip("fps")) if isinstance(mode, str) else int(mode)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"invalid pacing mode {mode!r}") from exc
            if fps not in self.fps_options:
                raise ValueError(f"invalid frame cap {fps}; expected {self.fps_options}")
            self._mode = f"fixed:{fps}"
            self._apply(fps, f"{reason}:fixed", force=True)
        return self._current_fps

    def cycle_mode(self) -> int:
        """Right-click menu helper: adaptive -> 30 -> 60 -> 120 -> adaptive."""

        sequence: list[str | int] = ["adaptive", *self.fps_options]
        try:
            index = sequence.index(self._mode if self._mode == "adaptive" else int(self._mode.split(":")[1]))
        except (ValueError, IndexError):
            index = 0
        return self.set_mode(sequence[(index + 1) % len(sequence)])

    # -- observation --------------------------------------------------------
    def observe(self, sample: PacingSample) -> int:
        """Feed one sample; returns the (possibly updated) frame cap."""

        sample = sample.clamped()
        self._last_sample = sample
        self._loads.append(sample.gpu_load)

        if self._mode != "adaptive":
            return self._current_fps

        average_load = sum(self._loads) / len(self._loads)
        budget_ms = 1000.0 / max(1, self._current_fps)
        overloaded = sample.frame_time_ms > budget_ms * 1.6 and sample.frame_time_ms > 20.0

        if sample.vlm_active:
            return self._apply(self.downshift_fps, "vlm-burst")
        if sample.fullscreen_game:
            return self._apply(self.downshift_fps, "fullscreen-game")
        if sample.vram_pressure >= self.vram_down:
            return self._apply(self.downshift_fps, "vram-pressure")
        if average_load >= self.load_down or overloaded:
            return self._apply(self.downshift_fps, "gpu-load")

        if self._current_fps < self.default_fps:
            cooled = self._clock() - self._last_change >= self.cooldown_s
            if cooled and average_load <= self.load_up and self._loads:
                return self._apply(self.default_fps, "recovered")
        return self._current_fps

    def _apply(self, fps: int, reason: str, *, force: bool = False) -> int:
        if fps == self._current_fps:
            return fps
        now = self._clock()
        if not force and fps > self._current_fps and now - self._last_change < self.cooldown_s:
            return self._current_fps
        previous = self._current_fps
        self._current_fps = fps
        self._last_change = now
        self._reason = reason
        change = PacingChange(fps=fps, previous_fps=previous, reason=reason, at=now)
        log.info(
            "pacing change fps=%d previous=%d reason=%s",
            change.fps,
            change.previous_fps,
            reason,
        )
        if self._bus is not None:
            self._bus.publish_nowait(
                make_event(
                    EventType.PACING_CHANGED,
                    source="core.pacing",
                    payload={
                        "fps": change.fps,
                        "previous_fps": change.previous_fps,
                        "reason": reason,
                    },
                )
            )
        return self._current_fps

    def snapshot(self) -> dict[str, object]:
        sample = self._last_sample
        return {
            "mode": self._mode,
            "fps": self._current_fps,
            "reason": self._reason,
            "average_gpu_load": (
                round(sum(self._loads) / len(self._loads), 3) if self._loads else 0.0
            ),
            "gpu_load": round(sample.gpu_load, 3) if sample else None,
            "vram_pressure": round(sample.vram_pressure, 3) if sample else None,
            "vlm_active": sample.vlm_active if sample else False,
            "fullscreen_game": sample.fullscreen_game if sample else False,
        }
