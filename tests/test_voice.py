"""Tests for the voice subsystem — all pure logic, no devices and no models."""

from __future__ import annotations

import asyncio
import math
import sys

import pytest

from core.events import EventBus, EventType
from core.permissions import Permissions
from voice.audio_session import (
    MediaReactionPolicy,
    MediaState,
    NullMediaController,
    WindowsMediaSession,
)
from voice.stt import FasterWhisperSTT, MockSTT, STTSegmenter, STTStream, Utterance
from voice.tts import (
    ARPABET_VOWELS,
    PHONEME_TO_VISEME,
    MockTTSEngine,
    StreamingSpeechOutput,
    Viseme,
    VisemeTimeline,
    XTTSAdapter,
    estimate_phonemes_from_text,
    synthesize_envelope,
    to_viseme,
)
from voice.vad import (
    EnergyVAD,
    SelfSpeechGate,
    SileroVAD,
    VadFrame,
    VoiceActivityDetector,
    frame_rms,
)

SAMPLE_RATE = 16_000
FRAME = 160  # 10 ms frames keep the arithmetic trivial


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def tone(count: int = FRAME, amplitude: float = 0.3, freq: float = 220.0) -> list[float]:
    return [
        amplitude * math.sin(2 * math.pi * freq * index / SAMPLE_RATE) for index in range(count)
    ]


SILENCE = [0.0] * FRAME


def vad_frame(
    index: int,
    t: float,
    *,
    voiced: bool,
    started: bool = False,
    ended: bool = False,
) -> VadFrame:
    return VadFrame(
        index=index,
        t=t,
        rms=0.2 if voiced else 0.0,
        voiced=voiced,
        speech_started=started,
        speech_ended=ended,
    )


async def _text_chunks(*parts: str):
    for part in parts:
        yield part


# ---------------------------------------------------------------------------
# VAD
# ---------------------------------------------------------------------------
def test_frame_rms_matches_known_value() -> None:
    assert frame_rms([0.0, 0.0, 0.0]) == 0.0
    assert frame_rms([0.5]) == pytest.approx(0.5)
    assert frame_rms([1.0, -1.0]) == pytest.approx(1.0)


def test_silence_never_triggers_speech() -> None:
    vad = EnergyVAD(onset_frames=2, hangover_frames=2)
    frames = [vad.process_frame(SILENCE) for _ in range(20)]
    assert not any(frame.voiced for frame in frames)
    assert not any(frame.speech_started for frame in frames)
    assert all(not frame.suppressed for frame in frames)


def test_onset_requires_consecutive_loud_frames() -> None:
    vad = EnergyVAD(onset_frames=3, hangover_frames=2)
    first = vad.process_frame(tone())
    second = vad.process_frame(tone())
    third = vad.process_frame(tone())
    assert first.voiced is False and first.speech_started is False
    assert second.voiced is False and second.speech_started is False
    assert third.voiced is True
    assert third.speech_started is True


def test_short_blip_does_not_start_speech() -> None:
    vad = EnergyVAD(onset_frames=4, hangover_frames=2)
    vad.process_frame(tone())
    vad.process_frame(SILENCE)
    for _ in range(10):
        frame = vad.process_frame(SILENCE)
        assert frame.speech_started is False


def test_hangover_keeps_utterance_open_then_ends() -> None:
    vad = EnergyVAD(onset_frames=1, hangover_frames=5)
    assert vad.process_frame(tone()).speech_started is True
    for _ in range(4):
        frame = vad.process_frame(SILENCE)
        assert frame.voiced is True
        assert frame.speech_ended is False
    final = vad.process_frame(SILENCE)
    assert final.voiced is False
    assert final.speech_ended is True


def test_reset_clears_state_and_timing() -> None:
    vad = EnergyVAD(onset_frames=1, hangover_frames=3)
    vad.process_frame(tone())
    assert vad.is_speech_active is True
    vad.reset()
    assert vad.is_speech_active is False
    frame = vad.process_frame(tone())
    assert frame.index == 0
    assert frame.t == pytest.approx(0.0)
    assert frame.speech_started is True


def test_frame_timestamps_advance_by_samples() -> None:
    vad = EnergyVAD()
    first = vad.process_frame(SILENCE)
    second = vad.process_frame(SILENCE)
    assert first.t == 0.0
    assert second.t == pytest.approx(FRAME / SAMPLE_RATE)


def test_empty_frame_is_rejected() -> None:
    with pytest.raises(ValueError):
        EnergyVAD().process_frame([])


def test_invalid_hysteresis_is_rejected() -> None:
    with pytest.raises(ValueError):
        EnergyVAD(onset_frames=0)


def test_gate_suppresses_detection_while_she_speaks() -> None:
    gate = SelfSpeechGate(echo_tail_ms=100)
    gate.note_playback_started()
    vad = EnergyVAD(onset_frames=1, hangover_frames=2, gate=gate)
    frames = [vad.process_frame(tone()) for _ in range(5)]
    assert all(frame.suppressed for frame in frames)
    assert not any(frame.voiced for frame in frames)
    assert gate.allows() is False


def test_gate_echo_tail_expires() -> None:
    now = [100.0]
    gate = SelfSpeechGate(echo_tail_ms=250, clock=lambda: now[0])
    gate.note_playback_finished()
    assert gate.allows(100.1) is False
    assert gate.allows(100.25) is True
    assert gate.seconds_until_open(100.0) == pytest.approx(0.25)
    gate.note_playback_started()
    assert gate.seconds_until_open(200.0) == math.inf


def test_gate_requires_non_negative_tail() -> None:
    with pytest.raises(ValueError):
        SelfSpeechGate(echo_tail_ms=-1)


def test_silero_without_model_falls_back_to_energy() -> None:
    vad = SileroVAD(model_path=None, onset_frames=1)
    frame = vad.process_frame(tone())
    assert frame.backend == "energy-fallback"
    assert vad.backend == "energy-fallback"
    assert frame.voiced is True


def test_energy_vad_satisfies_detector_protocol() -> None:
    assert isinstance(EnergyVAD(), VoiceActivityDetector)
    assert isinstance(SileroVAD(model_path=None), VoiceActivityDetector)


# ---------------------------------------------------------------------------
# STT
# ---------------------------------------------------------------------------
def test_segmenter_keeps_preroll_and_emits_utterance() -> None:
    segmenter = STTSegmenter(
        sample_rate=SAMPLE_RATE, preroll_frames=3, min_utterance_ms=10, max_utterance_ms=1000
    )
    for index in range(3):
        assert segmenter.feed(vad_frame(index, index * 0.01, voiced=False), SILENCE) == []

    started = segmenter.feed(
        vad_frame(3, 0.03, voiced=True, started=True), tone()
    )
    assert started == []
    segmenter.feed(vad_frame(4, 0.04, voiced=True), tone())
    utterances = segmenter.feed(vad_frame(5, 0.05, voiced=True, ended=True), tone())

    assert len(utterances) == 1
    utterance = utterances[0]
    assert utterance.forced is False
    # 3 pre-roll + onset + 2 continuation frames
    assert len(utterance.samples) == 6 * FRAME
    assert utterance.start_s >= 0.0
    assert utterance.duration_s == pytest.approx(6 * FRAME / SAMPLE_RATE)


def test_segmenter_discards_short_noise() -> None:
    segmenter = STTSegmenter(min_utterance_ms=250, max_utterance_ms=1000)
    segmenter.feed(vad_frame(0, 0.0, voiced=True, started=True), tone())
    assert segmenter.feed(vad_frame(1, 0.01, voiced=False, ended=True), tone()) == []
    assert segmenter.active is False
    assert segmenter.flush() is None


def test_segmenter_forces_flush_on_max_length() -> None:
    segmenter = STTSegmenter(min_utterance_ms=5, max_utterance_ms=25)
    segmenter.feed(vad_frame(0, 0.0, voiced=True, started=True), tone())
    out: list[Utterance] = []
    for index in range(1, 6):
        out.extend(segmenter.feed(vad_frame(index, index * 0.01, voiced=True), tone()))
    assert out, "expected at least one forced flush"
    assert out[0].forced is True
    # 30 ms of audio is the first buffer that reaches the 25 ms threshold.
    assert len(out[0].samples) == 3 * FRAME
    assert out[0].end_s - out[0].start_s == pytest.approx(0.03)


def test_segmenter_flush_returns_pending_audio() -> None:
    segmenter = STTSegmenter(min_utterance_ms=5, max_utterance_ms=1000)
    segmenter.feed(vad_frame(0, 0.0, voiced=True, started=True), tone())
    segmenter.feed(vad_frame(1, 0.01, voiced=True), tone())
    flushed = segmenter.flush()
    assert flushed is not None
    assert flushed.forced is True
    assert len(flushed.samples) == 2 * FRAME
    assert segmenter.flush() is None


def test_mock_stt_returns_transcript_metadata() -> None:
    utterance = Utterance(samples=tuple(tone()), start_s=1.0, end_s=1.5)
    recognizer = MockSTT(text="hello there", language="ja")
    transcript = recognizer.transcribe(utterance)
    assert transcript.text == "hello there"
    assert transcript.language == "ja"
    assert transcript.confidence > 0
    assert transcript.start_s == 1.0
    assert transcript.is_final is True


def test_stt_stream_publishes_turn_events() -> None:
    bus = EventBus()
    stream = STTStream(STTSegmenter(min_utterance_ms=5), MockSTT(text="hi"), bus=bus)
    stream.feed(vad_frame(0, 0.0, voiced=True, started=True), tone())
    utterances = stream.feed(vad_frame(1, 0.01, voiced=False, ended=True), tone())

    async def run():
        for utterance in utterances:
            await stream.atranscribe(utterance)
        await bus.drain()

    asyncio.run(run())
    types = [event.type for event in bus.history]
    assert EventType.USER_SPEECH_START in types
    assert EventType.USER_SPEECH_END in types
    assert EventType.TRANSCRIPT_FINAL in types
    final = next(event for event in bus.history if event.type == EventType.TRANSCRIPT_FINAL)
    assert final.payload["text"] == "hi"


def test_faster_whisper_declares_multilingual_support() -> None:
    stt = FasterWhisperSTT("small")
    assert stt.supported_languages == ("en", "ja", "zh", "es")
    assert isinstance(stt.available, bool)


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------
def test_viseme_table_covers_every_arpabet_vowel() -> None:
    for vowel in ARPABET_VOWELS:
        assert vowel in PHONEME_TO_VISEME
        assert to_viseme(vowel) in set(Viseme)


def test_to_viseme_strips_stress_and_handles_unknown() -> None:
    assert to_viseme("AH0") is Viseme.AA
    assert to_viseme("M") is Viseme.MBP
    assert to_viseme("zzz") is Viseme.AA


def test_envelope_normalizes_a_constant_sine() -> None:
    # 400 Hz at 8 kHz is exactly 8 cycles per 20 ms frame, so every frame has
    # identical energy and the normalized envelope must be flat at 1.0.
    pcm = tuple(0.2 * math.sin(2 * math.pi * 400 * i / 8000) for i in range(8000))
    frames = synthesize_envelope(pcm, 8000, frame_ms=20)
    assert len(frames) == 50
    assert all(frame.amplitude == pytest.approx(1.0) for frame in frames)
    assert frames[0].t == 0.0
    assert frames[1].t == pytest.approx(0.02)


def test_envelope_handles_silence_and_empty_input() -> None:
    assert synthesize_envelope([], 16_000) == []
    frames = synthesize_envelope([0.0] * 320, 16_000, frame_ms=20)
    assert all(frame.amplitude == 0.0 for frame in frames)


def test_timeline_always_closes_the_mouth() -> None:
    frames = VisemeTimeline.from_phonemes(["AA", "M"], [0.06, 0.04], frame_ms=20)
    assert frames[-1].viseme is Viseme.SIL
    assert frames[-1].amplitude == 0.0
    assert frames[-1].phoneme == "SIL"
    timestamps = [frame.t for frame in frames]
    assert timestamps == sorted(timestamps)


def test_timeline_frame_count_matches_duration() -> None:
    frames = VisemeTimeline.from_phonemes(["AA"], [0.1], frame_ms=20)
    assert len(frames) == 6  # five mouth frames plus the closing silence
    assert frames[-1].t == pytest.approx(0.1)


def test_timeline_from_text_is_non_empty_and_silent_at_end() -> None:
    frames = VisemeTimeline.from_text("hello there", 1.0, frame_ms=20)
    assert len(frames) > 2
    assert frames[-1].viseme is Viseme.SIL
    assert estimate_phonemes_from_text("a b")[0][0] == "AA"


def test_streaming_output_publishes_ordered_frames() -> None:
    bus = EventBus()
    engine = MockTTSEngine(sample_rate=8000, chunk_ms=40, visemes=(("AA", 0.08),))
    output = StreamingSpeechOutput(engine, bus=bus, frame_ms=20)

    frames = asyncio.run(output.stream(_text_chunks("hello ", "again")))
    asyncio.run(bus.drain())

    assert frames
    assert [frame.t for frame in frames] == sorted(frame.t for frame in frames)
    assert any(frame.viseme is Viseme.AA for frame in frames)
    types = [event.type for event in bus.history]
    assert types[0] == EventType.TTS_SYNTHESIS_BEGIN
    assert EventType.TTS_CHUNK in types
    assert EventType.VISEME_FRAME in types
    assert types[-1] == EventType.TTS_END
    assert bus.history[-1].payload["completed"] is True
    assert bus.history[-1].payload["chunks"] == 2
    assert engine.calls == [("hello ", "en"), ("again", "en")]


def test_streaming_output_can_be_cancelled_mid_stream() -> None:
    bus = EventBus()
    engine = MockTTSEngine(chunks_per_text=4, chunk_ms=20)
    output = StreamingSpeechOutput(engine, bus=bus, frame_ms=10)
    engine.on_chunk = lambda index: output.cancel() if index == 0 else None

    frames = asyncio.run(output.stream(_text_chunks("stop me now")))
    asyncio.run(bus.drain())

    assert frames == []
    end = bus.history[-1]
    assert end.type == EventType.TTS_END
    assert end.payload["completed"] is False
    assert output.cancelled is True


def test_xtts_adapter_reports_missing_runtime() -> None:
    adapter = XTTSAdapter()
    if adapter.available:  # pragma: no cover - only when Coqui TTS is installed
        pytest.skip("Coqui TTS installed; missing-runtime path cannot be asserted")
    assert adapter.available is False

    async def consume() -> None:
        async for _chunk in adapter.synthesize("hello"):
            pass

    with pytest.raises(RuntimeError, match="Coqui TTS"):
        asyncio.run(consume())


def test_xtts_language_voice_mapping() -> None:
    adapter = XTTSAdapter()
    assert adapter.speaker_for("ja") == adapter.DEFAULT_SPEAKERS["ja"]
    assert adapter.LANGUAGE_CODES["zh"] == "zh-cn"


# ---------------------------------------------------------------------------
# Media policy
# ---------------------------------------------------------------------------
def playing_state(title: str = "Song", position: float = 42.0) -> MediaState:
    return MediaState(
        title=title,
        artist="Artist",
        app="Spotify",
        is_playing=True,
        position_s=position,
        volume=0.8,
        track_id=f"id-{title}",
    )


def test_media_denied_when_media_control_is_off() -> None:
    policy = MediaReactionPolicy(Permissions(media_control=False))
    decision = policy.decide(playing_state())
    assert decision.allowed is False
    assert decision.action == "deny"
    assert "media control" in decision.reason


def test_media_pause_requires_pause_permission_but_ducking_is_allowed() -> None:
    policy = MediaReactionPolicy(Permissions(pause_music=False))
    pause = policy.decide(playing_state(), intent="attention")
    duck = policy.decide(playing_state(), intent="speak")
    assert pause.action == "deny"
    assert duck.action == "duck"
    assert duck.token is not None


def test_media_never_pauses_during_a_user_turn() -> None:
    policy = MediaReactionPolicy(Permissions())
    decision = policy.decide(playing_state(), user_speaking=True)
    assert decision.action == "deny"
    assert "user turn" in decision.reason


def test_media_cooldown_blocks_repeat_pauses() -> None:
    now = [0.0]
    policy = MediaReactionPolicy(Permissions(), cooldown_s=30.0, clock=lambda: now[0])
    first = policy.decide(playing_state(), now=now[0])
    assert first.action == "pause"

    now[0] = 5.0
    blocked = policy.decide(playing_state(), now=now[0])
    assert blocked.action == "deny"
    assert "cooldown" in blocked.reason

    now[0] = 31.0
    allowed = policy.decide(playing_state(), now=now[0])
    assert allowed.action == "pause"


def test_media_pause_returns_a_resumable_token() -> None:
    policy = MediaReactionPolicy(Permissions(), clock=lambda: 10.0)
    state = playing_state(position=98.5)
    decision = policy.decide(state, now=10.0)
    assert decision.action == "pause"
    assert decision.token is not None
    assert decision.token.track_key == state.track_key
    assert decision.token.position_s == 98.5
    assert policy.token == decision.token

    resume = policy.decide(None, intent="resume", now=12.0)
    assert resume.action == "resume"
    assert resume.allowed is True
    assert resume.token is decision.token

    policy.note_resumed()
    assert policy.token is None
    assert policy.decide(None, intent="resume").action == "deny"


def test_media_returns_none_without_an_active_session() -> None:
    policy = MediaReactionPolicy(Permissions())
    decision = policy.decide(None, intent="attention")
    assert decision.action == "none"


def test_media_resume_requires_media_control() -> None:
    policy = MediaReactionPolicy(Permissions(media_control=False))
    assert policy.decide(None, intent="resume").action == "deny"


def test_media_rejects_unknown_intent() -> None:
    policy = MediaReactionPolicy(Permissions())
    assert policy.decide(playing_state(), intent="explode").action == "deny"


def test_null_media_controller_is_inert() -> None:
    controller = NullMediaController()

    async def run() -> None:
        assert await controller.snapshot() is None
        assert await controller.pause() is False
        assert await controller.play() is False
        assert await controller.next_track() is False
        assert await controller.previous_track() is False
        assert await controller.set_volume(0.5) is False

    assert controller.available is False
    asyncio.run(run())


@pytest.mark.skipif(sys.platform == "win32", reason="asserts the non-Windows fallback")
def test_windows_media_session_degrades_on_non_windows() -> None:
    session = WindowsMediaSession()
    assert session.available is False

    async def run() -> None:
        assert await session.snapshot() is None
        assert await session.pause() is False
        assert await session.play() is False
        assert await session.next_track() is False
        assert await session.previous_track() is False
        assert await session.set_volume(0.3) is False

    asyncio.run(run())
