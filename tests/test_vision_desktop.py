"""Tests for the vision_desktop subsystem.

Everything here runs on a plain Linux CI runner: no Win32 calls, no GPU, no
third-party packages. Windows-only adapters are exercised only through their
guarded "unavailable" paths.
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
from pathlib import Path

import pytest

from core.events import EventType
from core.permissions import ControlLevel, Permissions, RiskLevel
from vision_desktop import (
    CAPABILITIES,
    MESSAGE_POOLS,
    ActionCategory,
    ActionGate,
    ActionRegistry,
    AnticsEngine,
    AnticStage,
    AppCategory,
    CaptureBudget,
    DesktopAction,
    DesktopTriggerPolicy,
    DodgeParams,
    DXGICapturer,
    Frame,
    FrameRing,
    InMemoryWindowMonitor,
    KillSwitch,
    MockCapturer,
    MockExecutor,
    MockVLM,
    MonitorInfo,
    Provocation,
    ScreenBounds,
    VLMAnalyzer,
    WindowInfo,
    WindowsActionExecutor,
    clamp_to_screen,
    classify_window,
    extract_json_object,
    parse_observation,
)
from vision_desktop import (
    Permissions as ExportedPermissions,
)

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class RecordingBus:
    def __init__(self) -> None:
        self.events: list[object] = []

    def publish_nowait(self, event: object) -> int:
        self.events.append(event)
        return len(self.events)


class RecordingBurst:
    """Callable async context manager standing in for the core VRAM lease."""

    def __init__(self) -> None:
        self.entries = 0
        self.exits = 0
        self.active = False

    def __call__(self) -> RecordingBurst:
        return self

    async def __aenter__(self) -> RecordingBurst:
        self.entries += 1
        self.active = True
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        self.exits += 1
        self.active = False
        return False


def make_window(**overrides: object) -> WindowInfo:
    defaults: dict[str, object] = {
        "hwnd": 100,
        "title": "",
        "process": "chrome.exe",
        "pid": 4242,
        "fullscreen": False,
    }
    defaults.update(overrides)
    return WindowInfo(**defaults)  # type: ignore[arg-type]


def make_frame(sequence: int = 1, width: int = 8, height: int = 8) -> Frame:
    return Frame(
        width=width,
        height=height,
        timestamp=1000.0 + sequence,
        sequence=sequence,
        raw=b"\x00" * (width * height * 4),
    )


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------
def test_frame_ring_drops_oldest_and_counts() -> None:
    ring = FrameRing(maxlen=2)
    for sequence in (1, 2, 3):
        ring.push(make_frame(sequence))
    assert ring.latest() is not None
    assert ring.latest().sequence == 3  # type: ignore[union-attr]
    stats = ring.stats()
    assert stats.captured == 3
    assert stats.dropped == 1
    assert stats.depth == 2
    assert stats.latest_sequence == 3
    assert [frame.sequence for frame in ring.snapshot()] == [2, 3]


def test_frame_ring_empty_and_clear() -> None:
    ring = FrameRing()
    assert ring.latest() is None
    assert ring.stats().depth == 0
    ring.push(make_frame())
    ring.clear()
    assert ring.latest() is None
    assert ring.stats().captured == 1


def test_frame_ring_rejects_zero_length() -> None:
    with pytest.raises(ValueError):
        FrameRing(maxlen=0)


def test_frame_metadata_is_json_safe() -> None:
    payload = make_frame(sequence=4).as_dict()
    assert payload["sequence"] == 4
    assert payload["bytes"] == 8 * 8 * 4
    json.dumps(payload)


def test_capture_budget_gates_by_interval() -> None:
    clock = FakeClock()
    budget = CaptureBudget(1.0, clock=clock)
    assert budget.tick() is True
    assert budget.tick() is False
    clock.advance(0.5)
    assert budget.due() is False
    clock.advance(0.5)
    assert budget.tick() is True
    assert budget.last_capture_at == 1.0


def test_capture_budget_rejects_bad_fps() -> None:
    with pytest.raises(ValueError):
        CaptureBudget(0)


def test_mock_capturer_honours_budget_and_force() -> None:
    clock = FakeClock()
    capturer = MockCapturer(target_fps=1.0, clock=clock)
    first = capturer.capture()
    second = capturer.capture()
    forced = capturer.capture(force=True)
    assert first is not None and first.sequence == 1
    assert second is None
    assert forced is not None and forced.sequence == 2
    assert capturer.skipped == 1
    assert capturer.monitors()[0].resolution == "2560x1440"
    capturer.close()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a display-less non-Windows host")
def test_dxgi_capturer_degrades_on_non_windows() -> None:
    capturer = DXGICapturer()
    assert capturer.available is False
    assert capturer.capture() is None
    assert "Windows" in (capturer.unavailable_reason or "")


def test_monitor_info_geometry() -> None:
    monitor = MonitorInfo(index=0, left=0, top=0, width=2560, height=1440, is_primary=True)
    assert monitor.right == 2560
    assert monitor.bottom == 1440
    assert monitor.area == 2560 * 1440
    assert monitor.as_dict()["resolution"] == "2560x1440"


# ---------------------------------------------------------------------------
# Telemetry
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("window", "expected"),
    [
        (make_window(process="chrome.exe", title="Claude — Chrome"), AppCategory.RIVAL_AI),
        (make_window(process="chatgpt.exe", title="ChatGPT"), AppCategory.RIVAL_AI),
        (make_window(process="steam.exe", title="Steam"), AppCategory.GAME),
        (make_window(process="mpv.exe", title="movie.mkv", fullscreen=True), AppCategory.MEDIA),
        (make_window(process="unknown.exe", title="Indie Game", fullscreen=True), AppCategory.GAME),
        (make_window(process="code.exe", title="vespera - Visual Studio Code"), AppCategory.IDE),
        (make_window(process="discord.exe", title="Discord"), AppCategory.CHAT),
        (make_window(process="chrome.exe", title="GitHub"), AppCategory.BROWSER),
        (make_window(process="winword.exe", title="doc.docx"), AppCategory.PRODUCTIVITY),
        (make_window(process="explorer.exe", title="This PC"), AppCategory.SYSTEM),
        (make_window(process="", title="", fullscreen=False), AppCategory.OTHER),
    ],
)
def test_window_classification(window: WindowInfo, expected: AppCategory) -> None:
    assert classify_window(window) is expected
    assert window.category is expected


def test_window_signature_prefers_hwnd() -> None:
    first = make_window(hwnd=7, title="A")
    second = make_window(hwnd=7, title="B")
    assert first.signature == second.signature == "hwnd:7"


def test_in_memory_monitor_focus() -> None:
    monitor = InMemoryWindowMonitor([make_window(hwnd=1), make_window(hwnd=2)])
    assert monitor.active_window().hwnd == 1  # type: ignore[union-attr]
    monitor.focus("hwnd:2")
    assert monitor.active_window().hwnd == 2  # type: ignore[union-attr]
    with pytest.raises(KeyError):
        monitor.focus("hwnd:99")
    monitor.close()
    assert monitor.active_window() is None


def test_trigger_policy_dedupes_focus() -> None:
    clock = FakeClock()
    policy = DesktopTriggerPolicy(clock=clock, cooldown_s=30)
    browser = make_window(hwnd=1, title="GitHub")
    first = policy.observe(browser)
    second = policy.observe(browser)
    assert [t.reason for t in first] == ["window_focus"]
    assert second == []


def test_trigger_policy_rival_ai_and_cooldown() -> None:
    clock = FakeClock()
    policy = DesktopTriggerPolicy(clock=clock, cooldown_s=30)
    rival = make_window(hwnd=2, process="claude.exe", title="Claude")
    triggers = policy.observe(rival)
    assert [t.reason for t in triggers] == ["window_focus", "rival_ai_opened"]
    clock.advance(5)
    assert policy.observe(make_window(hwnd=3, process="claude.exe", title="Claude")) != []
    clock.advance(1)
    repeats = policy.observe(make_window(hwnd=3, process="claude.exe", title="Claude"))
    assert all(t.reason != "rival_ai_opened" for t in repeats)


def test_trigger_policy_game_fullscreen() -> None:
    clock = FakeClock()
    policy = DesktopTriggerPolicy(clock=clock, cooldown_s=0)
    triggers = policy.observe(make_window(hwnd=9, process="cs2.exe", fullscreen=True))
    assert "game_fullscreen" in {t.reason for t in triggers}


def test_trigger_policy_long_ide_session_fires_once() -> None:
    clock = FakeClock()
    policy = DesktopTriggerPolicy(clock=clock, cooldown_s=0, ide_session_s=2700)
    ide = make_window(hwnd=11, process="code.exe", title="vespera")
    assert [t.reason for t in policy.observe(ide)] == ["window_focus"]
    clock.advance(2701)
    long_session = policy.observe(ide)
    assert [t.reason for t in long_session] == ["long_ide_session"]
    clock.advance(100)
    assert policy.observe(ide) == []


def test_trigger_policy_close_attempt_debounced_and_published() -> None:
    clock = FakeClock()
    bus = RecordingBus()
    policy = DesktopTriggerPolicy(bus=bus, clock=clock, cooldown_s=10)
    overlay = make_window(hwnd=12, process="VesperaOverlay.exe", title="Vespera")
    assert policy.report_close_attempt(overlay) is not None
    assert policy.report_close_attempt(overlay) is None
    clock.advance(11)
    assert policy.report_close_attempt(overlay) is not None
    assert bus.events[-1].type is EventType.DESKTOP_CLOSE_ATTEMPT


def test_trigger_policy_bus_emits_focus_events() -> None:
    bus = RecordingBus()
    policy = DesktopTriggerPolicy(bus=bus, cooldown_s=0)
    policy.observe(make_window(hwnd=21))
    assert bus.events[0].type is EventType.DESKTOP_WINDOW_FOCUS
    assert bus.events[0].payload["trigger"] == "window_focus"
    policy.reset()
    assert policy.tick == 1


# ---------------------------------------------------------------------------
# VLM
# ---------------------------------------------------------------------------
def test_parse_observation_from_fenced_json() -> None:
    text = '```json\n{"summary": "Browsing GitHub", "app": "Chrome", "activity": "reading", ' \
           '"user_mood": "focused", "notable": ["many tabs"], "confidence": 0.82}\n```'
    observation = parse_observation(text, sequence=5)
    assert observation.summary == "Browsing GitHub"
    assert observation.app_guess == "Chrome"
    assert observation.notable == ("many tabs",)
    assert observation.confidence == pytest.approx(0.82)
    assert observation.sequence == 5


def test_parse_observation_tolerates_leading_prose() -> None:
    payload = extract_json_object('Sure! Here it is: {"summary": "hi", "confidence": 0.3} done.')
    assert payload == {"summary": "hi", "confidence": 0.3}


def test_parse_observation_falls_back_to_prose() -> None:
    observation = parse_observation("I cannot see anything clearly right now.")
    assert observation.confidence == pytest.approx(0.15)
    assert observation.summary.startswith("I cannot see")


def test_parse_observation_handles_truncated_json_and_empty() -> None:
    truncated = parse_observation('{"summary": "cut off", "confidence":')
    assert truncated.summary == '{"summary": "cut off", "confidence":'
    assert truncated.confidence == pytest.approx(0.15)
    assert parse_observation("").confidence == 0.0


def test_parse_observation_clamps_values() -> None:
    text = json.dumps(
        {
            "summary": "x" * 900,
            "confidence": 5,
            "notable": "only one",
            "user_mood": "m" * 300,
        }
    )
    observation = parse_observation(text)
    assert len(observation.summary) == 400
    assert observation.confidence == 1.0
    assert observation.notable == ("only one",)
    assert len(observation.user_mood_guess) == 48
    assert parse_observation(json.dumps({"confidence": -3})).confidence == 0.0


def test_parse_observation_string_confidence_and_list_summary() -> None:
    observation = parse_observation(
        json.dumps({"summary": ["a", "b"], "confidence": "0.6", "notable": ["a", "", "b"]})
    )
    assert observation.summary == "a, b"
    assert observation.confidence == pytest.approx(0.6)
    assert observation.notable == ("a", "b")


def test_vlm_refuses_when_screen_vision_disabled() -> None:
    async def scenario() -> None:
        backend = MockVLM()
        analyzer = VLMAnalyzer(
            backend,
            permissions=Permissions(screen_vision=False),
            min_interval_s=0,
        )
        assert await analyzer.analyse(make_frame()) is None
        assert analyzer.stats["skipped_permission"] == 1
        assert backend.requests == []

    asyncio.run(scenario())


def test_vlm_throttles_then_force_bypasses() -> None:
    clock = FakeClock()

    async def scenario() -> None:
        backend = MockVLM(json.dumps({"summary": "coding", "confidence": 0.9}))
        analyzer = VLMAnalyzer(backend, min_interval_s=8, clock=clock)
        first = await analyzer.analyse(make_frame())
        clock.advance(2)
        assert await analyzer.analyse(make_frame(2)) is None
        forced = await analyzer.analyse(make_frame(3), force=True)
        assert first is not None and forced is not None
        clock.advance(10)
        assert await analyzer.analyse(make_frame(4)) is not None
        assert analyzer.stats["skipped_throttled"] == 1

    asyncio.run(scenario())


def test_vlm_single_flight_skips_concurrent_scan() -> None:
    async def scenario() -> None:
        backend = MockVLM(json.dumps({"summary": "busy"}), delay_s=0.05)
        analyzer = VLMAnalyzer(backend, min_interval_s=0, permissions=Permissions())
        first, second = await asyncio.gather(
            analyzer.analyse(make_frame(1), force=True),
            analyzer.analyse(make_frame(2), force=True),
        )
        assert first is not None
        assert second is None
        assert analyzer.stats["skipped_busy"] == 1

    asyncio.run(scenario())


def test_vlm_timeout_releases_vram_burst() -> None:
    async def scenario() -> None:
        burst = RecordingBurst()
        backend = MockVLM(delay_s=0.2)
        analyzer = VLMAnalyzer(
            backend,
            vram_burst=burst,
            min_interval_s=0,
            timeout_s=0.05,
            max_burst_s=1.0,
        )
        assert await analyzer.analyse(make_frame(), force=True) is None
        assert analyzer.stats["timeouts"] == 1
        assert burst.entries == 1
        assert burst.exits == 1
        assert burst.active is False

    asyncio.run(scenario())


def test_vlm_holds_burst_and_publishes_observation() -> None:
    async def scenario() -> None:
        burst = RecordingBurst()
        bus = RecordingBus()
        backend = MockVLM(
            json.dumps({"summary": "writing code", "app": "VS Code", "confidence": 0.7})
        )
        analyzer = VLMAnalyzer(
            backend,
            vram_burst=burst,
            permissions=Permissions(screen_vision=True),
            bus=bus,
            min_interval_s=0,
        )
        observation = await analyzer.analyse(make_frame(), force=True)
        assert observation is not None
        assert burst.entries == burst.exits == 1
        assert bus.events[-1].type is EventType.SCENE_OBSERVATION
        assert bus.events[-1].payload["summary"] == "writing code"
        await analyzer.close()
        assert backend.closed is True

    asyncio.run(scenario())


def test_vlm_backend_failure_is_counted() -> None:
    async def scenario() -> None:
        analyzer = VLMAnalyzer(
            MockVLM(fail_with=RuntimeError("model crashed")),
            min_interval_s=0,
        )
        assert await analyzer.analyse(make_frame(), force=True) is None
        assert analyzer.stats["failed"] == 1

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Actions, registry and gate
# ---------------------------------------------------------------------------
def test_registry_has_full_catalog_with_unique_ids() -> None:
    registry = ActionRegistry()
    assert len(registry) >= 45
    assert len(set(registry.ids())) == len(registry)
    assert "antics.dodge_close_button" in registry
    assert all(set(action.requires) <= CAPABILITIES for action in registry.all())


def test_every_destructive_action_requires_confirmation() -> None:
    registry = ActionRegistry()
    destructive = registry.by_risk(RiskLevel.DESTRUCTIVE)
    assert destructive
    assert all(action.confirm for action in destructive)
    assert all(not action.reversible for action in destructive)


def test_action_validation_rejects_unsafe_declarations() -> None:
    with pytest.raises(ValueError):
        DesktopAction(
            id="x.bad",
            label="bad",
            category=ActionCategory.APP,
            risk=RiskLevel.DESTRUCTIVE,
            description="missing confirm flag",
        )
    with pytest.raises(ValueError):
        DesktopAction(
            id="x.unknown_capability",
            label="bad",
            category=ActionCategory.APP,
            risk=RiskLevel.SAFE,
            description="",
            requires=("teleportation",),
        )


def test_catalog_files_match_registry() -> None:
    registry = ActionRegistry()
    catalog = json.loads((ROOT / "config" / "desktop_actions.json").read_text(encoding="utf-8"))
    assert catalog["count"] == len(registry)
    assert {entry["id"] for entry in catalog["actions"]} == set(registry.ids())
    for entry in catalog["actions"]:
        action = registry.get(entry["id"])
        assert entry["risk"] == action.risk.name
        assert entry["category"] == str(action.category)
    markdown = (ROOT / "DESKTOP_ACTIONS_CATALOG.md").read_text(encoding="utf-8")
    assert "Generated by tools/render_action_catalog.py" in markdown
    assert f"**{len(registry)}**" in markdown


def test_gate_allows_safe_actions_by_default() -> None:
    gate = ActionGate(Permissions())
    decision = gate.evaluate(ActionRegistry().get("system.report_status"))
    assert decision.allowed is True
    assert decision.reason == "allowed"
    assert bool(decision) is True


def test_gate_denies_when_control_level_too_low() -> None:
    gate = ActionGate(Permissions(control_level=ControlLevel.PLAYFUL))
    decision = gate.evaluate(ActionRegistry().get("app.launch"))
    assert decision.allowed is False
    assert "control level" in decision.reason


def test_gate_denies_when_capability_permission_disabled() -> None:
    permissions = Permissions(control_level=ControlLevel.ASSERTIVE, allow_app_launch=False)
    gate = ActionGate(permissions)
    assert gate.evaluate(ActionRegistry().get("app.launch")).reason == (
        "launching apps is not permitted"
    )
    no_vision = ActionGate(Permissions(screen_vision=False))
    assert no_vision.evaluate(ActionRegistry().get("vision.analyse_screen")).reason == (
        "screen vision is disabled"
    )
    no_pause = ActionGate(Permissions(media_control=True, pause_music=False))
    assert no_pause.evaluate(ActionRegistry().get("media.pause")).reason == (
        "pausing music is not permitted"
    )


def test_gate_requires_confirmation_for_destructive_actions() -> None:
    permissions = Permissions(
        control_level=ControlLevel.FULL, allow_process_termination=True
    )
    gate = ActionGate(permissions)
    action = ActionRegistry().get("app.terminate_rival")
    unconfirmed = gate.evaluate(action)
    assert unconfirmed.allowed is False
    assert unconfirmed.reason == "destructive action requires confirmation"
    confirmed = gate.evaluate(action, confirmed=True)
    assert confirmed.allowed is True


def test_gate_blocks_everything_while_killswitch_engaged() -> None:
    killswitch = KillSwitch()
    gate = ActionGate(Permissions(), killswitch=killswitch)
    registry = ActionRegistry()
    assert gate.evaluate(registry.get("window.hide_self")).allowed is True
    killswitch.engage("test")
    decision = gate.evaluate(registry.get("window.hide_self"))
    assert decision.allowed is False
    assert decision.reason == "kill switch engaged"
    killswitch.release()
    assert gate.evaluate(registry.get("window.hide_self")).allowed is True


def test_gate_defers_playful_actions_during_user_turn() -> None:
    gate = ActionGate(Permissions())
    registry = ActionRegistry()
    assert gate.evaluate(registry.get("cursor.nudge"), user_turn_active=True).allowed is False
    assert gate.evaluate(registry.get("system.report_status"), user_turn_active=True).allowed is True


def test_gate_enforces_cooldown() -> None:
    clock = FakeClock()
    gate = ActionGate(Permissions(), clock=clock)
    action = ActionRegistry().get("antics.popup_tease")
    assert gate.evaluate(action).allowed is True
    gate.note_executed(action)
    clock.advance(0.1)
    cooling = gate.evaluate(action)
    assert cooling.allowed is False
    assert cooling.reason == "cooldown active"
    assert cooling.retry_after_s == pytest.approx(0.4)
    clock.advance(1.0)
    assert gate.evaluate(action).allowed is True
    gate.reset()
    assert gate.remaining_cooldown(action) == 0.0


def test_mock_executor_records_calls() -> None:
    async def scenario() -> None:
        registry = ActionRegistry()
        executor = MockExecutor(fail_ids={"window.hide_self"})
        ok = await executor.execute(registry.get("system.report_status"))
        failed = await executor.execute(registry.get("window.hide_self"), {"reason": "test"})
        assert ok.ok is True
        assert failed.ok is False
        assert [call[0] for call in executor.calls] == [
            "system.report_status",
            "window.hide_self",
        ]
        assert executor.calls[1][1] == {"reason": "test"}

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="non-Windows degradation path")
def test_windows_executor_reports_unavailable_platform() -> None:
    async def scenario() -> None:
        executor = WindowsActionExecutor()
        result = await executor.execute(ActionRegistry().get("window.minimize_other"))
        assert result.ok is False
        assert "Windows" in result.detail

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Antics
# ---------------------------------------------------------------------------
def test_antics_escalates_stage_by_stage() -> None:
    clock = FakeClock()
    engine = AnticsEngine(
        clock=clock,
        rng=random.Random(7),
        stage_cooldowns=(10, 10, 10, 10, 10),
        max_concurrent_popups=6,
    )
    first = engine.next_beat(Provocation.IGNORED)
    assert first is not None
    assert first.stage is AnticStage.SUBTLE_REMARK
    assert first.action_id == "antics.remark"
    assert engine.stage is AnticStage.POPUP

    assert engine.next_beat(Provocation.IGNORED) is None  # cooldown

    expected = [
        (AnticStage.POPUP, "antics.popup_tease"),
        (AnticStage.DODGE_CLOSE, "antics.dodge_close_button"),
        (AnticStage.CASCADE, "antics.cascade_windows"),
        (AnticStage.CLINGY_TAKEOVER, "antics.clingy_takeover"),
    ]
    for stage, action_id in expected:
        clock.advance(10)
        beat = engine.next_beat(Provocation.CLOSE_ATTEMPT)
        assert beat is not None
        assert beat.stage is stage
        assert beat.action_id == action_id
    clock.advance(10)
    final = engine.next_beat(Provocation.IGNORED)
    assert final is not None
    assert final.stage is AnticStage.CLINGY_TAKEOVER  # stays at the top stage


def test_antics_stage_payloads_and_popup_caps() -> None:
    clock = FakeClock()
    engine = AnticsEngine(
        clock=clock,
        rng=random.Random(1),
        stage_cooldowns=(0, 0, 0, 0, 0),
        max_concurrent_popups=2,
        popup_ttl_s=30,
    )
    popup_counts = []
    for _ in range(6):
        beat = engine.next_beat(Provocation.CLOSE_ATTEMPT)
        assert beat is not None
        popup_counts.append(beat.popup_count)
        clock.advance(1)
    assert popup_counts[0] == 0  # subtle remark spawns no pop-up
    assert popup_counts[1] == 1
    assert popup_counts[2] == 0  # dodge stage
    assert all(count <= 2 for count in popup_counts)
    assert engine.active_popups <= 2
    assert engine.stats()["beats_emitted"] == 6


def test_antics_dodge_geometry_is_clamped() -> None:
    bounds = ScreenBounds(0, 0, 1920, 1080)
    dodge = DodgeParams(max_dodges=3, jitter_px=20, step_px=200, bounds=bounds)
    x, y = dodge.next_position(500, 500, dodge_index=0, bounds_offset=(300, 200))
    assert bounds.left <= x <= bounds.right - 300
    assert bounds.top <= y <= bounds.bottom - 200
    far_x, far_y = dodge.next_position(5000, 5000, dodge_index=4, bounds_offset=(300, 200))
    assert far_x == bounds.right - 300
    assert far_y == bounds.bottom - 200


def test_clamp_to_screen_handles_oversized_windows() -> None:
    bounds = ScreenBounds(0, 0, 1000, 800)
    assert clamp_to_screen(2000, 900, 300, 200, bounds) == (700, 600)
    assert clamp_to_screen(-50, -50, 300, 200, bounds) == (0, 0)
    assert clamp_to_screen(100, 100, 2000, 900, bounds) == (0, 0)


def test_antics_stand_down_is_immediate_and_resets_ladder() -> None:
    clock = FakeClock()
    engine = AnticsEngine(clock=clock, rng=random.Random(3), stage_cooldowns=(60,) * 5)
    assert engine.next_beat().stage is AnticStage.SUBTLE_REMARK
    engine.stand_down()
    assert engine.stage is AnticStage.SUBTLE_REMARK
    assert engine.active_popups == 0
    assert engine.stats()["stand_downs"] == 1
    restart = engine.next_beat(now=clock.now + 1)
    assert restart is not None and restart.stage is AnticStage.SUBTLE_REMARK


def test_antics_disabled_by_killswitch() -> None:
    clock = FakeClock()
    killswitch = KillSwitch()
    engine = AnticsEngine(clock=clock, killswitch=killswitch, stage_cooldowns=(0,) * 5)
    assert engine.next_beat() is not None
    killswitch.engage("safety")
    assert engine.next_beat() is None
    assert engine.stage is AnticStage.SUBTLE_REMARK
    assert engine.active_popups == 0


def test_antics_multilingual_pools_and_events() -> None:
    clock = FakeClock()
    bus = RecordingBus()
    engine = AnticsEngine(
        clock=clock,
        language="ja",
        bus=bus,
        rng=random.Random(2),
        stage_cooldowns=(0,) * 5,
    )
    beat = engine.next_beat(Provocation.IGNORED)
    assert beat is not None
    assert beat.language == "ja"
    assert beat.message in MESSAGE_POOLS["ja"][AnticStage.SUBTLE_REMARK]
    assert bus.events[-1].type is EventType.PROACTIVE_ACTION
    assert bus.events[-1].payload["kind"] == "antic"

    assert engine.set_language("zh-CN") == "zh"
    assert engine.set_language("klingon") == "en"
    engine.set_language("es")
    clock.advance(1)
    spanish = engine.next_beat(Provocation.IDLE)
    assert spanish is not None
    assert spanish.message in MESSAGE_POOLS["es"][spanish.stage]


def test_antics_language_pools_cover_every_stage() -> None:
    for language, pools in MESSAGE_POOLS.items():
        assert set(pools) == set(AnticStage), language
        for messages in pools.values():
            assert len(messages) >= 2


# ---------------------------------------------------------------------------
# Kill-switch
# ---------------------------------------------------------------------------
def test_killswitch_engage_release_is_idempotent_and_notifies() -> None:
    killswitch = KillSwitch()
    seen: list[tuple[bool, str | None]] = []
    unsubscribe = killswitch.subscribe(lambda engaged, reason: seen.append((engaged, reason)))
    assert killswitch.engage("test") is True
    assert killswitch.engage("again") is False
    assert killswitch.engaged is True
    assert killswitch.reason == "test"
    assert killswitch.release() is True
    assert killswitch.release() is False
    assert seen == [(True, "test"), (False, None)]
    unsubscribe()
    killswitch.engage("after unsubscribe")
    assert len(seen) == 2


def test_killswitch_publishes_safety_events() -> None:
    bus = RecordingBus()
    killswitch = KillSwitch(bus=bus)
    killswitch.engage("window close spam")
    killswitch.release()
    assert [event.type for event in bus.events] == [
        EventType.SAFETY_KILL_ENGAGED,
        EventType.SAFETY_KILL_RELEASED,
    ]
    assert bus.events[0].priority.value == 0


def test_killswitch_toggle_and_metadata() -> None:
    killswitch = KillSwitch()
    assert killswitch.hotkey.label == "Ctrl+Alt+Shift+Backspace"
    assert killswitch.toggle() is True
    assert killswitch.toggle() is False
    assert killswitch.stats()["hotkey"] == "Ctrl+Alt+Shift+Backspace"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX degradation path")
def test_killswitch_hotkey_unavailable_off_windows() -> None:
    killswitch = KillSwitch()
    assert killswitch.register_windows_hotkey() is False
    assert killswitch.start_listener() is False
    assert "Windows" in (killswitch.last_error or "")


def test_permissions_reexport_matches_core() -> None:
    assert ExportedPermissions is Permissions
