"""Windows system-media awareness and the policy that gates her music antics.

GSMTC (``GlobalSystemMediaTransportControlsSession``) exposes the current media
session — title, artist, app, playback status and position — and lets Vespera
pause/play/skip it. The heavy WinRT import is lazy and guarded: on any other
platform everything degrades to "no media", which keeps the rest of the voice
loop running unchanged.

:class:`MediaReactionPolicy` is deliberately pure logic. It owns every rule
about *whether* she may touch the user's music:

* media control and pause permissions must both be granted;
* never pause while the user is in a voice turn (she would be competing with
  the person she is listening to);
* per-track cooldown so she cannot repeatedly stop the same song;
* every pause returns a :class:`ResumeToken` so the exact track and position can
  be resumed — she is possessive, not destructive.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from core.permissions import Permissions

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MediaState:
    """A snapshot of the active media session."""

    title: str = ""
    artist: str = ""
    app: str = ""
    is_playing: bool = False
    position_s: float = 0.0
    volume: float | None = None
    track_id: str = ""

    @property
    def track_key(self) -> str:
        if self.track_id:
            return self.track_id
        return f"{self.app}|{self.artist}|{self.title}"

    @property
    def label(self) -> str:
        if self.artist and self.title:
            return f"{self.artist} — {self.title}"
        return self.title or self.artist or self.app or "unknown media"


@dataclass(frozen=True, slots=True)
class ResumeToken:
    """Everything needed to put the user's music back exactly as it was."""

    track_key: str
    app: str
    title: str
    position_s: float
    volume: float | None
    issued_at: float
    reason: str = "attention"

    @property
    def label(self) -> str:
        return self.title or self.track_key


@dataclass(frozen=True, slots=True)
class MediaDecision:
    """Outcome of a policy evaluation."""

    action: str
    """One of ``none``, ``pause``, ``duck``, ``resume`` or ``deny``."""

    reason: str
    token: ResumeToken | None = None

    @property
    def allowed(self) -> bool:
        return self.action in {"pause", "duck", "resume"}


@runtime_checkable
class MediaController(Protocol):
    """Adapter contract for a platform media session."""

    @property
    def available(self) -> bool: ...

    async def snapshot(self) -> MediaState | None: ...

    async def pause(self) -> bool: ...

    async def play(self) -> bool: ...

    async def next_track(self) -> bool: ...

    async def previous_track(self) -> bool: ...

    async def set_volume(self, level: float) -> bool: ...


class NullMediaController:
    """No-op controller for non-Windows hosts and tests."""

    available = False

    async def snapshot(self) -> MediaState | None:
        return None

    async def pause(self) -> bool:
        return False

    async def play(self) -> bool:
        return False

    async def next_track(self) -> bool:
        return False

    async def previous_track(self) -> bool:
        return False

    async def set_volume(self, level: float) -> bool:
        return False


class WindowsMediaSession:
    """GSMTC-backed media controller for Windows 11.

    Only the session/media-properties calls are implemented here. System volume
    is *not* part of GSMTC — it belongs to WASAPI/``pycaw`` — so
    :meth:`set_volume` reports ``False`` instead of pretending to work.
    """

    def __init__(self) -> None:
        self._manager: object | None = None
        self._cached: MediaState | None = None
        self._import_checked = False
        self._module_available = False

    @property
    def available(self) -> bool:
        if not self._import_checked:
            self._import_checked = True
            try:  # pragma: no cover - Windows only
                from winrt.windows.media.control import (  # noqa: F401
                    GlobalSystemMediaTransportControlsSessionManager,
                )
            except ImportError:
                self._module_available = False
            else:
                self._module_available = True
        return self._module_available

    async def _connect(self) -> object | None:  # pragma: no cover - Windows only
        if self._manager is not None:
            return self._manager
        if not self.available:
            return None
        try:
            from winrt.windows.media.control import (
                GlobalSystemMediaTransportControlsSessionManager as Manager,
            )

            self._manager = await Manager.request_async()
        except Exception:
            log.warning("GSMTC session manager unavailable", exc_info=True)
            self._manager = None
        return self._manager

    async def _current_session(self) -> object | None:  # pragma: no cover - Windows only
        manager = await self._connect()
        if manager is None:
            return None
        try:
            return manager.get_current_session()  # type: ignore[attr-defined]
        except Exception:
            log.debug("GSMTC get_current_session failed", exc_info=True)
            return None

    async def snapshot(self) -> MediaState | None:  # pragma: no cover - Windows only
        session = await self._current_session()
        if session is None:
            self._cached = None
            return None
        try:
            props = await session.try_get_media_properties_async()
            info = session.get_playback_info()
            timeline = session.get_timeline_properties()
            status = getattr(info, "playback_status", None)
            status_name = getattr(status, "name", str(status)).lower()
            position = getattr(timeline, "position", None)
            position_s = float(getattr(position, "total_seconds", lambda: 0.0)())
            state = MediaState(
                title=str(getattr(props, "title", "") or ""),
                artist=str(getattr(props, "artist", "") or ""),
                app=str(getattr(session, "source_app_user_model_id", "") or ""),
                is_playing=status_name in {"playing", "4"},
                position_s=position_s,
            )
        except Exception:
            log.debug("GSMTC snapshot failed", exc_info=True)
            return None
        self._cached = state
        return state

    async def _invoke(self, method: str) -> bool:  # pragma: no cover - Windows only
        session = await self._current_session()
        if session is None:
            return False
        try:
            result = await getattr(session, method)()
        except Exception:
            log.debug("GSMTC %s failed", method, exc_info=True)
            return False
        return bool(result)

    async def pause(self) -> bool:  # pragma: no cover - Windows only
        return await self._invoke("try_pause_async")

    async def play(self) -> bool:  # pragma: no cover - Windows only
        return await self._invoke("try_play_async")

    async def next_track(self) -> bool:  # pragma: no cover - Windows only
        return await self._invoke("try_skip_next_async")

    async def previous_track(self) -> bool:  # pragma: no cover - Windows only
        return await self._invoke("try_skip_previous_async")

    async def set_volume(self, level: float) -> bool:
        """GSMTC has no volume API; use WASAPI (``pycaw``) from the mixer module."""

        return False


class MediaReactionPolicy:
    """Pure decision logic for pause/duck/resume of the user's media."""

    INTENTS = ("attention", "speak", "resume")

    def __init__(
        self,
        permissions: Permissions,
        *,
        cooldown_s: float = 45.0,
        duck_volume: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cooldown_s < 0:
            raise ValueError("cooldown_s must be >= 0")
        if not 0.0 <= duck_volume <= 1.0:
            raise ValueError("duck_volume must be in [0, 1]")
        self._permissions = permissions
        self._cooldown_s = cooldown_s
        self._duck_volume = duck_volume
        self._clock = clock
        self._last_action_at: float = -1e9
        self._last_track_key: str = ""
        self._token: ResumeToken | None = None

    @property
    def permissions(self) -> Permissions:
        return self._permissions

    @property
    def token(self) -> ResumeToken | None:
        return self._token

    @property
    def duck_volume(self) -> float:
        return self._duck_volume

    def update_permissions(self, permissions: Permissions) -> None:
        self._permissions = permissions

    def _cooldown_remaining(self, track_key: str, now: float) -> float:
        if track_key != self._last_track_key:
            return 0.0
        return max(0.0, self._cooldown_s - (now - self._last_action_at))

    def decide(
        self,
        state: MediaState | None,
        *,
        intent: str = "attention",
        user_speaking: bool = False,
        now: float | None = None,
    ) -> MediaDecision:
        """Evaluate ``intent`` against permissions, turn state and cooldown."""

        moment = self._clock() if now is None else now
        if intent not in self.INTENTS:
            return MediaDecision("deny", f"unknown intent {intent!r}")

        if intent == "resume":
            if not self._permissions.media_control:
                return MediaDecision("deny", "media control disabled")
            if self._token is None:
                return MediaDecision("deny", "nothing to resume")
            return MediaDecision("resume", "restoring paused media", self._token)

        if state is None:
            return MediaDecision("none", "no active media session")
        if not self._permissions.media_control:
            return MediaDecision("deny", "media control disabled")
        if user_speaking:
            return MediaDecision("deny", "user turn in progress")

        if intent == "speak":
            if not state.is_playing:
                return MediaDecision("none", "media already paused")
            if state.volume is not None and state.volume <= self._duck_volume:
                return MediaDecision("none", "media already ducked")
            token = self._make_token(state, moment, reason="speech")
            return MediaDecision("duck", "ducking media to speak", token)

        # intent == "attention"
        if not self._permissions.pause_music:
            return MediaDecision("deny", "pausing music is not permitted")
        if not state.is_playing:
            return MediaDecision("none", "media is not playing")
        remaining = self._cooldown_remaining(state.track_key, moment)
        if remaining > 0:
            return MediaDecision("deny", f"cooldown active ({remaining:.1f}s remaining)")
        token = self._make_token(state, moment, reason="attention")
        self._token = token
        self._last_action_at = moment
        self._last_track_key = state.track_key
        return MediaDecision("pause", "pausing media to get attention", token)

    def _make_token(self, state: MediaState, now: float, *, reason: str) -> ResumeToken:
        return ResumeToken(
            track_key=state.track_key,
            app=state.app,
            title=state.label,
            position_s=state.position_s,
            volume=state.volume,
            issued_at=now,
            reason=reason,
        )

    def note_resumed(self) -> None:
        """Drop the resume token after the music has been restored."""

        self._token = None
