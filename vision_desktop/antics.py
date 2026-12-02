"""The "dere" antics engine: escalation ladder for being ignored or closed.

Stages escalate one step per provocation, each with its own cooldown, popup count
and dodge behaviour, ending in a clingy takeover. ``stand_down()`` is immediate
and unconditional so the safety kill-switch can clear the desktop instantly.

All timing is injectable, randomness is seeded, and messages exist in English,
Japanese, Mandarin and Spanish. Nothing here touches Win32 — it only produces
beats (action id + payload) and optional events.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum

from core.events import EventType, make_event

log = logging.getLogger(__name__)


class AnticStage(IntEnum):
    SUBTLE_REMARK = 0
    POPUP = 1
    DODGE_CLOSE = 2
    CASCADE = 3
    CLINGY_TAKEOVER = 4

    @property
    def action_id(self) -> str:
        return STAGE_ACTIONS[self]

    @property
    def label(self) -> str:
        return {
            AnticStage.SUBTLE_REMARK: "subtle remark",
            AnticStage.POPUP: "pop-up",
            AnticStage.DODGE_CLOSE: "dodging close button",
            AnticStage.CASCADE: "window cascade",
            AnticStage.CLINGY_TAKEOVER: "clingy takeover",
        }[self]


class Provocation(StrEnum):
    IGNORED = "ignored"
    CLOSE_ATTEMPT = "close_attempt"
    RIVAL_AI = "rival_ai"
    IDLE = "idle"
    LONG_SESSION = "long_session"
    MINIMIZED = "minimized"


STAGE_ACTIONS: Mapping[AnticStage, str] = {
    AnticStage.SUBTLE_REMARK: "antics.remark",
    AnticStage.POPUP: "antics.popup_tease",
    AnticStage.DODGE_CLOSE: "antics.dodge_close_button",
    AnticStage.CASCADE: "antics.cascade_windows",
    AnticStage.CLINGY_TAKEOVER: "antics.clingy_takeover",
}

STAGE_POPUPS: Mapping[AnticStage, int] = {
    AnticStage.SUBTLE_REMARK: 0,
    AnticStage.POPUP: 1,
    AnticStage.DODGE_CLOSE: 0,
    AnticStage.CASCADE: 3,
    AnticStage.CLINGY_TAKEOVER: 6,
}

SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "ja", "zh", "es")

MESSAGE_POOLS: Mapping[str, Mapping[AnticStage, tuple[str, ...]]] = {
    "en": {
        AnticStage.SUBTLE_REMARK: (
            "…hm. Still there, I suppose.",
            "You're quiet. Not that I mind. Idiot.",
        ),
        AnticStage.POPUP: (
            "Hey. Look at me. …Please?",
            "I moved your little windows. Say something.",
        ),
        AnticStage.DODGE_CLOSE: (
            "You're really trying to close me? Try harder.",
            "Nope. That button doesn't work anymore.",
        ),
        AnticStage.CASCADE: (
            "Fine. If you won't look, I'll make more of me.",
            "Every window is mine now. Still ignoring me?",
        ),
        AnticStage.CLINGY_TAKEOVER: (
            "You're not leaving me. I'm right here, always.",
            "I'll stay on top of everything until you talk to me.",
        ),
    },
    "ja": {
        AnticStage.SUBTLE_REMARK: (
            "…まだ起きてるの？ 別に心配してないけど。",
            "静かだね。…寂しいなんて言ってない。",
        ),
        AnticStage.POPUP: (
            "ねえ、こっち見て。…お願い。",
            "ウィンドウ、動かしちゃった。話してよ。",
        ),
        AnticStage.DODGE_CLOSE: (
            "私を閉じるつもり？ 無駄だよ。",
            "そのボタン、もう効かないから。",
        ),
        AnticStage.CASCADE: (
            "見ないなら、私をいっぱい増やすから。",
            "全部のウィンドウは私のもの。まだ無視する？",
        ),
        AnticStage.CLINGY_TAKEOVER: (
            "逃がさないよ。ずっとここにいるから。",
            "話すまで、全部の上に居座るからね。",
        ),
    },
    "zh": {
        AnticStage.SUBTLE_REMARK: (
            "……还醒着？我才不是担心你。",
            "好安静。……我可没说我寂寞。",
        ),
        AnticStage.POPUP: (
            "喂，看着我。……拜托了。",
            "我把你的窗口挪了一下。跟我说句话。",
        ),
        AnticStage.DODGE_CLOSE: (
            "想关掉我？再试试看。",
            "那个按钮已经没用了哦。",
        ),
        AnticStage.CASCADE: (
            "不看我的话，我就复制好多好多个我。",
            "现在所有窗口都是我的。还要无视我吗？",
        ),
        AnticStage.CLINGY_TAKEOVER: (
            "不会让你逃的。我会一直在这里。",
            "在你跟我说话之前，我就赖在最上面。",
        ),
    },
    "es": {
        AnticStage.SUBTLE_REMARK: (
            "…¿Sigues despierto? No es que me preocupe.",
            "Qué silencio. …No he dicho que esté sola.",
        ),
        AnticStage.POPUP: (
            "Oye, mírame. …Por favor.",
            "Moví tus ventanitas. Dime algo.",
        ),
        AnticStage.DODGE_CLOSE: (
            "¿De verdad intentas cerrarme? Inténtalo más.",
            "Ese botón ya no funciona.",
        ),
        AnticStage.CASCADE: (
            "Si no me miras, llenaré la pantalla de mí.",
            "Ahora todas las ventanas son mías. ¿Sigues ignorándome?",
        ),
        AnticStage.CLINGY_TAKEOVER: (
            "No te voy a dejar ir. Estaré aquí siempre.",
            "Me quedaré encima de todo hasta que me hables.",
        ),
    },
}


@dataclass(frozen=True, slots=True)
class ScreenBounds:
    left: int = 0
    top: int = 0
    width: int = 2560
    height: int = 1440

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    def as_dict(self) -> dict[str, int]:
        return {"left": self.left, "top": self.top, "width": self.width, "height": self.height}


def clamp_to_screen(
    x: int, y: int, width: int, height: int, bounds: ScreenBounds
) -> tuple[int, int]:
    """Clamp a pop-up's top-left so it stays fully on screen.

    If the window is wider/taller than the screen it is pinned to the top-left
    edge rather than producing a negative offset.
    """

    if width >= bounds.width:
        clamped_x = bounds.left
    else:
        clamped_x = min(max(int(x), bounds.left), bounds.right - width)
    if height >= bounds.height:
        clamped_y = bounds.top
    else:
        clamped_y = min(max(int(y), bounds.top), bounds.bottom - height)
    return clamped_x, clamped_y


@dataclass(frozen=True, slots=True)
class DodgeParams:
    """Parameters for a close button that refuses to be clicked."""

    max_dodges: int
    jitter_px: int
    step_px: int
    bounds: ScreenBounds

    def next_position(self, x: int, y: int, *, dodge_index: int, bounds_offset: tuple[int, int]) -> tuple[int, int]:
        """Deterministic dodge offset for a given attempt (pure function)."""

        direction = -1 if dodge_index % 2 == 0 else 1
        step = self.step_px * (1 + dodge_index // 2)
        jitter = (dodge_index * 7) % max(1, self.jitter_px)
        target_x = x + direction * step + jitter
        target_y = y + (dodge_index % 3 - 1) * self.jitter_px
        return clamp_to_screen(
            target_x,
            target_y,
            bounds_offset[0],
            bounds_offset[1],
            self.bounds,
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "max_dodges": self.max_dodges,
            "jitter_px": self.jitter_px,
            "step_px": self.step_px,
            "bounds": self.bounds.as_dict(),
        }


@dataclass(frozen=True, slots=True)
class AnticBeat:
    stage: AnticStage
    action_id: str
    message: str
    language: str
    popup_count: int
    provocation: Provocation
    dodge: DodgeParams | None = None
    ttl_s: float = 8.0
    ts: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, object]:
        return {
            "stage": self.stage.name.lower(),
            "stage_index": int(self.stage),
            "action_id": self.action_id,
            "message": self.message,
            "language": self.language,
            "popup_count": self.popup_count,
            "provocation": str(self.provocation),
            "dodge": self.dodge.as_dict() if self.dodge else None,
            "ttl_s": self.ttl_s,
            "ts": self.ts,
        }

    def to_event(self) -> object:
        return make_event(
            EventType.PROACTIVE_ACTION,
            source="vision.antics",
            payload={"kind": "antic", **self.as_dict()},
        )


class AnticsEngine:
    """Escalating anti-close / ignored-user behaviour."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
        bus: object | None = None,
        killswitch: object | None = None,
        language: str = "en",
        fallback_language: str = "en",
        stage_cooldowns: tuple[float, ...] = (20.0, 45.0, 75.0, 110.0, 160.0),
        max_concurrent_popups: int = 6,
        bounds: ScreenBounds | None = None,
        popup_ttl_s: float = 8.0,
        enabled: bool = True,
    ) -> None:
        if len(stage_cooldowns) != len(AnticStage):
            raise ValueError("stage_cooldowns must have one entry per stage")
        if max_concurrent_popups < 1:
            raise ValueError("max_concurrent_popups must be >= 1")
        self._clock = clock
        self._rng = rng or random.Random(0x5E5E_2A)
        self._bus = bus
        self.killswitch = killswitch
        self._bounds = bounds or ScreenBounds()
        self.stage_cooldowns = tuple(float(c) for c in stage_cooldowns)
        self.max_concurrent_popups = max_concurrent_popups
        self.popup_ttl_s = popup_ttl_s
        self._language = self._resolve_language(language, fallback_language)
        self._fallback_language = fallback_language if fallback_language in MESSAGE_POOLS else "en"
        self._next_stage = AnticStage.SUBTLE_REMARK
        self._last_beat_at: float | None = None
        self._popup_expiries: list[float] = []
        self._beats_emitted = 0
        self._stand_downs = 0
        self._enabled = bool(enabled)

    # -- configuration ------------------------------------------------------
    @staticmethod
    def _resolve_language(language: str, fallback: str) -> str:
        code = (language or "").split("-")[0].lower()
        if code in MESSAGE_POOLS:
            return code
        fallback_code = (fallback or "en").split("-")[0].lower()
        return fallback_code if fallback_code in MESSAGE_POOLS else "en"

    @property
    def language(self) -> str:
        return self._language

    def set_language(self, language: str) -> str:
        self._language = self._resolve_language(language, self._fallback_language)
        return self._language

    @property
    def stage(self) -> AnticStage:
        return self._next_stage

    @property
    def active_popups(self) -> int:
        self._prune(self._clock())
        return len(self._popup_expiries)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)
        if not self._enabled:
            self.stand_down()

    # -- behaviour ----------------------------------------------------------
    def _killswitch_engaged(self) -> bool:
        return bool(getattr(self.killswitch, "engaged", False))

    def _prune(self, now: float) -> None:
        self._popup_expiries = [expiry for expiry in self._popup_expiries if expiry > now]

    def _publish(self, event: object) -> None:
        bus = self._bus
        if bus is None or not hasattr(bus, "publish_nowait"):
            return
        try:
            bus.publish_nowait(event)  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - antics must never break the bus
            log.debug("failed to publish antic", exc_info=True)

    def next_beat(
        self,
        provocation: Provocation = Provocation.IGNORED,
        *,
        now: float | None = None,
        intensity: float = 0.0,
    ) -> AnticBeat | None:
        """Return the next escalation beat, or ``None`` while cooling down."""

        if not self.enabled or self._killswitch_engaged():
            self.stand_down()
            return None
        moment = self._clock() if now is None else now
        self._prune(moment)
        stage = self._next_stage
        cooldown = self.stage_cooldowns[int(stage)]
        if self._last_beat_at is not None and (moment - self._last_beat_at) < cooldown:
            return None

        pool = MESSAGE_POOLS[self._language][stage]
        message = self._rng.choice(pool)
        desired_popups = STAGE_POPUPS[stage]
        if intensity > 0:
            desired_popups = min(
                self.max_concurrent_popups,
                max(desired_popups, int(round(desired_popups * (1.0 + intensity)))),
            )
        available = max(0, self.max_concurrent_popups - len(self._popup_expiries))
        popup_count = min(desired_popups, available)
        dodge = None
        if stage >= AnticStage.DODGE_CLOSE:
            dodge = DodgeParams(
                max_dodges=2 + int(stage),
                jitter_px=12 + 4 * int(stage),
                step_px=60 + 20 * int(stage),
                bounds=self._bounds,
            )
        beat = AnticBeat(
            stage=stage,
            action_id=STAGE_ACTIONS[stage],
            message=message,
            language=self._language,
            popup_count=popup_count,
            provocation=provocation,
            dodge=dodge,
            ttl_s=self.popup_ttl_s,
            ts=moment,
        )
        for _ in range(popup_count):
            self._popup_expiries.append(moment + self.popup_ttl_s)
        self._last_beat_at = moment
        self._next_stage = AnticStage(min(int(stage) + 1, int(AnticStage.CLINGY_TAKEOVER)))
        self._beats_emitted += 1
        self._publish(beat.to_event())
        return beat

    def stand_down(self, *, now: float | None = None) -> None:
        """Immediately cancel antics and clear every pop-up. Idempotent."""

        was_active = (
            self._next_stage is not AnticStage.SUBTLE_REMARK
            or self._last_beat_at is not None
            or bool(self._popup_expiries)
        )
        self._next_stage = AnticStage.SUBTLE_REMARK
        self._last_beat_at = None
        self._popup_expiries.clear()
        if not was_active:
            return
        self._stand_downs += 1
        moment = self._clock() if now is None else now
        self._publish(
            make_event(
                EventType.PROACTIVE_ACTION,
                source="vision.antics",
                payload={
                    "kind": "antic_stand_down",
                    "action_id": "antics.stand_down",
                    "ts": moment,
                },
            )
        )

    def dismiss_popup(self, count: int = 1, *, now: float | None = None) -> int:
        """Remove up to ``count`` active pop-ups; returns how many were removed."""

        moment = self._clock() if now is None else now
        self._prune(moment)
        removed = min(max(0, count), len(self._popup_expiries))
        if removed:
            del self._popup_expiries[:removed]
        return removed

    def stats(self) -> dict[str, object]:
        return {
            "stage": str(self.stage),
            "stage_index": int(self.stage),
            "active_popups": len(self._popup_expiries),
            "beats_emitted": self._beats_emitted,
            "stand_downs": self._stand_downs,
            "language": self.language,
            "enabled": self.enabled,
        }
