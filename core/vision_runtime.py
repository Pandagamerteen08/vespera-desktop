"""Vision runtime: window telemetry every poll, VLM scans only on demand.

Screen understanding must never become a background GPU consumer. This loop:

* polls the foreground window (cheap, Win32 metadata only);
* publishes ``DESKTOP_WINDOW_FOCUS`` when the focused window actually changes;
* asks the trigger policy what (if anything) deserves attention;
* captures a frame and runs the local VLM only for a scan-worthy trigger or an
  explicit :meth:`VisionRuntime.request_scan`;
* rate-limits scans independently of the analyzer, and honours the
  ``screen_vision`` permission both here and inside the analyzer.

The analyzer publishes ``SCENE_OBSERVATION`` itself, so the runtime never
duplicates that event.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from core.events import EventBus, EventType, make_event
from core.permissions import Permissions

if TYPE_CHECKING:  # pragma: no cover - typing only
    from vision_desktop.capture import ScreenCapturer
    from vision_desktop.telemetry import WindowInfo, WindowMonitor
    from vision_desktop.vlm import SceneObservation, VLMAnalyzer

log = logging.getLogger(__name__)

#: Trigger reasons that justify spending a VLM burst. Focus changes alone only
#: update telemetry; they do not scan the screen.
SCAN_TRIGGERS = frozenset({"rival_ai_opened", "game_fullscreen", "long_ide_session"})


class VisionRuntime:
    """Window telemetry plus on-demand, rate-limited screen analysis."""

    def __init__(
        self,
        *,
        capture: ScreenCapturer,
        monitor: WindowMonitor,
        analyzer: VLMAnalyzer,
        trigger_policy: object | None = None,
        permissions: Permissions | None = None,
        bus: EventBus | None = None,
        clock: Callable[[], float] = time.monotonic,
        min_scan_interval_s: float = 8.0,
        poll_interval_s: float = 0.5,
    ) -> None:
        if min_scan_interval_s < 0:
            raise ValueError("min_scan_interval_s must be >= 0")
        if poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be positive")
        self.capture = capture
        self.monitor = monitor
        self.analyzer = analyzer
        self.trigger_policy = trigger_policy
        self.permissions = permissions or Permissions()
        self.min_scan_interval_s = float(min_scan_interval_s)
        self.poll_interval_s = float(poll_interval_s)
        self._bus = bus
        self._clock = clock
        self._running = False
        self._last_signature: str | None = None
        self._last_window: WindowInfo | None = None
        self._last_scan_at: float | None = None
        self._pending_reason: str | None = None
        self._last_observation: SceneObservation | None = None
        self._last_scan_reason = ""
        self.polls = 0
        self.focus_events = 0
        self.scans = 0
        self.skipped_permission = 0
        self.skipped_throttle = 0
        self.errors = 0

    # -- configuration ------------------------------------------------------
    @property
    def running(self) -> bool:
        return self._running

    @property
    def last_observation(self) -> SceneObservation | None:
        return self._last_observation

    def request_scan(self, reason: str = "manual") -> None:
        """Ask for one scan on the next poll (used by chat/context requests)."""

        self._pending_reason = str(reason) or "manual"

    # -- publishing ---------------------------------------------------------
    def _publish_focus(self, window: WindowInfo) -> None:
        self.focus_events += 1
        bus = self._bus
        if bus is None:
            return
        try:
            bus.publish_nowait(
                make_event(
                    EventType.DESKTOP_WINDOW_FOCUS,
                    source="core.vision_runtime",
                    payload={"window": window.as_dict()},
                )
            )
        except Exception:  # pragma: no cover - telemetry must not break the loop
            log.debug("failed to publish window focus", exc_info=True)

    # -- one poll -----------------------------------------------------------
    async def poll_once(self) -> SceneObservation | None:
        """Poll telemetry and, when warranted, run one VLM scan."""

        self.polls += 1
        if not self.permissions.screen_vision:
            self.skipped_permission += 1
            self._pending_reason = None
            return None

        window: WindowInfo | None = None
        try:
            window = self.monitor.active_window()
        except Exception:
            self.errors += 1
            log.debug("window telemetry failed", exc_info=True)

        reasons: set[str] = set()
        if window is not None:
            self._last_window = window
            signature = window.signature
            if signature != self._last_signature:
                self._last_signature = signature
                self._publish_focus(window)
            if self.trigger_policy is not None:
                try:
                    triggers = self.trigger_policy.observe(window)  # type: ignore[attr-defined]
                    reasons = {str(getattr(trigger, "reason", "")) for trigger in triggers}
                except Exception:
                    self.errors += 1
                    log.debug("trigger policy failed", exc_info=True)

        requested = self._pending_reason
        self._pending_reason = None
        should_scan = requested is not None or bool(reasons & SCAN_TRIGGERS)
        if not should_scan:
            return None

        now = self._clock()
        if (
            self._last_scan_at is not None
            and (now - self._last_scan_at) < self.min_scan_interval_s
        ):
            self.skipped_throttle += 1
            return None

        try:
            frame = self.capture.capture()
        except Exception:
            self.errors += 1
            log.debug("screen capture failed", exc_info=True)
            return None
        if frame is None:
            return None

        self.scans += 1
        self._last_scan_at = now
        self._last_scan_reason = requested or ", ".join(sorted(reasons & SCAN_TRIGGERS))
        try:
            observation = await self.analyzer.analyse(frame)
        except Exception:
            self.errors += 1
            log.exception("VLM analysis failed")
            return None
        if observation is not None:
            self._last_observation = observation
        return observation

    async def run(self) -> None:
        """Poll until :meth:`stop`; never raises from the loop body."""

        if self._running:
            raise RuntimeError("vision runtime is already running")
        self._running = True
        try:
            while self._running:
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    raise
                except Exception:  # pragma: no cover - defensive
                    self.errors += 1
                    log.exception("vision poll failed")
                await asyncio.sleep(self.poll_interval_s)
        finally:
            self._running = False

    def stop(self) -> None:
        self._running = False

    # -- diagnostics --------------------------------------------------------
    def status(self) -> dict[str, Any]:
        window = self._last_window
        observation = self._last_observation
        return {
            "running": self._running,
            "polls": self.polls,
            "focus_events": self.focus_events,
            "scans": self.scans,
            "skipped_permission": self.skipped_permission,
            "skipped_throttle": self.skipped_throttle,
            "errors": self.errors,
            "last_scan_reason": self._last_scan_reason,
            "last_window": window.summary() if window is not None else None,
            "last_observation": observation.summary if observation is not None else None,
            "screen_vision": self.permissions.screen_vision,
            "capture": _capture_status(self.capture),
        }


def _capture_status(capture: object) -> dict[str, Any] | None:
    stats = getattr(capture, "stats", None)
    if callable(stats):
        try:
            value = stats()
        except Exception:  # pragma: no cover - diagnostics must not raise
            return None
        if isinstance(value, dict):
            return value
    frames = getattr(capture, "frames", None)
    if isinstance(frames, list):
        return {"frames": len(frames)}
    return None
