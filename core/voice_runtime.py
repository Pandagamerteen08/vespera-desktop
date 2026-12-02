"""Voice runtime: PCM in, VAD + segmentation, transcripts out, speech back.

This is the glue the orchestrator uses for a hands-free turn:

1. ``feed_pcm`` accepts arbitrary-length float audio, frames it at the VAD's
   frame size, applies the self-speech gate, publishes ``USER_SPEECH_START`` /
   ``USER_SPEECH_END`` exactly once per turn and feeds the segmenter.
2. ``transcribe_pending`` decodes finished utterances on a worker thread (never
   blocking the asyncio loop) and publishes ``TRANSCRIPT_FINAL``.
3. ``speak`` streams TTS visemes to an optional sink (the avatar runtime) and
   publishes the viseme events itself.

Echo suppression is conservative: while the self-speech gate is closed, frames
are dropped before the detector sees them, so Vespera cannot interrupt herself
through the speakers.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from core.events import EventBus, EventType, make_event

if TYPE_CHECKING:  # pragma: no cover - typing only
    from voice.stt import STTSegmenter, Transcript, Utterance
    from voice.tts import StreamingSpeechOutput
    from voice.vad import SelfSpeechGate, VoiceActivityDetector

log = logging.getLogger(__name__)

DEFAULT_FRAME_SAMPLES = 512


class VoiceRuntime:
    """Frames audio, detects speech and coordinates STT/TTS."""

    def __init__(
        self,
        *,
        vad: VoiceActivityDetector,
        segmenter: STTSegmenter,
        stt: object,
        tts: object,
        bus: EventBus | None = None,
        gate: SelfSpeechGate | None = None,
        permissions: object | None = None,
        clock: Callable[[], float] = time.monotonic,
        sample_rate: int = 16_000,
        language: str = "en",
        viseme_sink: Callable[[str, float, float], None] | None = None,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        self.vad = vad
        self.segmenter = segmenter
        self.stt = stt
        self.tts = tts
        self.language = language
        self.permissions = permissions
        self.viseme_sink = viseme_sink
        self.sample_rate = sample_rate
        self._bus = bus
        self._gate = gate
        self._clock = clock
        self._frame_samples = int(getattr(vad, "frame_samples", DEFAULT_FRAME_SAMPLES))
        if self._frame_samples <= 0:
            raise ValueError("vad.frame_samples must be positive")
        self._pcm: list[float] = []
        self._pending: deque[Utterance] = deque()
        self._speech_active = False
        self._output: StreamingSpeechOutput | None = None
        self._speaking = False
        self.frames_fed = 0
        self.onsets = 0
        self.offsets = 0
        self.utterances = 0
        self.transcripts = 0
        self.suppressed = 0
        self.errors = 0
        self.speech_frames = 0
        self.cancelled = 0

    # -- input --------------------------------------------------------------
    @property
    def is_speaking(self) -> bool:
        return self._speaking

    @property
    def speech_active(self) -> bool:
        return self._speech_active

    @property
    def pending_utterances(self) -> int:
        return len(self._pending)

    def _publish_nowait(self, event_type: EventType, **payload: object) -> None:
        bus = self._bus
        if bus is None:
            return
        try:
            bus.publish_nowait(make_event(event_type, source="core.voice_runtime", payload=payload))
        except Exception:  # pragma: no cover - bus failures must not drop audio
            log.debug("failed to publish %s", event_type, exc_info=True)

    async def _publish(self, event_type: EventType, **payload: object) -> None:
        if self._bus is None:
            return
        await self._bus.publish(
            make_event(event_type, source="core.voice_runtime", payload=payload)
        )

    def feed_pcm(self, samples: Sequence[float]) -> list[Utterance]:
        """Feed arbitrary-length normalized audio; returns completed utterances."""

        self._pcm.extend(float(value) for value in samples)
        completed: list[Utterance] = []
        while len(self._pcm) >= self._frame_samples:
            frame_samples = self._pcm[: self._frame_samples]
            del self._pcm[: self._frame_samples]

            if self._gate is not None and not self._gate.allows(self._clock()):
                self.suppressed += 1
                continue

            frame = self.vad.process_frame(frame_samples)
            self.frames_fed += 1
            if frame.suppressed:
                self.suppressed += 1
                continue

            if frame.speech_started:
                self.onsets += 1
                self._speech_active = True
                self._publish_nowait(EventType.USER_SPEECH_START, t=frame.t, rms=frame.rms)
            if frame.speech_ended and self._speech_active:
                self.offsets += 1
                self._speech_active = False
                self._publish_nowait(EventType.USER_SPEECH_END, t=frame.t)

            utterances = self.segmenter.feed(frame, frame_samples)
            for utterance in utterances:
                self.utterances += 1
                self._pending.append(utterance)
                completed.append(utterance)
        return completed

    async def transcribe_pending(self) -> list[Transcript]:
        """Decode every queued utterance and publish ``TRANSCRIPT_FINAL``."""

        results: list[Transcript] = []
        while self._pending:
            utterance = self._pending.popleft()
            try:
                atranscribe = getattr(self.stt, "atranscribe", None)
                if callable(atranscribe):
                    transcript = await atranscribe(utterance, language=self.language)
                else:
                    transcript = await asyncio.to_thread(
                        self.stt.transcribe,  # type: ignore[attr-defined]
                        utterance,
                        language=self.language,
                    )
            except Exception:
                self.errors += 1
                log.exception("transcription failed")
                continue
            if transcript is None or not str(getattr(transcript, "text", "")).strip():
                continue
            self.transcripts += 1
            results.append(transcript)
            await self._publish(
                EventType.TRANSCRIPT_FINAL,
                text=transcript.text,
                language=transcript.language,
                confidence=transcript.confidence,
                start_s=transcript.start_s,
                end_s=transcript.end_s,
            )
        return results

    def flush(self) -> Utterance | None:
        """Force the segmenter to emit a partial utterance (shutdown/hotkey)."""

        utterance = self.segmenter.flush()
        if utterance is not None and utterance.samples:
            self.utterances += 1
            self._pending.append(utterance)
        return utterance

    # -- output -------------------------------------------------------------
    async def speak(self, text: str, *, language: str | None = None) -> int:
        """Synthesize ``text``, push visemes to the sink, return frame count."""

        if not str(text).strip():
            return 0
        from voice.tts import StreamingSpeechOutput

        language = language or self.language
        output = StreamingSpeechOutput(self.tts, bus=self._bus, language=language)
        self._output = output
        self._speaking = True
        if self._gate is not None:
            self._gate.note_playback_started()
        self._publish_nowait(
            EventType.TTS_SYNTHESIS_BEGIN, language=language, chars=len(text)
        )

        async def source():
            yield text

        try:
            frames = await output.stream(source())
        finally:
            self._speaking = False
            self._output = None
            if self._gate is not None:
                self._gate.note_playback_finished()
        self.speech_frames += len(frames)
        if self.viseme_sink is not None:
            for frame in frames:
                try:
                    self.viseme_sink(str(frame.viseme), frame.amplitude, frame.t)
                except Exception:  # pragma: no cover - sink must not break speech
                    self.errors += 1
                    log.debug("viseme sink failed", exc_info=True)
        return len(frames)

    def cancel(self) -> None:
        """Stop in-flight speech immediately (voice barge-in)."""

        self.cancelled += 1
        output, self._output = self._output, None
        if output is not None:
            output.cancel()
        if self._speaking:
            self._speaking = False
            if self._gate is not None:
                self._gate.note_playback_finished()

    # -- diagnostics --------------------------------------------------------
    def status(self) -> dict[str, Any]:
        return {
            "speaking": self._speaking,
            "speech_active": self._speech_active,
            "language": self.language,
            "frames_fed": self.frames_fed,
            "onsets": self.onsets,
            "offsets": self.offsets,
            "utterances": self.utterances,
            "pending": len(self._pending),
            "transcripts": self.transcripts,
            "suppressed_frames": self.suppressed,
            "speech_frames": self.speech_frames,
            "cancelled": self.cancelled,
            "errors": self.errors,
            "gate_open": self._gate.allows(self._clock()) if self._gate is not None else True,
        }
