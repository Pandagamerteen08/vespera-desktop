"""Tests for the avatar, voice and vision runtime loops."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from avatar_3d.expressions import ExpressionController
from avatar_3d.overlay import InMemoryOverlayTransport, OverlayController, OverlaySettings
from avatar_3d.wardrobe import OutfitLockedError, WardrobeController
from core.avatar_runtime import AvatarRuntime
from core.events import EventBus, EventType, make_event
from core.pacing import FramePacingGovernor, PacingSample
from core.permissions import Permissions
from core.vision_runtime import VisionRuntime
from core.voice_runtime import VoiceRuntime
from vision_desktop.capture import MockCapturer
from vision_desktop.telemetry import InMemoryWindowMonitor, WindowInfo
from vision_desktop.vlm import MockVLM, VLMAnalyzer
from voice.stt import MockSTT, STTSegmenter
from voice.tts import MockTTSEngine
from voice.vad import EnergyVAD, SelfSpeechGate

LOUD = [0.5] * 512
QUIET = [0.0] * 512
OBSERVATION = json.dumps(
    {
        "summary": "He is chatting with a rival AI instead of me.",
        "app": "Chrome",
        "activity": "talking to another assistant",
        "user_mood": "curious",
        "notable": ["rival AI open"],
        "confidence": 0.82,
    }
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class FakeOverlay:
    def __init__(self, *, fail: bool = False) -> None:
        self.frames: list[dict] = []
        self.visemes: list[tuple[str, float, float]] = []
        self.hitmasks: list[tuple[int, int, bytes, list]] = []
        self.fail = fail

    def push_frame(self, payload: dict) -> None:
        if self.fail:
            raise RuntimeError("overlay is gone")
        self.frames.append(payload)

    def push_viseme(self, viseme: str, amplitude: float, t: float) -> None:
        if self.fail:
            raise RuntimeError("overlay is gone")
        self.visemes.append((viseme, amplitude, t))

    def push_hitmask(self, width, height, data, *, hotspots=None) -> None:  # type: ignore[no-untyped-def]
        self.hitmasks.append((width, height, data, list(hotspots or [])))


def make_avatar(
    *,
    tier: int = 2,
    bus: EventBus | None = None,
    pacing: FramePacingGovernor | None = None,
    overlay: object | None = None,
    stats_interval_s: float = 1.0,
    clock=None,  # type: ignore[no-untyped-def]
) -> AvatarRuntime:
    expressions = ExpressionController(clock=lambda: 0.0, blink_interval_s=(999, 999))
    return AvatarRuntime(
        expressions,
        overlay or FakeOverlay(),
        pacing=pacing,
        wardrobe=WardrobeController(tier=tier),
        bus=bus,
        clock=clock or time.monotonic,
        target_fps=60,
        stats_interval_s=stats_interval_s,
    )


def make_voice(
    *,
    bus: EventBus | None = None,
    gate: SelfSpeechGate | None = None,
    text: str = "hello there",
    sink=None,  # type: ignore[no-untyped-def]
    stt=None,  # type: ignore[no-untyped-def]
    tts=None,  # type: ignore[no-untyped-def]
    clock=None,  # type: ignore[no-untyped-def]
) -> VoiceRuntime:
    vad = EnergyVAD(threshold=0.01, onset_frames=2, hangover_frames=3, clock=lambda: 0.0)
    segmenter = STTSegmenter(preroll_frames=0, min_utterance_ms=0, max_utterance_ms=15_000)
    return VoiceRuntime(
        vad=vad,
        segmenter=segmenter,
        stt=stt or MockSTT(text=text),
        tts=tts or MockTTSEngine(sample_rate=16_000, chunk_ms=40, chunks_per_text=2),
        bus=bus,
        gate=gate,
        viseme_sink=sink,
        clock=clock or (lambda: 0.0),
    )


def feed(runtime: VoiceRuntime, frame: list[float], count: int) -> list:
    out = []
    for _ in range(count):
        out.extend(runtime.feed_pcm(frame))
    return out


def history_types(bus: EventBus) -> list[EventType]:
    return [event.type for event in bus.history]


class StubPolicy:
    def __init__(self, reason: str | None = None) -> None:
        self.reason = reason
        self.calls = 0

    def observe(self, _window):  # type: ignore[no-untyped-def]
        self.calls += 1
        return [SimpleNamespace(reason=self.reason)] if self.reason else []


class NullCapture:
    def __init__(self) -> None:
        self.calls = 0

    def capture(self, *, force: bool = False):  # type: ignore[no-untyped-def]
        self.calls += 1
        return None

    def monitors(self):  # type: ignore[no-untyped-def]
        return []

    def close(self) -> None:
        return None


class FailingMonitor:
    def active_window(self):  # type: ignore[no-untyped-def]
        raise RuntimeError("telemetry exploded")

    def list_windows(self):  # type: ignore[no-untyped-def]
        return []

    def close(self) -> None:
        return None


def make_vision(
    *,
    bus: EventBus | None = None,
    permissions: Permissions | None = None,
    policy: StubPolicy | None = None,
    clock=None,  # type: ignore[no-untyped-def]
    min_scan_interval_s: float = 8.0,
    monitor=None,  # type: ignore[no-untyped-def]
    capture=None,  # type: ignore[no-untyped-def]
    vlm_response: str = OBSERVATION,
) -> tuple[VisionRuntime, object, MockVLM]:
    window = WindowInfo(hwnd=42, title="ChatGPT — Chrome", process="chrome.exe", pid=7)
    real_monitor = monitor or InMemoryWindowMonitor([window])
    real_capture = capture or MockCapturer(width=8, height=8, target_fps=1_000_000)
    vlm = MockVLM(vlm_response)
    analyzer = VLMAnalyzer(
        vlm,
        permissions=permissions or Permissions(),
        bus=bus,
        min_interval_s=0.0,
        timeout_s=1.0,
        max_burst_s=1.0,
    )
    runtime = VisionRuntime(
        capture=real_capture,
        monitor=real_monitor,
        analyzer=analyzer,
        trigger_policy=policy,
        permissions=permissions or Permissions(),
        bus=bus,
        clock=clock or (lambda: 0.0),
        min_scan_interval_s=min_scan_interval_s,
        poll_interval_s=0.01,
    )
    return runtime, real_capture, vlm


# ---------------------------------------------------------------------------
# Avatar runtime
# ---------------------------------------------------------------------------
def test_avatar_tick_pushes_frame_payload() -> None:
    runtime = make_avatar()
    runtime.tick(1 / 60)
    overlay = runtime.overlay
    assert isinstance(overlay, FakeOverlay)
    assert len(overlay.frames) == 1
    payload = overlay.frames[0]
    assert payload["preset"] == "neutral"
    assert "blendshapes" in payload and "gaze" in payload


def test_avatar_tick_without_push_only_advances() -> None:
    runtime = make_avatar()
    frame = runtime.tick(1 / 60, push=False)
    assert frame.preset == "neutral"
    assert runtime.overlay.frames == []  # type: ignore[attr-defined]
    assert runtime.status()["frames"] == 1
    assert runtime.status()["frame_pushes"] == 0


def test_avatar_emotion_reaches_payload() -> None:
    runtime = make_avatar()
    runtime.set_emotion("happy", intensity=1.0)
    for _ in range(40):
        runtime.tick(1 / 60)
    payload = runtime.overlay.frames[-1]  # type: ignore[attr-defined]
    assert payload["preset"] == "happy"
    assert payload["blendshapes"]["mouthSmileLeft"] > 0.3


def test_avatar_viseme_is_pushed_only_while_speaking() -> None:
    runtime = make_avatar()
    runtime.set_viseme("aa", 0.9)
    runtime.tick(1 / 60)
    overlay = runtime.overlay
    assert isinstance(overlay, FakeOverlay)
    assert len(overlay.visemes) == 1
    assert overlay.visemes[0][0] == "aa"
    runtime.set_viseme("sil", 0.0)
    runtime.tick(1 / 60)
    assert len(overlay.visemes) == 1


def test_avatar_gaze_is_smoothed_into_payload() -> None:
    runtime = make_avatar()
    runtime.set_gaze(1.0, -1.0)
    for _ in range(60):
        runtime.tick(1 / 60)
    gaze = runtime.overlay.frames[-1]["gaze"]  # type: ignore[attr-defined]
    assert gaze[0] > 0.5
    assert gaze[1] < -0.5


def test_avatar_equip_outfit_and_publish_event() -> None:
    bus = EventBus()
    runtime = make_avatar(bus=bus, tier=2)
    outfit = runtime.equip_outfit("date_dress")
    assert outfit.id == "date_dress"
    assert runtime.status()["wardrobe"]["current"] == "date_dress"
    asyncio.run(bus.drain())
    assert EventType.AVATAR_OUTFIT_CHANGED in history_types(bus)


def test_avatar_locked_outfit_raises() -> None:
    runtime = make_avatar(tier=0)
    with pytest.raises(OutfitLockedError):
        runtime.equip_outfit("sleepwear")


def test_avatar_hitmask_is_forwarded() -> None:
    runtime = make_avatar()
    runtime.push_hitmask(2, 2, b"\x00\xff\xff\x00", hotspots=[{"x": 0, "y": 0}])
    overlay = runtime.overlay
    assert isinstance(overlay, FakeOverlay)
    width, height, data, hotspots = overlay.hitmasks[0]
    assert (width, height) == (2, 2)
    assert data == b"\x00\xff\xff\x00"
    assert hotspots == [{"x": 0, "y": 0}]


def test_avatar_status_reports_counters() -> None:
    runtime = make_avatar()
    runtime.set_emotion("playful")
    runtime.set_viseme("mbp", 0.4)
    runtime.tick(1 / 60)
    status = runtime.status()
    assert status["frames"] == 1
    assert status["frame_pushes"] == 1
    assert status["viseme_pushes"] == 1
    assert status["preset"] == "playful"
    assert status["speaking"] is True
    assert status["fps"] == 60


def test_avatar_overlay_failure_is_counted_not_raised() -> None:
    runtime = make_avatar(overlay=FakeOverlay(fail=True))
    frame = runtime.tick(1 / 60)
    assert frame.preset == "neutral"
    assert runtime.status()["errors"] == 1
    runtime.tick(1 / 60)
    assert runtime.status()["errors"] == 2


def test_avatar_frame_interval_follows_pacing() -> None:
    pacing = FramePacingGovernor(default_fps=60, downshift_fps=30, clock=lambda: 0.0)
    runtime = make_avatar(pacing=pacing)
    assert runtime.current_fps == 60
    pacing.observe(PacingSample(vlm_active=True))
    assert runtime.current_fps == 30
    assert runtime.frame_interval_s == pytest.approx(1 / 30)


def test_avatar_run_pushes_frames_until_stopped() -> None:
    async def scenario() -> FakeOverlay:
        runtime = make_avatar()
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(0.05)
        runtime.stop()
        await asyncio.wait_for(task, timeout=2.0)
        overlay = runtime.overlay
        assert isinstance(overlay, FakeOverlay)
        return overlay

    overlay = asyncio.run(scenario())
    assert overlay.frames


def test_avatar_safety_kill_stops_the_loop() -> None:
    async def scenario() -> None:
        bus = EventBus()
        runtime = make_avatar(bus=bus)
        runner = asyncio.create_task(bus.run())
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(0.02)
        await bus.publish(make_event(EventType.SAFETY_KILL_ENGAGED, source="test"))
        await asyncio.wait_for(task, timeout=2.0)
        assert runtime.running is False
        await bus.stop()
        await runner

    asyncio.run(scenario())


def test_avatar_run_publishes_render_stats() -> None:
    async def scenario() -> EventBus:
        bus = EventBus()
        runtime = make_avatar(bus=bus, stats_interval_s=0.01)
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(0.05)
        runtime.stop()
        await asyncio.wait_for(task, timeout=2.0)
        await bus.drain()
        return bus

    bus = asyncio.run(scenario())
    assert EventType.RENDER_STATS in history_types(bus)


def test_avatar_run_twice_raises() -> None:
    runtime = make_avatar()

    async def scenario() -> None:
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(0)
        with pytest.raises(RuntimeError):
            await runtime.run()
        runtime.stop()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(scenario())


def test_avatar_detach_removes_safety_subscription() -> None:
    bus = EventBus()
    runtime = make_avatar(bus=bus)
    assert bus.subscriber_count(EventType.SAFETY_KILL_ENGAGED) == 1
    runtime.detach()
    assert bus.subscriber_count(EventType.SAFETY_KILL_ENGAGED) == 0


def test_avatar_default_overlay_controller_integration() -> None:
    transport = InMemoryOverlayTransport()
    controller = OverlayController(OverlaySettings(fps=60), transport=transport)
    runtime = make_avatar(overlay=controller)
    runtime.set_emotion("shy")
    runtime.tick(1 / 60)
    message = transport.last("avatar.frame")
    assert message is not None
    assert message["frame"]["preset"] == "shy"


# ---------------------------------------------------------------------------
# Voice runtime
# ---------------------------------------------------------------------------
def test_voice_onset_published_once() -> None:
    bus = EventBus()
    runtime = make_voice(bus=bus)
    feed(runtime, LOUD, 3)
    asyncio.run(bus.drain())
    assert history_types(bus).count(EventType.USER_SPEECH_START) == 1
    assert runtime.onsets == 1


def test_voice_silence_publishes_nothing() -> None:
    bus = EventBus()
    runtime = make_voice(bus=bus)
    feed(runtime, QUIET, 20)
    asyncio.run(bus.drain())
    assert bus.history == ()
    assert runtime.onsets == 0


def test_voice_offset_published_once() -> None:
    bus = EventBus()
    runtime = make_voice(bus=bus)
    feed(runtime, LOUD, 4)
    feed(runtime, QUIET, 4)
    asyncio.run(bus.drain())
    types = history_types(bus)
    assert types.count(EventType.USER_SPEECH_START) == 1
    assert types.count(EventType.USER_SPEECH_END) == 1
    assert runtime.speech_active is False


def test_voice_emits_utterance_after_hangover() -> None:
    runtime = make_voice()
    completed = feed(runtime, LOUD, 20) + feed(runtime, QUIET, 4)
    assert len(completed) == 1
    assert completed[0].duration_s > 0.2
    assert runtime.pending_utterances == 1
    assert runtime.status()["utterances"] == 1


def test_voice_buffers_partial_frames() -> None:
    runtime = make_voice()
    runtime.feed_pcm([0.5] * 100)
    assert runtime.frames_fed == 0
    runtime.feed_pcm([0.5] * 412)
    assert runtime.frames_fed == 1


def test_voice_gate_suppresses_own_speech() -> None:
    gate = SelfSpeechGate(clock=lambda: 0.0)
    gate.note_playback_started()
    bus = EventBus()
    runtime = make_voice(bus=bus, gate=gate)
    feed(runtime, LOUD, 6)
    asyncio.run(bus.drain())
    assert bus.history == ()
    assert runtime.frames_fed == 0
    assert runtime.suppressed == 6
    assert runtime.onsets == 0


def test_voice_gate_reopens_after_echo_tail() -> None:
    now = {"t": 0.0}
    gate = SelfSpeechGate(clock=lambda: now["t"], echo_tail_ms=200)
    runtime = make_voice(gate=gate, clock=lambda: now["t"])
    gate.note_playback_started()
    feed(runtime, LOUD, 4)
    assert runtime.frames_fed == 0

    gate.note_playback_finished()
    feed(runtime, LOUD, 2)
    assert runtime.frames_fed == 0  # still inside the echo tail

    now["t"] = 0.3
    feed(runtime, LOUD, 3)
    assert runtime.frames_fed == 3
    assert runtime.onsets == 1


def test_voice_transcription_publishes_final_transcript() -> None:
    bus = EventBus()
    runtime = make_voice(bus=bus, text="turn the music down")
    feed(runtime, LOUD, 20)
    feed(runtime, QUIET, 4)
    transcripts = asyncio.run(runtime.transcribe_pending())
    asyncio.run(bus.drain())
    assert len(transcripts) == 1
    assert transcripts[0].text == "turn the music down"
    assert EventType.TRANSCRIPT_FINAL in history_types(bus)
    final = next(event for event in bus.history if event.type is EventType.TRANSCRIPT_FINAL)
    assert final.get("text") == "turn the music down"
    assert runtime.transcripts == 1


def test_voice_transcription_handles_two_utterances() -> None:
    runtime = make_voice(text="again")
    feed(runtime, LOUD, 16)
    feed(runtime, QUIET, 4)
    feed(runtime, LOUD, 16)
    feed(runtime, QUIET, 4)
    transcripts = asyncio.run(runtime.transcribe_pending())
    assert len(transcripts) == 2
    assert runtime.transcripts == 2


def test_voice_transcription_failure_is_contained() -> None:
    class BrokenSTT:
        available = True

        def transcribe(self, utterance, *, language=None):  # type: ignore[no-untyped-def]
            raise RuntimeError("model melted")

    runtime = make_voice(stt=BrokenSTT())
    feed(runtime, LOUD, 20)
    feed(runtime, QUIET, 4)
    assert asyncio.run(runtime.transcribe_pending()) == []
    assert runtime.errors == 1


def test_voice_speak_streams_frames_to_sink() -> None:
    seen: list[tuple[str, float, float]] = []
    runtime = make_voice(sink=lambda v, a, t: seen.append((v, a, t)))
    frames = asyncio.run(runtime.speak("Hmph. Fine."))
    assert frames > 0
    assert len(seen) == frames
    assert all(0.0 <= amplitude <= 1.0 for _v, amplitude, _t in seen)
    assert runtime.speech_frames == frames
    assert runtime.is_speaking is False


def test_voice_speak_publishes_tts_events() -> None:
    bus = EventBus()
    runtime = make_voice(bus=bus)
    asyncio.run(runtime.speak("Say something already."))
    asyncio.run(bus.drain())
    types = history_types(bus)
    assert EventType.TTS_SYNTHESIS_BEGIN in types
    assert EventType.VISEME_FRAME in types
    assert EventType.TTS_END in types


def test_voice_speak_empty_text_is_noop() -> None:
    runtime = make_voice()
    assert asyncio.run(runtime.speak("   ")) == 0
    assert runtime.speech_frames == 0


def test_voice_cancel_is_safe_when_idle() -> None:
    runtime = make_voice()
    runtime.cancel()
    assert runtime.is_speaking is False
    assert runtime.cancelled == 1
    runtime.cancel()
    assert runtime.cancelled == 2


def test_voice_flush_emits_partial_utterance() -> None:
    runtime = make_voice()
    feed(runtime, LOUD, 8)
    utterance = runtime.flush()
    assert utterance is not None
    assert runtime.pending_utterances == 1


def test_voice_status_reports_session_counters() -> None:
    runtime = make_voice()
    feed(runtime, LOUD, 3)
    feed(runtime, QUIET, 4)
    status = runtime.status()
    assert status["onsets"] == 1
    assert status["offsets"] == 1
    assert status["frames_fed"] == 7
    assert status["gate_open"] is True
    assert status["language"] == "en"


def test_voice_feed_empty_returns_nothing() -> None:
    runtime = make_voice()
    assert runtime.feed_pcm([]) == []
    assert runtime.frames_fed == 0


# ---------------------------------------------------------------------------
# Vision runtime
# ---------------------------------------------------------------------------
def test_vision_permission_off_skips_everything() -> None:
    bus = EventBus()
    permissions = Permissions(screen_vision=False)
    runtime, capture, vlm = make_vision(
        bus=bus, permissions=permissions, policy=StubPolicy("rival_ai_opened")
    )
    observation = asyncio.run(runtime.poll_once())
    asyncio.run(bus.drain())
    assert observation is None
    assert capture.frames == []  # type: ignore[attr-defined]
    assert vlm.requests == []
    assert runtime.skipped_permission == 1
    assert bus.history == ()


def test_vision_publishes_focus_only_on_change() -> None:
    bus = EventBus()
    runtime, _capture, _vlm = make_vision(bus=bus)
    asyncio.run(runtime.poll_once())
    asyncio.run(runtime.poll_once())
    asyncio.run(bus.drain())
    focus_events = [e for e in bus.history if e.type is EventType.DESKTOP_WINDOW_FOCUS]
    assert len(focus_events) == 1
    assert focus_events[0].get("window")["title"].startswith("ChatGPT")
    assert runtime.focus_events == 1


def test_vision_publishes_new_focus_when_window_changes() -> None:
    bus = EventBus()
    window_a = WindowInfo(hwnd=1, title="Editor", process="code.exe")
    window_b = WindowInfo(hwnd=2, title="ChatGPT", process="chrome.exe")
    monitor = InMemoryWindowMonitor([window_a, window_b])
    runtime, _capture, _vlm = make_vision(bus=bus, monitor=monitor)
    asyncio.run(runtime.poll_once())
    monitor.focus("hwnd:2")
    asyncio.run(runtime.poll_once())
    asyncio.run(bus.drain())
    focus_events = [e for e in bus.history if e.type is EventType.DESKTOP_WINDOW_FOCUS]
    assert len(focus_events) == 2


def test_vision_triggered_scan_returns_observation() -> None:
    bus = EventBus()
    runtime, _capture, vlm = make_vision(bus=bus, policy=StubPolicy("rival_ai_opened"))
    observation = asyncio.run(runtime.poll_once())
    asyncio.run(bus.drain())
    assert observation is not None
    assert "rival" in observation.summary.lower()
    assert len(vlm.requests) == 1
    assert runtime.scans == 1
    assert runtime.status()["last_scan_reason"] == "rival_ai_opened"
    assert EventType.SCENE_OBSERVATION in history_types(bus)


def test_vision_ignores_non_scan_trigger() -> None:
    runtime, _capture, vlm = make_vision(policy=StubPolicy("window_focus"))
    assert asyncio.run(runtime.poll_once()) is None
    assert vlm.requests == []
    assert runtime.scans == 0


def test_vision_manual_request_forces_scan() -> None:
    runtime, _capture, vlm = make_vision(policy=None)
    assert asyncio.run(runtime.poll_once()) is None
    runtime.request_scan("user_asked")
    observation = asyncio.run(runtime.poll_once())
    assert observation is not None
    assert len(vlm.requests) == 1
    assert runtime.status()["last_scan_reason"] == "user_asked"


def test_vision_throttles_repeated_scans() -> None:
    now = {"t": 0.0}
    runtime, _capture, vlm = make_vision(
        policy=StubPolicy("rival_ai_opened"), clock=lambda: now["t"], min_scan_interval_s=8.0
    )
    assert asyncio.run(runtime.poll_once()) is not None
    now["t"] = 2.0
    assert asyncio.run(runtime.poll_once()) is None
    assert runtime.skipped_throttle == 1
    assert len(vlm.requests) == 1


def test_vision_scan_allowed_after_throttle_expires() -> None:
    now = {"t": 0.0}
    runtime, _capture, vlm = make_vision(
        policy=StubPolicy("rival_ai_opened"), clock=lambda: now["t"], min_scan_interval_s=8.0
    )
    assert asyncio.run(runtime.poll_once()) is not None
    now["t"] = 9.0
    assert asyncio.run(runtime.poll_once()) is not None
    assert runtime.scans == 2
    assert len(vlm.requests) == 2


def test_vision_handles_capture_returning_none() -> None:
    capture = NullCapture()
    runtime, _capture, vlm = make_vision(capture=capture, policy=StubPolicy("rival_ai_opened"))
    assert asyncio.run(runtime.poll_once()) is None
    assert capture.calls == 1
    assert vlm.requests == []
    assert runtime.errors == 0


def test_vision_handles_monitor_failure() -> None:
    runtime, _capture, vlm = make_vision(monitor=FailingMonitor())
    assert asyncio.run(runtime.poll_once()) is None
    assert runtime.errors == 1
    assert vlm.requests == []


def test_vision_analyzer_failure_returns_none() -> None:
    runtime, _capture, _vlm = make_vision(policy=StubPolicy("rival_ai_opened"))
    runtime.analyzer.backend.fail_with = RuntimeError("VLM crashed")  # type: ignore[attr-defined]
    assert asyncio.run(runtime.poll_once()) is None
    assert runtime.scans == 1
    assert runtime.last_observation is None


def test_vision_status_reports_observation_summary() -> None:
    runtime, _capture, _vlm = make_vision(policy=StubPolicy("rival_ai_opened"))
    asyncio.run(runtime.poll_once())
    status = runtime.status()
    assert "rival" in status["last_observation"].lower()
    assert status["screen_vision"] is True
    assert status["scans"] == 1


def test_vision_run_loop_polls_and_stops() -> None:
    runtime, _capture, _vlm = make_vision(policy=None)

    async def scenario() -> None:
        task = asyncio.create_task(runtime.run())
        await asyncio.sleep(0.04)
        runtime.stop()
        await asyncio.wait_for(task, timeout=2.0)

    asyncio.run(scenario())
    assert runtime.polls >= 1
    assert runtime.running is False


def test_vision_stop_is_idempotent() -> None:
    runtime, _capture, _vlm = make_vision()
    runtime.stop()
    runtime.stop()
    assert runtime.running is False
