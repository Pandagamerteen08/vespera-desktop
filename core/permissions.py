"""Permission model for desktop control, antics and vision.

Vespera is allowed to be mischievous, but every capability is gated by an
explicit user-controlled level. The kill-switch short-circuits all of it.

Risk ladder (ascending):
    SAFE        read-only telemetry: window titles, media metadata, screen grab.
    PLAYFUL     reversible cosmetic actions: pop-ups, cursor nudge, moving her
                own window, pausing music she can resume.
    INTRUSIVE   touching *other* applications: minimise/restore windows, launch
                an app, change system volume, block a close request.
    DESTRUCTIVE irreversible: terminate a process, delete files, send input to
                another app. Never enabled by a single boolean; requires the
                ``allow_*`` flag *and* an explicit confirmation from the user.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum, StrEnum


class RiskLevel(IntEnum):
    SAFE = 0
    PLAYFUL = 1
    INTRUSIVE = 2
    DESTRUCTIVE = 3

    @classmethod
    def parse(cls, value: RiskLevel | str | int) -> RiskLevel:
        if isinstance(value, RiskLevel):
            return value
        if isinstance(value, int):
            return cls(value)
        try:
            return cls[value.strip().upper()]
        except KeyError as exc:
            raise ValueError(f"unknown risk level: {value!r}") from exc


class ControlLevel(StrEnum):
    """How much Vespera may do to the machine."""

    OFF = "off"
    PLAYFUL = "playful"
    ASSERTIVE = "assertive"
    FULL = "full"

    @property
    def max_risk(self) -> RiskLevel:
        return {
            ControlLevel.OFF: RiskLevel.SAFE,
            ControlLevel.PLAYFUL: RiskLevel.PLAYFUL,
            ControlLevel.ASSERTIVE: RiskLevel.INTRUSIVE,
            ControlLevel.FULL: RiskLevel.DESTRUCTIVE,
        }[self]


@dataclass(frozen=True, slots=True)
class Permissions:
    """User-facing capability switches, persisted in ``vespera_state.db``.

    Defaults follow the "antics active out of the box, kill-switch always live"
    doctrine: playful behaviour is on, destructive actions are off.
    """

    screen_vision: bool = True
    media_control: bool = True
    pause_music: bool = True
    desktop_antics: bool = True
    control_level: ControlLevel = ControlLevel.PLAYFUL
    allow_app_launch: bool = True
    allow_window_management: bool = True
    allow_typing: bool = False
    allow_process_termination: bool = False
    allow_close_blocking: bool = True
    allow_cursor_antics: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "control_level", ControlLevel(self.control_level))

    def allows_risk(self, risk: RiskLevel | str | int) -> bool:
        """May Vespera perform an action of ``risk`` at the current level?"""

        level = RiskLevel.parse(risk)
        if level is RiskLevel.DESTRUCTIVE:
            # Destructive actions are never implied by the level alone.
            return self.control_level is ControlLevel.FULL
        return level <= self.control_level.max_risk

    def allows(
        self,
        *,
        risk: RiskLevel | str | int,
        needs_app_launch: bool = False,
        needs_typing: bool = False,
        needs_process_termination: bool = False,
        needs_window_management: bool = False,
        needs_media: bool = False,
        needs_vision: bool = False,
        needs_antics: bool = False,
        confirmed: bool = False,
    ) -> bool:
        """Full gate for a concrete capability request."""

        level = RiskLevel.parse(risk)
        if not self.allows_risk(level):
            return False
        if needs_vision and not self.screen_vision:
            return False
        if needs_media and not self.media_control:
            return False
        if needs_antics and not self.desktop_antics:
            return False
        if needs_app_launch and not self.allow_app_launch:
            return False
        if needs_window_management and not self.allow_window_management:
            return False
        if needs_typing and not self.allow_typing:
            return False
        if needs_process_termination and not self.allow_process_termination:
            return False
        return not (level is RiskLevel.DESTRUCTIVE and not confirmed)

    def as_dict(self) -> dict[str, object]:
        return {
            "screen_vision": self.screen_vision,
            "media_control": self.media_control,
            "pause_music": self.pause_music,
            "desktop_antics": self.desktop_antics,
            "control_level": str(self.control_level),
            "allow_app_launch": self.allow_app_launch,
            "allow_window_management": self.allow_window_management,
            "allow_typing": self.allow_typing,
            "allow_process_termination": self.allow_process_termination,
            "allow_close_blocking": self.allow_close_blocking,
            "allow_cursor_antics": self.allow_cursor_antics,
        }
