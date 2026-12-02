"""Avatar runtime loop: turns expression intent into renderer frames.

The runtime owns the clock that drives :class:`avatar_3d.expressions.ExpressionController`
and pushes frames/visemes to the overlay host through
:class:`avatar_3d.overlay.OverlayController`. It deliberately knows nothing about
the renderer implementation: any object exposing ``push_frame`` /
``push_viseme`` / ``push_hitmask`` works, which keeps the loop testable headless.

Frame pacing follows :class:`core.pacing.FramePacingGovernor` when present, so a
VLM burst or a fullscreen game automatically halves the push rate. Failures in
the renderer are logged and counted, never raised: a hung overlay must not take
the companion down.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from core.events import Event, EventBus, EventType, make_event

if TYPE_CHECKING:  # pragma: no cover - typing only
    from avatar_3d.expressions import AvatarFrame, ExpressionController
    from avatar_3d.overlay import OverlaySettings
    from avatar_3d.wardrobe import Outfit, WardrobeController
    from core.pacing import FramePacingGovernor

log = logging.getLogger(__name__)

DEFAULT_STATS_INTERVAL_S = 1.0


class AvatarRuntime:
    """Drives the expression controller and pushes frames to the overlay."""

    def __init__(
        self,
        expressions: ExpressionController,
        overlay: object,
        *,
        pacing: FramePacingGovernor | None = None,
        wardrobe: WardrobeController | None = None,
        overlay_settings: OverlaySettings | None = None,
        bus: EventBus | None = None,
        clock: Callable[[], float] = time.monotonic,
        target_fps: int = 60,
        stats_interval_s: float = DEFAULT_STATS_INTERVAL_S,
    ) -> None:
        if target_fps <= 0:
            raise ValueError("target_fps must be positive")
        if stats_interval_s < 0:
            raise ValueError("stats_interval_s must be >= 0")
        self.expressions = expressions
        self.overlay = overlay
        self.pacing = pacing
        self.wardrobe = wardrobe
        self.overlay_settings = overlay_settings
        self.target_fps = int(target_fps)
        self.stats_interval_s = float(stats_interval_s)
        self._bus = bus
        self._clock = clock
        self._running = False
        self._frames = 0
        self._pushes = 0
        self._viseme_pushes = 0
        self._errors = 0
        self._rendered_at = 0.0
        self._t = 0.0
        self._viseme = "sil"
        self._amplitude = 0.0
        self._unsubscribe: Callable[[], None] | None = None
        if bus is not None:
            self._unsubscribe = bus.subscribe(
                EventType.SAFETY_KILL_ENGAGED, self._on_safety_kill
            )

    # -- configuration ------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._running

    @property
    def frame_interval_s(self) -> float:
        """Seconds per frame at the current pacing cap."""

        fps = self.pacing.current_fps if self.pacing is not None else self.target_fps
        return 1.0 / max(1, int(fps))

    @property
    def current_fps(self) -> int:
        return self.pacing.current_fps if self.pacing is not None else self.target_fps

    # -- intent -------------------------------------------------------------
    def set_emotion(self, preset: str, intensity: float = 1.0) -> str:
        self.expressions.set_emotion(preset, intensity=intensity)
        return preset

    def set_viseme(self, viseme: str, amplitude: float) -> None:
        self.expressions.set_viseme(viseme, amplitude)
        self._viseme = str(viseme).lower()
        self._amplitude = max(0.0, min(1.0, float(amplitude)))

    def set_gaze(self, x: float, y: float) -> None:
        self.expressions.set_gaze(x, y)

    def equip_outfit(self, outfit_id: str) -> Outfit:
        if self.wardrobe is None:
            raise RuntimeError("no wardrobe controller configured")
        outfit = self.wardrobe.equip(outfit_id)
        if self._bus is not None:
            self._bus.publish_nowait(
                make_event(
                    EventType.AVATAR_OUTFIT_CHANGED,
                    source="core.avatar_runtime",
                    payload={"outfit": outfit.id, "tier": outfit.min_tier},
                )
            )
        return outfit

    def push_hitmask(
        self,
        width: int,
        height: int,
        alpha_bytes: bytes,
        hotspots: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        """Forward the renderer's alpha mask for OS-level hit-testing."""

        self.overlay.push_hitmask(  # type: ignore[attr-defined]
            width, height, alpha_bytes, hotspots=list(hotspots or [])
        )

    # -- frame pump ---------------------------------------------------------
    def tick(self, dt: float, *, push: bool = True) -> AvatarFrame:
        """Advance the expression controller and optionally push a frame."""

        frame = self.expressions.update(dt)
        self._t += dt
        self._frames += 1
        self._rendered_at = self._clock()
        if push:
            try:
                self.overlay.push_frame(frame.as_payload())  # type: ignore[attr-defined]
                self._pushes += 1
                if frame.speaking:
                    self.overlay.push_viseme(  # type: ignore[attr-defined]
                        self._viseme, self._amplitude, self._t
                    )
                    self._viseme_pushes += 1
            except Exception:
                self._errors += 1
                log.exception("avatar overlay push failed")
        return frame

    async def run(self) -> None:
        """Push frames until :meth:`stop` or a safety kill."""

        if self._running:
            raise RuntimeError("avatar runtime is already running")
        self._running = True
        last = self._clock()
        stats_at = self._clock()
        try:
            while self._running:
                interval = self.frame_interval_s
                now = self._clock()
                dt = max(1e-4, min(now - last, 0.25))
                last = now
                try:
                    self.tick(dt, push=True)
                except Exception:  # pragma: no cover - defensive: tick already guards pushes
                    self._errors += 1
                    log.exception("avatar tick failed")
                if (
                    self._bus is not None
                    and self.stats_interval_s > 0
                    and now - stats_at >= self.stats_interval_s
                ):
                    stats_at = now
                    await self._publish_stats()
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        finally:
            self._running = False

    def stop(self) -> None:
        self._running = False

    async def _publish_stats(self) -> None:
        if self._bus is None:
            return
        await self._bus.publish(
            make_event(
                EventType.RENDER_STATS,
                source="core.avatar_runtime",
                payload={
                    "fps": self.current_fps,
                    "frames": self._frames,
                    "pushes": self._pushes,
                    "errors": self._errors,
                    "preset": self.expressions.preset,
                    "speaking": self._viseme != "sil" and self._amplitude > 0.02,
                },
            )
        )

    async def _on_safety_kill(self, _event: Event) -> None:
        self.stop()

    # -- diagnostics --------------------------------------------------------
    def status(self) -> dict[str, Any]:
        wardrobe: dict[str, Any] | None = None
        if self.wardrobe is not None:
            progression = self.wardrobe.progression()
            wardrobe = {
                "current": progression["current"],
                "tier": progression["tier"],
                "override": progression["override"],
            }
        settings = self.overlay_settings
        return {
            "running": self._running,
            "target_fps": self.target_fps,
            "fps": self.current_fps,
            "frames": self._frames,
            "frame_pushes": self._pushes,
            "viseme_pushes": self._viseme_pushes,
            "errors": self._errors,
            "preset": self.expressions.preset,
            "speaking": self._viseme != "sil" and self._amplitude > 0.02,
            "last_frame_at": round(self._rendered_at, 4),
            "wardrobe": wardrobe,
            "resolution": getattr(settings, "resolution", None),
            "always_on_top": getattr(settings, "always_on_top", None),
        }

    def detach(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
