"""Proactive behaviour scoring.

Proactivity must feel alive but never spammy: ten quiet minutes should earn a
glance, not a wall of pop-ups. The engine scores contextual candidates against
the relationship state and user-set proactivity, applies per-kind cooldowns and
returns a priority-ordered list. The orchestrator decides which intents it is
permitted to execute (antics off, music control off, and so on).
"""

from __future__ import annotations

import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from core.events import Priority


class ProactiveKind(StrEnum):
    IDLE_GLANCE = "idle_glance"
    IDLE_REMARK = "idle_remark"
    IDLE_POPUP = "idle_popup"
    IDLE_ANTICS = "idle_antics"
    RIVAL_JEALOUSY = "rival_jealousy"
    LATE_NIGHT_NAG = "late_night_nag"
    STRETCH_BREAK = "stretch_break"
    MUSIC_DUET = "music_duet"
    CHECK_IN = "check_in"
    LOW_BATTERY = "low_battery"
    WELCOME_BACK = "welcome_back"


@dataclass(frozen=True, slots=True)
class ProactiveContext:
    """Everything the engine needs, gathered once per tick."""

    now_hour: int
    idle_seconds: float
    since_last_user_turn_s: float
    session_minutes: float = 0.0
    fullscreen_game: bool = False
    music_playing: bool = False
    rival_ai_open: bool = False
    user_speaking: bool = False
    user_visible: bool = True
    battery_percent: float | None = None
    tone: str = "playful"
    intimacy_tier: int = 0
    proactivity: float = 0.55
    activity: str = "unknown"


@dataclass(frozen=True, slots=True)
class ProactiveIntent:
    kind: ProactiveKind
    weight: float
    priority: Priority
    actions: tuple[str, ...]
    message_key: str
    cooldown_s: float

    def as_payload(self) -> dict[str, object]:
        return {
            "kind": str(self.kind),
            "weight": round(self.weight, 4),
            "priority": int(self.priority),
            "actions": list(self.actions),
            "message_key": self.message_key,
        }


@dataclass(frozen=True, slots=True)
class _Candidate:
    kind: ProactiveKind
    base_weight: float
    priority: Priority
    actions: tuple[str, ...]
    message_key: str
    cooldown_s: float
    min_proactivity: float = 0.0


#: Candidate table. Cooldowns are deliberately generous for anything visible.
_CANDIDATES: tuple[_Candidate, ...] = (
    _Candidate(
        ProactiveKind.IDLE_GLANCE,
        base_weight=0.25,
        priority=Priority.PROACTIVE,
        actions=("avatar.gaze_at_user",),
        message_key="idle_glance",
        cooldown_s=180,
        min_proactivity=0.0,
    ),
    _Candidate(
        ProactiveKind.IDLE_REMARK,
        base_weight=0.45,
        priority=Priority.PROACTIVE,
        actions=("avatar.expression:impatient", "tts.speak:idle_remark"),
        message_key="idle_remark",
        cooldown_s=600,
        min_proactivity=0.25,
    ),
    _Candidate(
        ProactiveKind.IDLE_POPUP,
        base_weight=0.6,
        priority=Priority.DESKTOP_TRIGGER,
        actions=("antics.popup:idle",),
        message_key="idle_popup",
        cooldown_s=1200,
        min_proactivity=0.45,
    ),
    _Candidate(
        ProactiveKind.IDLE_ANTICS,
        base_weight=0.75,
        priority=Priority.DESKTOP_TRIGGER,
        actions=("antics.escalate", "audio.pause_music"),
        message_key="idle_antics",
        cooldown_s=2400,
        min_proactivity=0.6,
    ),
    _Candidate(
        ProactiveKind.RIVAL_JEALOUSY,
        base_weight=0.55,
        priority=Priority.DESKTOP_TRIGGER,
        actions=("avatar.expression:jealous", "antics.popup:rival", "tts.speak:rival_jealousy"),
        message_key="rival_jealousy",
        cooldown_s=900,
        min_proactivity=0.2,
    ),
    _Candidate(
        ProactiveKind.LATE_NIGHT_NAG,
        base_weight=0.5,
        priority=Priority.PROACTIVE,
        actions=("tts.speak:late_night", "avatar.expression:concerned"),
        message_key="late_night_nag",
        cooldown_s=3600,
        min_proactivity=0.15,
    ),
    _Candidate(
        ProactiveKind.STRETCH_BREAK,
        base_weight=0.35,
        priority=Priority.PROACTIVE,
        actions=("tts.speak:stretch_break",),
        message_key="stretch_break",
        cooldown_s=5400,
        min_proactivity=0.3,
    ),
    _Candidate(
        ProactiveKind.MUSIC_DUET,
        base_weight=0.4,
        priority=Priority.PROACTIVE,
        actions=("avatar.dance", "avatar.gaze_at_user"),
        message_key="music_duet",
        cooldown_s=1800,
        min_proactivity=0.35,
    ),
    _Candidate(
        ProactiveKind.CHECK_IN,
        base_weight=0.35,
        priority=Priority.PROACTIVE,
        actions=("tts.speak:check_in",),
        message_key="check_in",
        cooldown_s=3600,
        min_proactivity=0.4,
    ),
    _Candidate(
        ProactiveKind.LOW_BATTERY,
        base_weight=0.8,
        priority=Priority.DESKTOP_TRIGGER,
        actions=("tts.speak:low_battery", "system.show_battery_warning"),
        message_key="low_battery",
        cooldown_s=1800,
        min_proactivity=0.0,
    ),
)

#: Tone multipliers — a sharp or possessive Vespera escalates faster, a devoted
#: one is gentler about it.
_TONE_MULTIPLIER: Mapping[str, float] = {
    "sharp": 1.35,
    "possessive": 1.25,
    "tsundere": 1.1,
    "playful": 1.0,
    "devoted": 0.9,
}


class ProactiveEngine:
    """Deterministic scorer with cooldown bookkeeping."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        seed: int | None = None,
        threshold: float = 0.18,
    ) -> None:
        self._clock = clock or time.time
        self._rng = random.Random(seed)
        self._threshold = threshold
        self._last_emitted: dict[ProactiveKind, float] = {}

    def _available(self, kind: ProactiveKind, cooldown_s: float, now: float) -> bool:
        last = self._last_emitted.get(kind, -1e18)
        return now - last >= cooldown_s

    def mark_emitted(self, kind: ProactiveKind | str, *, at: float | None = None) -> None:
        self._last_emitted[ProactiveKind(kind)] = (
            float(at) if at is not None else self._clock()
        )

    def cooldown_remaining(self, kind: ProactiveKind | str) -> float:
        for candidate in _CANDIDATES:
            if candidate.kind == ProactiveKind(kind):
                last = self._last_emitted.get(candidate.kind)
                if last is None:
                    return 0.0
                return max(0.0, candidate.cooldown_s - (self._clock() - last))
        return 0.0

    # -- scoring ------------------------------------------------------------
    def evaluate(self, ctx: ProactiveContext) -> list[ProactiveIntent]:
        """Return candidate intents, strongest first. Never raises for a quiet user."""

        if ctx.user_speaking or not ctx.user_visible:
            return []

        # Exclusive fullscreen games get silence except for battery warnings.
        allow_during_game = {ProactiveKind.LOW_BATTERY}

        now = self._clock()
        proactivity = min(1.0, max(0.0, ctx.proactivity))
        tone_multiplier = _TONE_MULTIPLIER.get(ctx.tone, 1.0)
        intents: list[ProactiveIntent] = []

        for candidate in _CANDIDATES:
            if ctx.fullscreen_game and candidate.kind not in allow_during_game:
                continue
            if proactivity < candidate.min_proactivity:
                continue
            if not self._available(candidate.kind, candidate.cooldown_s, now):
                continue

            weight = self._score(candidate.kind, candidate.base_weight, ctx)
            if weight <= 0:
                continue
            weight *= proactivity * tone_multiplier
            # Small jitter so repeated idle ticks do not produce identical
            # ordering forever; seeded RNG keeps tests deterministic.
            weight *= 0.95 + self._rng.random() * 0.1
            if weight < self._threshold:
                continue
            intents.append(
                ProactiveIntent(
                    kind=candidate.kind,
                    weight=round(weight, 4),
                    priority=candidate.priority,
                    actions=candidate.actions,
                    message_key=candidate.message_key,
                    cooldown_s=candidate.cooldown_s,
                )
            )

        intents.sort(key=lambda intent: (-intent.weight, int(intent.priority), intent.kind))
        return intents

    def _score(self, kind: ProactiveKind, base: float, ctx: ProactiveContext) -> float:
        idle_min = ctx.idle_seconds / 60.0

        if kind is ProactiveKind.IDLE_GLANCE:
            return base * min(1.0, idle_min / 5.0)
        if kind is ProactiveKind.IDLE_REMARK:
            if idle_min < 8:
                return 0.0
            return base * min(1.5, idle_min / 10.0) * (0.6 + ctx.intimacy_tier * 0.12)
        if kind is ProactiveKind.IDLE_POPUP:
            if idle_min < 20:
                return 0.0
            return base * min(1.6, idle_min / 25.0) * (0.7 + ctx.intimacy_tier * 0.1)
        if kind is ProactiveKind.IDLE_ANTICS:
            if idle_min < 40:
                return 0.0
            return base * min(1.8, idle_min / 45.0)
        if kind is ProactiveKind.RIVAL_JEALOUSY:
            if not ctx.rival_ai_open:
                return 0.0
            possessive_boost = {"possessive": 1.5, "sharp": 1.35}.get(ctx.tone, 1.0)
            return base * possessive_boost
        if kind is ProactiveKind.LATE_NIGHT_NAG:
            if not (ctx.now_hour >= 1 and ctx.now_hour < 5):
                return 0.0
            return base * (1.0 + min(1.0, ctx.session_minutes / 240.0))
        if kind is ProactiveKind.STRETCH_BREAK:
            if ctx.session_minutes < 150:
                return 0.0
            return base * min(1.5, ctx.session_minutes / 180.0)
        if kind is ProactiveKind.MUSIC_DUET:
            if not ctx.music_playing:
                return 0.0
            return base * (0.5 + ctx.intimacy_tier * 0.15)
        if kind is ProactiveKind.CHECK_IN:
            if ctx.since_last_user_turn_s < 600:
                return 0.0
            return base * min(1.5, ctx.since_last_user_turn_s / 900.0)
        if kind is ProactiveKind.LOW_BATTERY:
            if ctx.battery_percent is None or ctx.battery_percent > 20:
                return 0.0
            return base * (1.0 + (20.0 - ctx.battery_percent) / 20.0)
        return 0.0


def context_from_bus_payload(payload: Mapping[str, object], **defaults: object) -> ProactiveContext:
    """Convenience adapter used by the orchestrator's tick handler."""

    merged: dict[str, object] = dict(defaults)
    merged.update(payload)
    merged.pop("ts", None)
    known = set(ProactiveContext.__dataclass_fields__)
    filtered = {key: value for key, value in merged.items() if key in known}
    return ProactiveContext(**filtered)  # type: ignore[arg-type]
