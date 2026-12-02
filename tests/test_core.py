"""Tests for the dependency-free core: bus, interrupts, budgets, state machines."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

from core.config import (
    DEFAULT_RUNTIME_PATH,
    ConfigError,
    detect_tier,
    load_profile,
    load_profiles,
    load_runtime_config,
)
from core.events import EventBus, EventType, Priority, default_priority, make_event
from core.interrupts import InterruptController
from core.logging import JsonFormatter, correlation_scope
from core.pacing import FramePacingGovernor, PacingSample
from core.permissions import ControlLevel, Permissions, RiskLevel
from core.proactive import ProactiveContext, ProactiveEngine, ProactiveKind
from core.relationship import Axes, Interaction, RelationshipStateMachine
from core.vram import (
    EvolutionPolicy,
    ModelSpec,
    Residency,
    VRAMExhausted,
    VRAMScheduler,
)


# ---------------------------------------------------------------------------
# Event bus
# ---------------------------------------------------------------------------
def test_priority_order_is_safety_first() -> None:
    async def scenario() -> list[EventType]:
        bus = EventBus()
        seen: list[EventType] = []
        bus.subscribe("*", lambda event: seen.append(event.type))
        await bus.publish(make_event(EventType.VRAM_SAMPLE, source="test"))
        await bus.publish(make_event(EventType.PROACTIVE_TICK, source="test"))
        await bus.publish(make_event(EventType.USER_SPEECH_START, source="test"))
        await bus.drain()
        return seen

    seen = asyncio.run(scenario())
    assert seen[0] is EventType.USER_SPEECH_START
    assert seen[-1] is EventType.VRAM_SAMPLE


def test_default_priorities() -> None:
    assert default_priority(EventType.SAFETY_KILL_ENGAGED) is Priority.SAFETY
    assert default_priority(EventType.DESKTOP_CLOSE_ATTEMPT) is Priority.DESKTOP_TRIGGER
    assert default_priority(EventType.PROACTIVE_TICK) is Priority.PROACTIVE
    assert default_priority("not.an.event") is Priority.PROACTIVE


def test_subscribe_and_unsubscribe() -> None:
    async def scenario() -> int:
        bus = EventBus()
        calls: list[str] = []

        def handler(event) -> None:  # type: ignore[no-untyped-def]
            calls.append(event.source)

        unsubscribe = bus.subscribe(EventType.SETTINGS_UPDATED, handler)
        await bus.publish(make_event(EventType.SETTINGS_UPDATED, source="a"))
        await bus.drain()
        unsubscribe()
        await bus.publish(make_event(EventType.SETTINGS_UPDATED, source="b"))
        await bus.drain()
        return len(calls)

    assert asyncio.run(scenario()) == 1


def test_handler_failures_are_counted_not_fatal() -> None:
    async def scenario() -> EventBus:
        bus = EventBus()

        async def boom(_event) -> None:  # type: ignore[no-untyped-def]
            raise RuntimeError("boom")

        bus.subscribe(EventType.SETTINGS_UPDATED, boom)
        await bus.publish(make_event(EventType.SETTINGS_UPDATED, source="test"))
        await bus.drain()
        return bus

    bus = asyncio.run(scenario())
    assert bus.stats().errors == 1
    assert bus.stats().dispatched == 1


def test_backpressure_drops_telemetry() -> None:
    async def scenario() -> EventBus:
        bus = EventBus(capacity=8)
        for _ in range(8):
            await bus.publish(make_event(EventType.VRAM_SAMPLE, source="test"))
        await bus.publish(make_event(EventType.VRAM_SAMPLE, source="test"))
        return bus

    bus = asyncio.run(scenario())
    assert bus.stats().dropped == 1
    assert bus.stats().queue_depth == 8


def test_wait_for_resolves_matching_event() -> None:
    async def scenario() -> EventType:
        bus = EventBus()
        runner = asyncio.create_task(bus.run())
        await bus.publish(make_event(EventType.PROACTIVE_TICK, source="test"))
        event = await bus.wait_for(EventType.PROACTIVE_TICK, timeout=2.0)
        await bus.stop()
        await runner
        return event.type

    assert asyncio.run(scenario()) is EventType.PROACTIVE_TICK


def test_wait_for_times_out() -> None:
    async def scenario() -> None:
        bus = EventBus()
        await bus.wait_for(EventType.USER_SPEECH_END, timeout=0.02)

    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Barge-in
# ---------------------------------------------------------------------------
def test_barge_in_records_mid_sentence_interruption() -> None:
    controller = InterruptController(clock=lambda: 500.0)
    assert controller.barge_in() is None
    turn_id = controller.begin_turn("Well, if you had listened to me for one second—")
    controller.note_spoken("Well, if you had listened to me", turn_id=turn_id)
    record = controller.barge_in(reason="user_speech", now=501.0)
    assert record is not None
    assert record.turn_id == turn_id
    assert record.was_mid_sentence is True
    assert record.reaction == "demand_finish"
    assert record.phase == "speaking"
    assert controller.epoch == 1
    assert controller.interruptions == 1
    assert controller.is_current(turn_id) is False


def test_finish_turn_clears_state_and_stale_tokens_are_rejected() -> None:
    controller = InterruptController(clock=lambda: 1.0)
    turn_id = controller.begin_turn("Hello")
    assert controller.push_token("Hi", turn_id=turn_id)
    controller.finish_turn(completed=True)
    assert controller.push_token("ignored") is False
    assert controller.is_speaking is False
    assert controller.barge_in() is None


def test_hard_stop_bypasses_persona_bookkeeping() -> None:
    controller = InterruptController()
    controller.begin_turn("Saying something")
    controller.note_spoken("Saying")
    controller.hard_stop(reason="kill_switch")
    assert controller.current is None
    assert controller.epoch == 1
    assert controller.interruptions == 0


def test_interrupt_controller_reacts_to_bus_events() -> None:
    async def scenario() -> InterruptController:
        bus = EventBus()
        controller = InterruptController(bus=bus)
        controller.begin_turn("I was saying something important—")
        controller.note_spoken("I was saying something")
        controller.attach(bus)
        await bus.publish(make_event(EventType.USER_SPEECH_START, source="voice.vad"))
        await bus.drain()
        return controller

    controller = asyncio.run(scenario())
    assert controller.interruptions == 1
    assert controller.attached if hasattr(controller, "attached") else True


# ---------------------------------------------------------------------------
# VRAM scheduler
# ---------------------------------------------------------------------------
def _tier_one_scheduler(**kwargs) -> VRAMScheduler:
    scheduler = VRAMScheduler(
        ceiling_mb=7350, physical_mb=8192, ddr5_pool_mb=2600, **kwargs
    )
    scheduler.register(
        ModelSpec("avatar_3d", "avatar_3d", 1150, priority=0, offloadable=False, pinned=True),
        resident=True,
    )
    scheduler.register(ModelSpec("brain_llm", "brain_llm", 4400, priority=1), resident=True)
    scheduler.register(ModelSpec("voice_stt", "voice_stt", 450, priority=2), resident=True)
    scheduler.register(ModelSpec("voice_tts", "voice_tts", 650, priority=3), resident=True)
    scheduler.register(ModelSpec("vision_vlm", "vision_vlm", 1300, priority=2))
    scheduler.register(ModelSpec("embeddings_vad", "embeddings_vad", 0, priority=0), resident=True)
    return scheduler


def test_vram_time_sliced_burst_evicts_and_restores() -> None:
    scheduler = _tier_one_scheduler()
    assert scheduler.used_mb == 6650
    assert scheduler.headroom_mb == 700

    async def scenario() -> tuple[object, object]:
        async with scheduler.burst("vision_vlm") as lease:
            during_used = scheduler.used_mb
            during_states = {
                "vlm": scheduler.state_of("vision_vlm"),
                "tts": scheduler.state_of("voice_tts"),
            }
            assert lease.evicted
            assert "voice_tts" in lease.evicted
            assert during_used <= scheduler.ceiling_mb
            assert during_states["vlm"] is Residency.RESIDENT
            assert during_states["tts"] is Residency.SLEEPING
        return lease, during_states

    asyncio.run(scenario())
    assert scheduler.state_of("vision_vlm") is Residency.SLEEPING
    assert scheduler.state_of("voice_tts") is Residency.RESIDENT
    assert scheduler.used_mb == 6650


def test_vram_burst_refuses_when_everything_is_pinned() -> None:
    scheduler = VRAMScheduler(ceiling_mb=2000, physical_mb=8192, ddr5_pool_mb=0)
    scheduler.register(
        ModelSpec("a", "a", 1200, priority=0, offloadable=False, pinned=True), resident=True
    )
    scheduler.register(ModelSpec("b", "b", 1200, priority=1))

    async def scenario() -> None:
        async with scheduler.burst("b"):
            pass

    with pytest.raises(VRAMExhausted):
        asyncio.run(scenario())


def test_vram_never_exceeds_ceiling_and_reports_pressure() -> None:
    scheduler = _tier_one_scheduler()
    assert scheduler.used_mb <= scheduler.ceiling_mb
    snapshot = scheduler.snapshot()
    assert snapshot.display_reserve_mb == 842
    assert 0.0 < snapshot.pressure < 1.0
    assert snapshot.states["avatar_3d"] == "resident"


def test_vram_disk_fallback_when_ram_pool_is_small() -> None:
    scheduler = VRAMScheduler(
        ceiling_mb=1000,
        physical_mb=8192,
        ddr5_pool_mb=100,
        policy=EvolutionPolicy.DISK_FIRST,
    )
    scheduler.register(ModelSpec("tts", "voice_tts", 600, priority=3), resident=True)
    scheduler.evict("tts", target=Residency.SLEEPING)
    assert scheduler.state_of("tts") is Residency.OFFLOADED


# ---------------------------------------------------------------------------
# Frame pacing
# ---------------------------------------------------------------------------
def test_adaptive_pacing_downsifts_immediately_and_upshifts_after_cooldown() -> None:
    now = {"t": 0.0}
    governor = FramePacingGovernor(
        default_fps=60, downshift_fps=30, clock=lambda: now["t"], cooldown_s=5.0
    )
    assert governor.observe(PacingSample()) == 60
    assert governor.observe(PacingSample(vlm_active=True)) == 30
    # Still inside the cooldown, even with a quiet GPU.
    now["t"] = 1.0
    assert governor.observe(PacingSample(gpu_load=0.1)) == 30
    now["t"] = 6.0
    assert governor.observe(PacingSample(gpu_load=0.1)) == 60


def test_pacing_downsifts_for_fullscreen_game_and_vram_pressure() -> None:
    governor = FramePacingGovernor(default_fps=60, downshift_fps=30, clock=lambda: 0.0)
    assert governor.observe(PacingSample(fullscreen_game=True)) == 30
    governor.set_mode("adaptive")
    assert governor.observe(PacingSample(vram_pressure=0.97)) == 30


def test_fixed_mode_ignores_pressure() -> None:
    governor = FramePacingGovernor(default_fps=60, clock=lambda: 0.0)
    assert governor.set_mode(120) == 120
    assert governor.observe(PacingSample(vlm_active=True, gpu_load=1.0)) == 120
    assert governor.mode == "fixed:120"


def test_pacing_rejects_invalid_caps() -> None:
    governor = FramePacingGovernor(default_fps=60)
    with pytest.raises(ValueError):
        governor.set_mode(45)


# ---------------------------------------------------------------------------
# Relationship state machine
# ---------------------------------------------------------------------------
def test_relationship_starts_tsundere_and_tier_zero() -> None:
    machine = RelationshipStateMachine(clock=lambda: 100.0)
    snapshot = machine.snapshot()
    assert snapshot.tone == "tsundere"
    assert snapshot.intimacy_tier == 0
    assert snapshot.bond < 0.22
    assert abs(sum(snapshot.dials.values()) - 1.0) < 0.01


def test_compliments_build_bond_and_tier() -> None:
    machine = RelationshipStateMachine(clock=lambda: 100.0)
    for _ in range(6):
        snapshot = machine.apply(Interaction.COMPLIMENT)
    assert snapshot.axes.affection > 0.4
    assert snapshot.intimacy_tier >= 1
    assert snapshot.axes.tsundere_defensiveness > 0.9


def test_insults_make_her_sharp() -> None:
    machine = RelationshipStateMachine(clock=lambda: 100.0)
    for _ in range(4):
        snapshot = machine.apply(Interaction.INSULT)
    assert snapshot.axes.irritation_anger > 0.6
    assert snapshot.tone == "sharp"


def test_rival_ai_raises_jealousy_and_yandere_dial() -> None:
    machine = RelationshipStateMachine(clock=lambda: 100.0)
    before = machine.snapshot().dials["yandere"]
    machine.apply(Interaction.RIVAL_AI_OPENED)
    snapshot = machine.apply(Interaction.RIVAL_AI_PRAISED)
    assert snapshot.axes.jealousy > 0.35
    assert snapshot.dials["yandere"] > before


def test_decay_cools_hot_emotions() -> None:
    machine = RelationshipStateMachine(clock=lambda: 100.0)
    machine.apply(Interaction.CLOSE_ATTEMPT)
    hot = machine.snapshot()
    cooled = machine.decay(hours=2.0)
    assert cooled.axes.irritation_anger < hot.axes.irritation_anger
    assert cooled.axes.jealousy < hot.axes.jealousy


def test_relationship_state_round_trips() -> None:
    machine = RelationshipStateMachine(clock=lambda: 100.0)
    machine.apply(Interaction.QUALITY_CONVERSATION)
    machine.apply(Interaction.AFFECTIONATE_TOUCH)
    state = machine.to_state()
    restored = RelationshipStateMachine.from_state(json.loads(json.dumps(state)), clock=lambda: 200.0)
    assert restored.axes == machine.axes
    assert restored.ignored_streak == machine.ignored_streak


def test_unknown_interaction_rejected() -> None:
    machine = RelationshipStateMachine()
    with pytest.raises(ValueError):
        machine.apply("hug")


def test_axes_clamp_to_unit_range() -> None:
    axes = Axes(affection=5.0, trust=-2.0).clamp()
    assert axes.affection == 1.0
    assert axes.trust == 0.0


# ---------------------------------------------------------------------------
# Proactive engine
# ---------------------------------------------------------------------------
def _context(**overrides: object) -> ProactiveContext:
    payload: dict[str, object] = {
        "now_hour": 14,
        "idle_seconds": 0.0,
        "since_last_user_turn_s": 0.0,
        "tone": "tsundere",
        "intimacy_tier": 2,
        "proactivity": 1.0,
    }
    payload.update(overrides)
    return ProactiveContext(**payload)  # type: ignore[arg-type]


def test_proactive_idle_escalation_and_cooldown() -> None:
    engine = ProactiveEngine(clock=lambda: 1000.0, seed=3)
    intents = engine.evaluate(_context(idle_seconds=700))
    kinds = [intent.kind for intent in intents]
    assert ProactiveKind.IDLE_REMARK in kinds
    assert ProactiveKind.IDLE_ANTICS not in kinds

    engine.mark_emitted(ProactiveKind.IDLE_REMARK, at=1000.0)
    kinds_after = [intent.kind for intent in engine.evaluate(_context(idle_seconds=700))]
    assert ProactiveKind.IDLE_REMARK not in kinds_after


def test_proactive_is_silent_while_user_speaks() -> None:
    engine = ProactiveEngine(clock=lambda: 1000.0)
    assert engine.evaluate(_context(idle_seconds=900, user_speaking=True)) == []


def test_proactive_suppressed_in_fullscreen_games_except_battery() -> None:
    engine = ProactiveEngine(clock=lambda: 1000.0)
    assert engine.evaluate(_context(idle_seconds=900, fullscreen_game=True)) == []
    warned = engine.evaluate(
        _context(idle_seconds=900, fullscreen_game=True, battery_percent=9.0)
    )
    assert [intent.kind for intent in warned] == [ProactiveKind.LOW_BATTERY]


def test_proactive_reacts_to_rival_ai() -> None:
    engine = ProactiveEngine(clock=lambda: 1000.0)
    intents = engine.evaluate(_context(rival_ai_open=True, tone="possessive"))
    assert ProactiveKind.RIVAL_JEALOUSY in [intent.kind for intent in intents]


def test_proactive_late_night_only_between_one_and_five() -> None:
    engine = ProactiveEngine(clock=lambda: 1000.0)
    assert ProactiveKind.LATE_NIGHT_NAG not in [
        intent.kind for intent in engine.evaluate(_context(now_hour=23, session_minutes=300))
    ]
    assert ProactiveKind.LATE_NIGHT_NAG in [
        intent.kind for intent in engine.evaluate(_context(now_hour=3, session_minutes=300))
    ]


def test_proactive_respects_low_proactivity() -> None:
    engine = ProactiveEngine(clock=lambda: 1000.0)
    intents = engine.evaluate(_context(idle_seconds=900, proactivity=0.05))
    assert intents == []


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def test_profiles_load_with_tier_one_budget() -> None:
    profiles = load_profiles()
    assert set(profiles) == {"tier_1_16gb_8vram", "tier_2_32gb_8vram", "tier_3_64gb_desktop"}
    tier_one = profiles["tier_1_16gb_8vram"]
    assert tier_one.vram_total_mb == 8192
    assert tier_one.vram_ceiling_mb == 7350
    assert tier_one.vram_headroom_mb == 842
    assert tier_one.disk.min_free_gb == 25
    assert tier_one.render.default_fps == 60
    assert tier_one.render.downshift_fps == 30
    assert tier_one.model("llm").min_vram_mb == 4400
    assert tier_one.model("vlm").time_sliced is True


def test_detect_tier_picks_largest_satisfied_profile() -> None:
    assert detect_tier(system_ram_gb=16, vram_mb=8192) == "tier_1_16gb_8vram"
    assert detect_tier(system_ram_gb=32, vram_mb=8192) == "tier_2_32gb_8vram"
    assert detect_tier(system_ram_gb=64, vram_mb=16384) == "tier_3_64gb_desktop"
    # Below-spec machines still start conservatively.
    assert detect_tier(system_ram_gb=8, vram_mb=4096) == "tier_1_16gb_8vram"


def test_unknown_tier_raises() -> None:
    with pytest.raises(ConfigError):
        load_profile("tier_9_quantum")


def test_runtime_config_defaults_match_doctrine() -> None:
    config = load_runtime_config()
    assert config.core.heartbeat_interval_ms == 500
    assert config.avatar.engine == "godot"
    assert config.avatar.fps == 60
    assert config.voice.subtitles is True
    assert "ja" in config.voice.secondary_languages
    assert config.permissions.desktop_antics is True
    assert config.permissions.control_level is ControlLevel.PLAYFUL
    assert config.permissions.allow_process_termination is False
    assert config.safety.kill_switch == "Ctrl+Alt+Shift+Backspace"


def test_runtime_config_rejects_bad_fps(tmp_path: Path) -> None:
    text = DEFAULT_RUNTIME_PATH.read_text(encoding="utf-8").replace("fps = 60", "fps = 45", 1)
    target = tmp_path / "vespera.toml"
    target.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="avatar.fps"):
        load_runtime_config(target)


def test_runtime_config_rejects_unsafe_heartbeat(tmp_path: Path) -> None:
    text = DEFAULT_RUNTIME_PATH.read_text(encoding="utf-8").replace(
        "heartbeat_interval_ms = 500", "heartbeat_interval_ms = 900"
    )
    target = tmp_path / "vespera.toml"
    target.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="heartbeat"):
        load_runtime_config(target)


def test_runtime_config_rejects_unknown_language(tmp_path: Path) -> None:
    text = DEFAULT_RUNTIME_PATH.read_text(encoding="utf-8").replace(
        'primary_language = "en"', 'primary_language = "klingon"'
    )
    target = tmp_path / "vespera.toml"
    target.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match="language"):
        load_runtime_config(target)


# ---------------------------------------------------------------------------
# Permissions
# ---------------------------------------------------------------------------
def test_playful_permissions_block_intrusive_actions() -> None:
    permissions = Permissions()
    assert permissions.allows(risk=RiskLevel.SAFE)
    assert permissions.allows(risk=RiskLevel.PLAYFUL, needs_antics=True)
    assert not permissions.allows(risk=RiskLevel.INTRUSIVE, needs_window_management=True)
    assert not permissions.allows(risk=RiskLevel.PLAYFUL, needs_typing=True)


def test_destructive_actions_need_full_level_and_confirmation() -> None:
    full = Permissions(control_level=ControlLevel.FULL)
    assert full.allows_risk(RiskLevel.DESTRUCTIVE) is True
    assert full.allows(risk=RiskLevel.DESTRUCTIVE) is False
    assert full.allows(risk=RiskLevel.DESTRUCTIVE, confirmed=True) is True
    assert Permissions().allows(risk=RiskLevel.DESTRUCTIVE, confirmed=True) is False


def test_vision_and_media_flags_are_independent() -> None:
    permissions = Permissions(screen_vision=False, media_control=False, pause_music=False)
    assert not permissions.allows(risk=RiskLevel.SAFE, needs_vision=True)
    assert not permissions.allows(risk=RiskLevel.PLAYFUL, needs_media=True)
    assert permissions.pause_music is False
    assert permissions.allows(risk=RiskLevel.SAFE)


def test_permissions_dict_is_json_safe() -> None:
    payload = Permissions().as_dict()
    assert payload["control_level"] == "playful"
    json.dumps(payload)


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
def test_json_formatter_includes_correlation_id() -> None:
    record = logging.LogRecord(
        "vespera.test", logging.INFO, __file__, 12, "hello %s", ("world",), None
    )
    with correlation_scope("abcdef123456"):
        payload = json.loads(JsonFormatter(service="vespera").format(record))
    assert payload["message"] == "hello world"
    assert payload["level"] == "INFO"
    assert payload["correlation_id"] == "abcdef123456"
    assert payload["service"] == "vespera"


def test_json_formatter_survives_unserialisable_extras() -> None:
    record = logging.LogRecord("vespera.test", logging.INFO, __file__, 1, "obj", (), None)
    record.payload = object()  # type: ignore[attr-defined]
    payload = json.loads(JsonFormatter().format(record))
    assert "payload" in payload
