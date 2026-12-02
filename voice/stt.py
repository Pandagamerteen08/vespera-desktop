"""Speech-to-text: utterance segmentation and local Faster-Whisper decoding.

The pipeline is split so each stage is testable without a GPU:

``STTSegmenter``
    Pure logic. Turns VAD frame transitions into :class:`Utterance` objects,
    keeping a pre-roll buffer so the first phoneme is never clipped and forcing
    a flush on long monologues so latency stays bounded.

``FasterWhisperSTT``
    Lazy adapter around ``faster-whisper``. It prefers CUDA with INT8/FP16 and
    automatically retries on CPU when CUDA is unavailable or the driver is too
    old. Nothing is imported until the first transcription request.

``MockSTT``
    Deterministic engine for tests and for the audio-device-less CI runner.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from core.events import EventBus, EventType, make_event
from voice.vad import VadFrame

log = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE = 16_000

SUPPORTED_LANGUAGES: tuple[str, ...] = ("en", "ja", "zh", "es")


@dataclass(frozen=True, slots=True)
class Transcript:
    """A decoded user utterance."""

    text: str
    language: str = "en"
    confidence: float = 0.0
    start_s: float = 0.0
    end_s: float = 0.0
    is_final: bool = True

    @property
    def duration_s(self) -> float:
        return max(0.0, self.end_s - self.start_s)


@dataclass(frozen=True, slots=True)
class Utterance:
    """A finished chunk of speech handed to a recognizer."""

    samples: tuple[float, ...]
    sample_rate: int = DEFAULT_SAMPLE_RATE
    start_s: float = 0.0
    end_s: float = 0.0
    forced: bool = False
    """True when the segmenter flushed on length rather than on silence."""

    @property
    def duration_s(self) -> float:
        if self.sample_rate <= 0:
            return 0.0
        return len(self.samples) / self.sample_rate


class STTSegmenter:
    """Convert VAD frames into utterances.

    Parameters
    ----------
    preroll_frames:
        Frames of history kept before speech onset (6 frames == 96 ms).
    min_utterance_ms:
        Shorter bursts (coughs, mouse clicks, single consonant) are discarded.
    max_utterance_ms:
        Longest utterance before a forced flush, so the LLM starts answering
        while the user is still talking.
    """

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        preroll_frames: int = 6,
        min_utterance_ms: float = 280.0,
        max_utterance_ms: float = 15_000.0,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if preroll_frames < 0:
            raise ValueError("preroll_frames must be >= 0")
        if min_utterance_ms < 0 or max_utterance_ms <= min_utterance_ms:
            raise ValueError("require 0 <= min_utterance_ms < max_utterance_ms")
        self.sample_rate = sample_rate
        self._preroll: deque[tuple[float, ...]] = deque(maxlen=max(1, preroll_frames))
        self._preroll_enabled = preroll_frames > 0
        self._buffer: list[float] = []
        self._active = False
        self._start_s = 0.0
        self._last_end_s = 0.0
        self.min_utterance_ms = min_utterance_ms
        self.max_utterance_ms = max_utterance_ms

    @property
    def active(self) -> bool:
        return self._active

    def feed(self, frame: VadFrame, samples: Sequence[float]) -> list[Utterance]:
        frame_samples = tuple(float(value) for value in samples)
        frame_s = len(frame_samples) / self.sample_rate
        out: list[Utterance] = []

        if not self._active:
            if not frame.speech_started:
                if self._preroll_enabled:
                    self._preroll.append(frame_samples)
                return out
            self._active = True
            prelude = [value for block in self._preroll for value in block]
            prelude_s = len(prelude) / self.sample_rate
            self._preroll.clear()
            self._buffer = prelude + list(frame_samples)
            self._start_s = max(0.0, frame.t - prelude_s)
            self._last_end_s = frame.t + frame_s
        else:
            self._buffer.extend(frame_samples)
            self._last_end_s = frame.t + frame_s

        duration_ms = (len(self._buffer) / self.sample_rate) * 1000.0
        should_end = frame.speech_ended
        forced = False
        if not should_end and duration_ms >= self.max_utterance_ms:
            should_end = True
            forced = True

        if should_end:
            if duration_ms >= self.min_utterance_ms or forced:
                out.append(
                    Utterance(
                        samples=tuple(self._buffer),
                        sample_rate=self.sample_rate,
                        start_s=self._start_s,
                        end_s=self._start_s + duration_ms / 1000.0,
                        forced=forced,
                    )
                )
            # A forced flush while the user keeps talking starts a fresh chunk.
            if forced and frame.voiced:
                self._buffer = []
                self._active = True
                self._start_s = self._last_end_s
            else:
                self._buffer = []
                self._active = False
                self._preroll.clear()
        return out

    def flush(self) -> Utterance | None:
        """Emit whatever is buffered (used on stream shutdown)."""

        if not self._buffer:
            return None
        duration_s = len(self._buffer) / self.sample_rate
        utterance = Utterance(
            samples=tuple(self._buffer),
            sample_rate=self.sample_rate,
            start_s=self._start_s,
            end_s=self._start_s + duration_s,
            forced=True,
        )
        self._buffer = []
        self._active = False
        self._preroll.clear()
        return utterance

    def reset(self) -> None:
        self._buffer = []
        self._active = False
        self._preroll.clear()


@runtime_checkable
class SpeechRecognizer(Protocol):
    """A local recognizer that turns one utterance into a transcript."""

    @property
    def available(self) -> bool: ...

    def transcribe(self, utterance: Utterance, *, language: str | None = None) -> Transcript: ...


class MockSTT:
    """Deterministic recognizer used by tests and by --offline diagnostics."""

    def __init__(
        self,
        *,
        text: str | None = None,
        language: str = "en",
        confidence: float = 0.92,
    ) -> None:
        self._text = text
        self.language = language
        self.confidence = confidence
        self.calls: list[Utterance] = []

    @property
    def available(self) -> bool:
        return True

    def transcribe(self, utterance: Utterance, *, language: str | None = None) -> Transcript:
        self.calls.append(utterance)
        text = self._text
        if text is None:
            text = f"utterance {len(utterance.samples)} samples"
        return Transcript(
            text=text,
            language=language or self.language,
            confidence=self.confidence,
            start_s=utterance.start_s,
            end_s=utterance.end_s,
        )


class FasterWhisperSTT:
    """Local Faster-Whisper adapter (CUDA preferred, CPU fallback).

    Model weights are never downloaded here: the installer places them under
    ``C:\\Vespera\\models\\stt`` and this adapter loads them by path. If CUDA
    initialisation fails (driver mismatch, VRAM briefly held by the VLM burst)
    it transparently retries on CPU with INT8 so the conversation continues.
    """

    def __init__(
        self,
        model_size_or_path: str = "small",
        *,
        device: str = "cuda",
        compute_type: str = "int8_float16",
        cpu_compute_type: str = "int8",
        download_root: str | None = None,
        cpu_fallback: bool = True,
        beam_size: int = 1,
    ) -> None:
        self._model_ref = model_size_or_path
        self._device = device
        self._compute_type = compute_type
        self._cpu_compute_type = cpu_compute_type
        self._download_root = download_root
        self._cpu_fallback = cpu_fallback
        self._beam_size = beam_size
        self._model: object | None = None
        self._loaded_device: str | None = None
        self._import_checked = False
        self._module_available = False

    @property
    def available(self) -> bool:
        """Whether the runtime import succeeds. Never loads weights."""

        if not self._import_checked:
            self._import_checked = True
            try:
                import faster_whisper  # noqa: F401
            except ImportError:
                self._module_available = False
            else:
                self._module_available = True
        return self._module_available

    @property
    def loaded_device(self) -> str | None:
        return self._loaded_device

    @property
    def supported_languages(self) -> tuple[str, ...]:
        return SUPPORTED_LANGUAGES

    def _ensure_model(self) -> object:
        if self._model is not None:
            return self._model
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:  # pragma: no cover - dependency is optional
            raise RuntimeError(
                "faster-whisper is not installed. Run: pip install 'vespera[stt]' "
                "and let the installer fetch the model."
            ) from exc

        try:
            self._model = WhisperModel(
                self._model_ref,
                device=self._device,
                compute_type=self._compute_type,
                download_root=self._download_root,
            )
            self._loaded_device = self._device
        except Exception as exc:  # pragma: no cover - depends on host GPU
            if not self._cpu_fallback or self._device == "cpu":
                raise
            log.warning("CUDA STT init failed (%s); falling back to CPU", exc)
            self._model = WhisperModel(
                self._model_ref,
                device="cpu",
                compute_type=self._cpu_compute_type,
                download_root=self._download_root,
            )
            self._loaded_device = "cpu"
        return self._model

    def transcribe(self, utterance: Utterance, *, language: str | None = None) -> Transcript:
        model = self._ensure_model()
        try:  # pragma: no cover - requires faster-whisper + model weights
            import numpy as np
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("numpy is required for STT audio transfer") from exc

        audio = np.asarray(utterance.samples, dtype=np.float32)
        lang = language if language in SUPPORTED_LANGUAGES else None
        segments, info = model.transcribe(  # type: ignore[attr-defined]
            audio,
            language=lang,
            beam_size=self._beam_size,
            vad_filter=False,
            condition_on_previous_text=False,
            word_timestamps=False,
        )
        text = "".join(getattr(segment, "text", "") for segment in segments).strip()
        confidence = float(getattr(info, "language_probability", 0.0) or 0.0)
        detected = str(getattr(info, "language", lang or "en"))
        return Transcript(
            text=text,
            language=detected,
            confidence=confidence,
            start_s=utterance.start_s,
            end_s=utterance.end_s,
        )

    async def atranscribe(
        self, utterance: Utterance, *, language: str | None = None
    ) -> Transcript:
        """Thread-offloaded transcription so the asyncio loop stays responsive."""

        return await asyncio.to_thread(self.transcribe, utterance, language=language)


class STTStream:
    """Glue between VAD frames, the segmenter, a recognizer and the event bus."""

    def __init__(
        self,
        segmenter: STTSegmenter,
        recognizer: SpeechRecognizer,
        *,
        bus: EventBus | None = None,
        language: str | None = None,
        source: str = "voice.stt",
    ) -> None:
        self._segmenter = segmenter
        self._recognizer = recognizer
        self._bus = bus
        self._language = language
        self._source = source
        self._speaking = False

    @property
    def segmenter(self) -> STTSegmenter:
        return self._segmenter

    def _publish(self, event_type: EventType, **payload: object) -> None:
        if self._bus is None:
            return
        self._bus.publish_nowait(make_event(event_type, source=self._source, payload=payload))

    def feed(self, frame: VadFrame, samples: Sequence[float]) -> list[Utterance]:
        if frame.speech_started and not self._speaking:
            self._speaking = True
            self._publish(EventType.USER_SPEECH_START, t=frame.t)
        if frame.speech_ended and self._speaking:
            self._speaking = False
            self._publish(EventType.USER_SPEECH_END, t=frame.t)
        return self._segmenter.feed(frame, samples)

    async def atranscribe(self, utterance: Utterance) -> Transcript | None:
        try:
            if isinstance(self._recognizer, FasterWhisperSTT):
                transcript = await self._recognizer.atranscribe(
                    utterance, language=self._language
                )
            else:
                transcript = await asyncio.to_thread(
                    self._recognizer.transcribe, utterance, language=self._language
                )
        except Exception:
            log.exception("transcription failed")
            return None
        self._publish(
            EventType.TRANSCRIPT_FINAL,
            text=transcript.text,
            language=transcript.language,
            confidence=transcript.confidence,
            start_s=transcript.start_s,
            end_s=transcript.end_s,
        )
        return transcript

    async def process(
        self, frame: VadFrame, samples: Sequence[float]
    ) -> list[Transcript]:
        transcripts: list[Transcript] = []
        for utterance in self.feed(frame, samples):
            transcript = await self.atranscribe(utterance)
            if transcript is not None and transcript.text:
                transcripts.append(transcript)
        return transcripts
