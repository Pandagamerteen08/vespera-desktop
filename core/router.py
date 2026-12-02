"""Intent router: the single gate between "she wants to" and "she did it".

Proactive thoughts, antics and the customization menu all express themselves as
action ids (``avatar.expression:jealous``, ``antics.escalate``,
``audio.pause_music``). This router resolves those ids to handlers, applies the
permission ladder, kill-switch, destructive-confirmation rule and per-action
cooldowns, then records an audit trail. No subsystem is imported here, which
keeps the gate testable with simple fakes.
"""

from __future__ import annotations

import inspect
import logging
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from core.events import EventBus, EventType, make_event
from core.permissions import Permissions, RiskLevel

log = logging.getLogger(__name__)

#: Short capability names used in action rules → Permissions.allows kwargs.
_CAPABILITY_FLAGS: Mapping[str, str] = {
    "vision": "needs_vision",
    "media": "needs_media",
    "antics": "needs_antics",
    "app_launch": "needs_app_launch",
    "window_management": "needs_window_management",
    "typing": "needs_typing",
    "process_termination": "needs_process_termination",
}

DEFAULT_LINES: Mapping[str, str] = {
    "idle_glance": "",
    "idle_remark": "…you're still there, aren't you. Say something.",
    "idle_popup": "Look at me. Just once.",
    "idle_antics": "Fine. Be that way. I'll make you look.",
    "rival_jealousy": "Who is that? …I don't care. I really don't.",
    "late_night": "It's late. You're not a machine. Go to bed. …Not like that, idiot.",
    "stretch_break": "Stand up. Stretch. You've been staring at that screen for hours.",
    "check_in": "Hey. You've gone quiet. I'm still here.",
    "low_battery": "Your battery is nearly dead. Plug it in before I get worried.",
    "barge_in": "Excuse me? I was talking.",
}


class ActionStatus(StrEnum):
    EXECUTED = "executed"
    DENIED = "denied"
    UNSUPPORTED = "unsupported"
    THROTTLED = "throttled"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ActionOutcome:
    action: str
    status: ActionStatus
    risk: RiskLevel
    detail: str = ""
    result: Any = None
    at: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status is ActionStatus.EXECUTED

    def as_dict(self) -> dict[str, Any]:
        result = self.result
        if hasattr(result, "as_dict"):
            try:
                result = result.as_dict()  # type: ignore[union-attr]
            except Exception:  # pragma: no cover - defensive
                result = repr(result)
        elif result is not None and not isinstance(result, (str, int, float, bool, list, dict)):
            result = repr(result)
        return {
            "action": self.action,
            "status": str(self.status),
            "risk": self.risk.name.lower(),
            "detail": self.detail,
            "result": result,
            "at": self.at,
        }


@dataclass(slots=True)
class ActionRule:
    action: str
    handler: Callable[..., Any]
    risk: RiskLevel = RiskLevel.PLAYFUL
    cooldown_s: float = 0.0
    needs: tuple[str, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        unknown = set(self.needs) - set(_CAPABILITY_FLAGS)
        if unknown:
            raise ValueError(f"unknown capability flags in action {self.action!r}: {sorted(unknown)}")
        if self.cooldown_s < 0:
            raise ValueError("cooldown_s must be >= 0")


class ActionRouter:
    """Resolves, authorises and executes action ids."""

    def __init__(
        self,
        permissions: Permissions,
        *,
        killswitch: object | None = None,
        bus: EventBus | None = None,
        clock: Callable[[], float] = time.monotonic,
        speak: Callable[[str], Any] | None = None,
        lines: Mapping[str, str] | None = None,
        notify: Callable[[str], Any] | None = None,
        audit_size: int = 64,
    ) -> None:
        self.permissions = permissions
        self.killswitch = killswitch
        self._bus = bus
        self._clock = clock
        self._speak = speak
        self._lines = {**DEFAULT_LINES, **dict(lines or {})}
        self._notify = notify
        self._avatar: object | None = None
        self._antics: object | None = None
        self._media: object | None = None
        self._rules: dict[str, ActionRule] = {}
        self._last_run: dict[str, float] = {}
        self.audit: deque[ActionOutcome] = deque(maxlen=max(1, audit_size))
        self.counts = {status: 0 for status in ActionStatus}

    # -- registration -------------------------------------------------------
    def register(self, rule: ActionRule) -> None:
        if rule.action in self._rules:
            raise ValueError(f"action {rule.action!r} is already registered")
        self._rules[rule.action] = rule

    def register_many(self, rules: Iterable[ActionRule]) -> None:
        for rule in rules:
            self.register(rule)

    def register_defaults(
        self,
        *,
        avatar: object | None = None,
        antics: object | None = None,
        media: object | None = None,
    ) -> None:
        """Attach the live subsystems used by dynamic action ids."""

        self._avatar = avatar
        self._antics = antics
        self._media = media

    def known_actions(self) -> tuple[str, ...]:
        dynamic = (
            "avatar.expression:<preset>",
            "avatar.outfit:<id>",
            "avatar.gaze_at_user",
            "avatar.dance",
            "tts.speak:<key>",
            "antics.*",
            "audio.pause_music",
            "audio.resume_music",
            "system.show_battery_warning",
        )
        return tuple(sorted(self._rules)) + dynamic

    # -- execution ----------------------------------------------------------
    async def execute(
        self,
        action: str,
        *,
        confirmed: bool = False,
        now: float | None = None,
        **kwargs: Any,
    ) -> ActionOutcome:
        moment = self._clock() if now is None else float(now)
        name = str(action).strip()
        if not name:
            return self._record(ActionOutcome("", ActionStatus.UNSUPPORTED, RiskLevel.SAFE, "empty action", at=moment))

        rule = self._rules.get(name) or self._dynamic_rule(name, moment)
        if rule is None:
            return self._record(
                ActionOutcome(name, ActionStatus.UNSUPPORTED, RiskLevel.SAFE, "no handler for action", at=moment)
            )

        if self._killswitch_engaged():
            return self._record(
                ActionOutcome(name, ActionStatus.DENIED, rule.risk, "safety kill-switch engaged", at=moment)
            )

        flags = {_CAPABILITY_FLAGS[need]: True for need in rule.needs}
        if not self.permissions.allows(risk=rule.risk, confirmed=confirmed, **flags):
            return self._record(
                ActionOutcome(
                    name,
                    ActionStatus.DENIED,
                    rule.risk,
                    "blocked by permissions or missing confirmation",
                    at=moment,
                )
            )

        remaining = self._cooldown_remaining(name, rule, moment)
        if remaining > 0:
            return self._record(
                ActionOutcome(
                    name,
                    ActionStatus.THROTTLED,
                    rule.risk,
                    f"cooldown {remaining:.1f}s remaining",
                    at=moment,
                )
            )

        try:
            result = rule.handler(**kwargs)
            if inspect.isawaitable(result):
                result = await result
        except PermissionError as exc:
            return self._record(ActionOutcome(name, ActionStatus.DENIED, rule.risk, str(exc), at=moment))
        except Exception as exc:
            log.exception("action %s failed", name)
            return self._record(
                ActionOutcome(name, ActionStatus.FAILED, rule.risk, f"{type(exc).__name__}: {exc}", at=moment)
            )

        self._last_run[name] = moment
        return self._record(
            ActionOutcome(name, ActionStatus.EXECUTED, rule.risk, rule.description, result=result, at=moment)
        )

    async def execute_many(
        self,
        actions: Sequence[str],
        *,
        confirmed: bool = False,
        now: float | None = None,
    ) -> list[ActionOutcome]:
        outcomes: list[ActionOutcome] = []
        for action in actions:
            outcomes.append(await self.execute(action, confirmed=confirmed, now=now))
        return outcomes

    # -- dynamic rules ------------------------------------------------------
    def _dynamic_rule(self, action: str, moment: float) -> ActionRule | None:  # noqa: ARG002 - reserved
        def require(obj: object | None, attr: str) -> bool:
            return obj is not None and callable(getattr(obj, attr, None))

        if action.startswith("avatar.expression:"):
            preset = action.split(":", 1)[1].strip()
            if not preset or not require(self._avatar, "set_emotion"):
                return None
            return ActionRule(
                action,
                lambda: self._avatar.set_emotion(preset),  # type: ignore[union-attr]
                risk=RiskLevel.PLAYFUL,
                description=f"expression {preset}",
            )

        if action == "avatar.gaze_at_user":
            if not require(self._avatar, "set_gaze"):
                return None
            return ActionRule(action, lambda: self._avatar.set_gaze(0.0, 0.0), risk=RiskLevel.SAFE)

        if action == "avatar.dance":
            if not require(self._avatar, "set_emotion"):
                return None

            def dance() -> str:
                self._avatar.set_emotion("playful", intensity=0.9)  # type: ignore[union-attr]
                return "dance"

            return ActionRule(action, dance, risk=RiskLevel.PLAYFUL, cooldown_s=30.0)

        if action.startswith("avatar.outfit:"):
            outfit_id = action.split(":", 1)[1].strip()
            if not outfit_id or not require(self._avatar, "equip_outfit"):
                return None
            return ActionRule(
                action,
                lambda: self._avatar.equip_outfit(outfit_id),  # type: ignore[union-attr]
                risk=RiskLevel.PLAYFUL,
                cooldown_s=2.0,
            )

        if action.startswith("tts.speak:"):
            key = action.split(":", 1)[1].strip()
            if not key or self._speak is None:
                return None
            text = self._lines.get(key, "")
            if not text:
                return None
            return ActionRule(
                action,
                lambda: self._speak(text),  # type: ignore[misc]
                risk=RiskLevel.SAFE,
                cooldown_s=3.0,
                description=f"speak {key}",
            )

        if action.startswith("antics."):
            if not require(self._antics, "next_beat"):
                return None
            from vision_desktop.antics import Provocation

            if "rival" in action:
                provocation = Provocation.RIVAL_AI
            elif any(token in action for token in ("dodge", "cascade", "takeover", "close")):
                provocation = Provocation.CLOSE_ATTEMPT
            else:
                provocation = Provocation.IGNORED
            intensity = 0.35 if "escalate" in action else 0.0
            risky = any(token in action for token in ("cascade", "takeover"))
            return ActionRule(
                action,
                lambda: self._antics.next_beat(  # type: ignore[union-attr]
                    provocation, now=moment, intensity=intensity
                ),
                risk=RiskLevel.INTRUSIVE if risky else RiskLevel.PLAYFUL,
                cooldown_s=20.0,
                needs=("antics",),
                description=f"antics {action.removeprefix('antics.')}",
            )

        if action in {"audio.pause_music", "audio.resume_music"}:
            method = "pause" if action.endswith("pause_music") else "play"
            if not require(self._media, method):
                return None
            return ActionRule(
                action,
                lambda: getattr(self._media, method)(),  # type: ignore[union-attr]
                risk=RiskLevel.PLAYFUL,
                cooldown_s=20.0,
                needs=("media",),
                description=action,
            )

        if action == "system.show_battery_warning":
            if self._notify is None:
                return None
            return ActionRule(
                action,
                lambda: self._notify("Battery is low; plug the charger in."),  # type: ignore[misc]
                risk=RiskLevel.SAFE,
                cooldown_s=60.0,
            )

        return None

    # -- internals ----------------------------------------------------------
    def _killswitch_engaged(self) -> bool:
        return bool(getattr(self.killswitch, "engaged", False))

    def _cooldown_remaining(self, action: str, rule: ActionRule, now: float) -> float:
        last = self._last_run.get(action)
        if last is None or rule.cooldown_s <= 0:
            return 0.0
        return max(0.0, rule.cooldown_s - (now - last))

    def _record(self, outcome: ActionOutcome) -> ActionOutcome:
        self.counts[outcome.status] += 1
        self.audit.append(outcome)
        if outcome.status not in {ActionStatus.EXECUTED, ActionStatus.UNSUPPORTED}:
            log.debug("action %s -> %s (%s)", outcome.action, outcome.status, outcome.detail)
        bus = self._bus
        if bus is not None:
            try:
                bus.publish_nowait(
                    make_event(
                        EventType.DESKTOP_ACTION_REQUEST,
                        source="core.router",
                        payload=outcome.as_dict(),
                    )
                )
            except Exception:  # pragma: no cover - telemetry must not break actions
                log.debug("failed to publish action outcome", exc_info=True)
        return outcome

    def status(self) -> dict[str, Any]:
        return {
            "counts": {str(status): count for status, count in self.counts.items()},
            "registered": len(self._rules),
            "cooldowns": {
                action: round(rule.cooldown_s, 1) for action, rule in self._rules.items() if rule.cooldown_s
            },
            "audit": [outcome.as_dict() for outcome in list(self.audit)[-10:]],
            "killswitch_engaged": self._killswitch_engaged(),
        }
