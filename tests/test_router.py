"""Tests for the permission-gated intent router."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.events import EventBus, EventType
from core.permissions import ControlLevel, Permissions, RiskLevel
from core.router import DEFAULT_LINES, ActionRouter, ActionRule, ActionStatus


class FakeAvatar:
    def __init__(self) -> None:
        self.emotions: list[tuple[str, float]] = []
        self.gaze: list[tuple[float, float]] = []
        self.outfits: list[str] = []

    def set_emotion(self, preset: str, intensity: float = 1.0) -> str:
        self.emotions.append((preset, intensity))
        return preset

    def set_gaze(self, x: float, y: float) -> None:
        self.gaze.append((x, y))

    def equip_outfit(self, outfit_id: str) -> SimpleNamespace:
        self.outfits.append(outfit_id)
        return SimpleNamespace(id=outfit_id, label=outfit_id, min_tier=0)


class FakeAntics:
    def __init__(self) -> None:
        self.calls: list[tuple[object, float | None, float]] = []

    def next_beat(self, provocation: object, *, now: float | None = None, intensity: float = 0.0):
        self.calls.append((provocation, now, intensity))
        return SimpleNamespace(as_dict=lambda: {"stage": len(self.calls) - 1})


class FakeMedia:
    def __init__(self) -> None:
        self.paused = 0
        self.played = 0

    async def pause(self) -> bool:
        self.paused += 1
        return True

    async def play(self) -> bool:
        self.played += 1
        return True


class FakeKillswitch:
    def __init__(self, engaged: bool = False) -> None:
        self.engaged = engaged
        self.reasons: list[str] = []

    def engage(self, reason: str = "") -> None:
        self.engaged = True
        self.reasons.append(reason)


def _router(**kwargs) -> tuple[ActionRouter, FakeAvatar, FakeAntics, FakeMedia]:
    avatar = FakeAvatar()
    antics = FakeAntics()
    media = FakeMedia()
    router = ActionRouter(kwargs.pop("permissions", Permissions()), **kwargs)
    router.register_defaults(avatar=avatar, antics=antics, media=media)
    return router, avatar, antics, media


# ---------------------------------------------------------------------------
# Avatar intents
# ---------------------------------------------------------------------------
def test_expression_action_reaches_avatar() -> None:
    router, avatar, _antics, _media = _router()
    outcome = asyncio.run(router.execute("avatar.expression:jealous"))
    assert outcome.status is ActionStatus.EXECUTED
    assert avatar.emotions == [("jealous", 1.0)]


def test_gaze_and_outfit_actions() -> None:
    router, avatar, _antics, _media = _router()
    assert asyncio.run(router.execute("avatar.gaze_at_user")).ok
    assert asyncio.run(router.execute("avatar.outfit:casual_hoodie")).ok
    assert avatar.gaze == [(0.0, 0.0)]
    assert avatar.outfits == ["casual_hoodie"]


def test_dance_sets_playful_emotion() -> None:
    router, avatar, _antics, _media = _router()
    outcome = asyncio.run(router.execute("avatar.dance", now=10.0))
    assert outcome.ok
    assert outcome.result == "dance"
    assert avatar.emotions[0][0] == "playful"


# ---------------------------------------------------------------------------
# Permissions and safety
# ---------------------------------------------------------------------------
def test_antics_denied_when_desktop_antics_disabled() -> None:
    router, _avatar, antics, _media = _router(permissions=Permissions(desktop_antics=False))
    outcome = asyncio.run(router.execute("antics.escalate"))
    assert outcome.status is ActionStatus.DENIED
    assert antics.calls == []


def test_intrusive_antics_denied_at_playful_level() -> None:
    router, _avatar, antics, _media = _router()
    outcome = asyncio.run(router.execute("antics.cascade_windows"))
    assert outcome.status is ActionStatus.DENIED
    assert "permission" in outcome.detail
    assert antics.calls == []


def test_playful_antics_run_and_escalate() -> None:
    router, _avatar, antics, _media = _router()
    outcome = asyncio.run(router.execute("antics.popup:idle", now=50.0))
    assert outcome.ok
    assert antics.calls and antics.calls[0][1] == 50.0


def test_killswitch_denies_every_action() -> None:
    killswitch = FakeKillswitch(engaged=True)
    router, avatar, _antics, _media = _router(permissions=Permissions(), killswitch=killswitch)
    outcome = asyncio.run(router.execute("avatar.expression:happy"))
    assert outcome.status is ActionStatus.DENIED
    assert "kill-switch" in outcome.detail
    assert avatar.emotions == []


def test_media_pause_requires_media_control() -> None:
    router, _avatar, _antics, media = _router(permissions=Permissions(media_control=False))
    denied = asyncio.run(router.execute("audio.pause_music"))
    assert denied.status is ActionStatus.DENIED
    assert media.paused == 0


def test_media_pause_and_resume_execute() -> None:
    router, _avatar, _antics, media = _router()
    assert asyncio.run(router.execute("audio.pause_music", now=1.0)).ok
    assert asyncio.run(router.execute("audio.resume_music", now=100.0)).ok
    assert (media.paused, media.played) == (1, 1)


def test_destructive_rule_needs_confirmation() -> None:
    router = ActionRouter(Permissions(control_level=ControlLevel.FULL))
    router.register(ActionRule("system.wipe", lambda: "wiped", risk=RiskLevel.DESTRUCTIVE))
    denied = asyncio.run(router.execute("system.wipe"))
    assert denied.status is ActionStatus.DENIED
    allowed = asyncio.run(router.execute("system.wipe", confirmed=True))
    assert allowed.ok
    assert allowed.result == "wiped"


# ---------------------------------------------------------------------------
# Cooldowns, failures and unsupported ids
# ---------------------------------------------------------------------------
def test_cooldown_throttles_repeated_antics() -> None:
    router, _avatar, antics, _media = _router()
    assert asyncio.run(router.execute("antics.escalate", now=100.0)).ok
    throttled = asyncio.run(router.execute("antics.escalate", now=105.0))
    assert throttled.status is ActionStatus.THROTTLED
    assert "cooldown" in throttled.detail
    assert asyncio.run(router.execute("antics.escalate", now=130.0)).ok
    assert len(antics.calls) == 2


def test_unknown_action_is_unsupported() -> None:
    router, _avatar, _antics, _media = _router()
    outcome = asyncio.run(router.execute("nonsense.action"))
    assert outcome.status is ActionStatus.UNSUPPORTED


def test_handler_exception_is_failed_not_raised() -> None:
    router = ActionRouter(Permissions())

    def boom() -> None:
        raise RuntimeError("exploded")

    router.register(ActionRule("system.boom", boom, risk=RiskLevel.SAFE))
    outcome = asyncio.run(router.execute("system.boom"))
    assert outcome.status is ActionStatus.FAILED
    assert "RuntimeError" in outcome.detail


def test_async_handler_is_awaited() -> None:
    router = ActionRouter(Permissions())

    async def later() -> str:
        await asyncio.sleep(0)
        return "done"

    router.register(ActionRule("system.later", later, risk=RiskLevel.SAFE))
    outcome = asyncio.run(router.execute("system.later"))
    assert outcome.ok
    assert outcome.result == "done"


def test_tts_speak_uses_message_lines() -> None:
    spoken: list[str] = []
    router = ActionRouter(Permissions(), speak=lambda text: spoken.append(text) or 1)
    outcome = asyncio.run(router.execute("tts.speak:idle_remark"))
    assert outcome.ok
    assert spoken == [DEFAULT_LINES["idle_remark"]]


def test_tts_speak_without_line_is_unsupported() -> None:
    router = ActionRouter(Permissions(), speak=lambda _text: 0)
    assert asyncio.run(router.execute("tts.speak:unknown_key")).status is ActionStatus.UNSUPPORTED


def test_notify_handler_runs_for_battery_warning() -> None:
    messages: list[str] = []
    router = ActionRouter(Permissions(), notify=lambda message: messages.append(message))
    assert asyncio.run(router.execute("system.show_battery_warning")).ok
    assert messages and "Battery" in messages[0]


def test_execute_many_preserves_order_and_counts() -> None:
    router, avatar, antics, _media = _router()
    outcomes = asyncio.run(
        router.execute_many(["avatar.expression:shy", "antics.remark", "nope.nothing"])
    )
    assert [outcome.status for outcome in outcomes] == [
        ActionStatus.EXECUTED,
        ActionStatus.EXECUTED,
        ActionStatus.UNSUPPORTED,
    ]
    assert avatar.emotions[0][0] == "shy"
    assert len(antics.calls) == 1
    assert router.counts[ActionStatus.EXECUTED] == 2


def test_outcome_is_published_on_the_bus() -> None:
    async def scenario() -> list[EventType]:
        bus = EventBus()
        router = ActionRouter(Permissions(), bus=bus)
        router.register_defaults(avatar=FakeAvatar())
        await router.execute("avatar.expression:happy")
        await bus.drain()
        return [event.type for event in bus.history]

    assert EventType.DESKTOP_ACTION_REQUEST in asyncio.run(scenario())


def test_status_reports_counts_and_audit() -> None:
    router, _avatar, _antics, _media = _router()
    asyncio.run(router.execute("avatar.expression:happy"))
    asyncio.run(router.execute("unknown.thing"))
    status = router.status()
    assert status["counts"]["executed"] == 1
    assert status["counts"]["unsupported"] == 1
    assert len(status["audit"]) == 2
    assert status["killswitch_engaged"] is False


def test_registration_rejects_duplicates_and_bad_capabilities() -> None:
    router = ActionRouter(Permissions())
    router.register(ActionRule("system.x", lambda: None, risk=RiskLevel.SAFE))
    with pytest.raises(ValueError):
        router.register(ActionRule("system.x", lambda: None))
    with pytest.raises(ValueError):
        ActionRule("system.y", lambda: None, needs=("teleport",))
    with pytest.raises(ValueError):
        ActionRule("system.z", lambda: None, cooldown_s=-1)
