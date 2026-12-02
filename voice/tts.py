"""Expressive TTS output with viseme/amplitude streaming for lip-sync.

The avatar needs a stream of ``(time, viseme, amplitude)`` triples at ~50 Hz to
drive mouth shapes, not a finished WAV file. This module converts either

* real phoneme timing from the TTS engine, or
* an estimated phoneme timeline derived from the text,

into :class:`VisemeFrame` values, and publishes them on the event bus as the
audio is produced. :class:`StreamingSpeechOutput` is cooperative: ``cancel()``
stops frame emission at the next chunk boundary and reports ``completed=False``
so the orchestrator can barge in without leaving a stale mouth animation.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

from core.events import EventBus, EventType, make_event

log = logging.getLogger(__name__)


class Viseme(StrEnum):
    """Compact viseme set — enough mouth shapes for convincing anime lipsync."""

    SIL = "sil"
    AA = "aa"
    E = "e"
    I = "i"  # noqa: E741 — viseme names mirror ARKit/VRM mouth shapes
    O = "o"  # noqa: E741
    U = "u"
    MBP = "mbp"
    FV = "fv"
    TH = "th"
    L = "l"
    WQ = "wq"
    RR = "rr"
    SS = "ss"
    DD = "dd"
    KK = "kk"
    CH = "ch"
    NG = "ng"


#: ARPAbet → viseme. Consonants are grouped by visible mouth shape.
PHONEME_TO_VISEME: dict[str, Viseme] = {
    # Vowels / diphthongs
    "AA": Viseme.AA,
    "AE": Viseme.AA,
    "AH": Viseme.AA,
    "AO": Viseme.O,
    "AW": Viseme.AA,
    "AY": Viseme.AA,
    "EH": Viseme.E,
    "ER": Viseme.RR,
    "EY": Viseme.E,
    "IH": Viseme.I,
    "IY": Viseme.I,
    "OW": Viseme.O,
    "OY": Viseme.O,
    "UH": Viseme.U,
    "UW": Viseme.U,
    # Bilabials
    "B": Viseme.MBP,
    "P": Viseme.MBP,
    "M": Viseme.MBP,
    # Labiodentals
    "F": Viseme.FV,
    "V": Viseme.FV,
    # Dentals
    "TH": Viseme.TH,
    "DH": Viseme.TH,
    # Approximants
    "L": Viseme.L,
    "R": Viseme.RR,
    "W": Viseme.WQ,
    "Y": Viseme.I,
    # Sibilants / fricatives
    "S": Viseme.SS,
    "Z": Viseme.SS,
    "SH": Viseme.CH,
    "ZH": Viseme.CH,
    "HH": Viseme.AA,
    # Stops / affricates
    "T": Viseme.DD,
    "D": Viseme.DD,
    "K": Viseme.KK,
    "G": Viseme.KK,
    "CH": Viseme.CH,
    "JH": Viseme.CH,
    # Nasals
    "N": Viseme.NG,
    "NG": Viseme.NG,
    # Silence
    "SIL": Viseme.SIL,
    "": Viseme.SIL,
}

ARPABET_VOWELS: tuple[str, ...] = (
    "AA",
    "AE",
    "AH",
    "AO",
    "AW",
    "AY",
    "EH",
    "ER",
    "EY",
    "IH",
    "IY",
    "OW",
    "OY",
    "UH",
    "UW",
)

_CHAR_TO_PHONEME: dict[str, str] = {
    "a": "AA",
    "e": "EH",
    "i": "IH",
    "o": "OW",
    "u": "UW",
    "y": "IY",
    "b": "B",
    "p": "P",
    "m": "M",
    "f": "F",
    "v": "V",
    "l": "L",
    "w": "W",
    "r": "R",
    "s": "S",
    "z": "Z",
    "t": "T",
    "d": "D",
    "k": "K",
    "g": "G",
    "c": "K",
    "q": "K",
    "x": "K",
    "j": "JH",
    "n": "N",
    "h": "HH",
}


def to_viseme(phoneme: str) -> Viseme:
    """Map one phoneme (any case, optional stress digits) to a viseme."""

    key = "".join(ch for ch in str(phoneme).upper() if ch.isalpha())
    if not key:
        return Viseme.SIL
    if key in PHONEME_TO_VISEME:
        return PHONEME_TO_VISEME[key]
    # "AH0" style stress markers are stripped above; unknown sounds fall back
    # to a neutral open mouth rather than freezing the face.
    return Viseme.AA


@dataclass(frozen=True, slots=True)
class VisemeFrame:
    """One animation sample destined for the avatar blendshape controller."""

    t: float
    viseme: Viseme
    amplitude: float
    phoneme: str = ""

    @property
    def mouth_open(self) -> float:
        """Normalized jaw opening used by VRM ``A``/``I``/``U``/``E``/``O``."""

        if self.viseme in (Viseme.SIL,):
            return 0.0
        return max(0.0, min(1.0, self.amplitude))


@dataclass(frozen=True, slots=True)
class RmsFrame:
    """Amplitude envelope sample."""

    t: float
    amplitude: float
    rms: float = 0.0


@dataclass(frozen=True, slots=True)
class SynthesisChunk:
    """A block of synthesized audio plus optional real phoneme timing."""

    pcm: tuple[float, ...]
    sample_rate: int
    visemes: tuple[tuple[str, float], ...] = ()
    text: str = ""

    @property
    def duration_s(self) -> float:
        if self.sample_rate <= 0:
            return 0.0
        return len(self.pcm) / self.sample_rate


def synthesize_envelope(
    pcm: Sequence[float], sample_rate: int, frame_ms: int = 20
) -> list[RmsFrame]:
    """Per-frame RMS amplitude, normalized to the loudest frame (0..1)."""

    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    if frame_ms <= 0:
        raise ValueError("frame_ms must be positive")
    if not pcm:
        return []

    frame_len = max(1, int(sample_rate * frame_ms / 1000))
    raw: list[tuple[float, float]] = []
    for offset in range(0, len(pcm), frame_len):
        block = pcm[offset : offset + frame_len]
        if not block:
            continue
        total = 0.0
        for value in block:
            total += float(value) * float(value)
        rms = math.sqrt(total / len(block))
        raw.append((offset / sample_rate, rms))

    peak = max(rms for _t, rms in raw) if raw else 0.0
    if peak <= 1e-12:
        return [RmsFrame(t=t, amplitude=0.0, rms=0.0) for t, _ in raw]
    return [RmsFrame(t=t, amplitude=min(1.0, rms / peak), rms=rms) for t, rms in raw]


def estimate_phonemes_from_text(text: str) -> list[tuple[str, int]]:
    """Rough grapheme→phoneme timeline for engines without forced alignment.

    Returns ``(arpabet_phoneme, weight)`` pairs; weights are character counts so
    a long vowel holds the mouth shape longer than a stop consonant.
    """

    out: list[tuple[str, int]] = []
    for char in text.lower():
        if not char.isalpha():
            if char in ".,!?;:—-" and out:
                out.append(("SIL", 2))
            continue
        phoneme = _CHAR_TO_PHONEME.get(char, "AH")
        if out and out[-1][0] == phoneme:
            previous, weight = out[-1]
            out[-1] = (previous, weight + 1)
        else:
            out.append((phoneme, 1))
    return out


class VisemeTimeline:
    """Helpers that turn phoneme timings into evenly spaced animation frames."""

    @staticmethod
    def from_phonemes(
        phonemes: Sequence[str],
        durations_s: Sequence[float],
        *,
        frame_ms: int = 20,
        start_s: float = 0.0,
        amplitude: float = 0.7,
    ) -> list[VisemeFrame]:
        if len(phonemes) != len(durations_s):
            raise ValueError("phonemes and durations_s must have equal length")
        frame_dur = frame_ms / 1000.0
        frames: list[VisemeFrame] = []
        t = start_s
        for phoneme, duration in zip(phonemes, durations_s, strict=True):
            if duration <= 0:
                continue
            viseme = to_viseme(phoneme)
            count = max(1, round(duration / frame_dur))
            for _ in range(count):
                frames.append(
                    VisemeFrame(t=t, viseme=viseme, amplitude=amplitude, phoneme=phoneme)
                )
                t += frame_dur
        frames.append(VisemeFrame(t=t, viseme=Viseme.SIL, amplitude=0.0, phoneme="SIL"))
        return frames

    @staticmethod
    def from_text(
        text: str,
        duration_s: float,
        *,
        frame_ms: int = 20,
        start_s: float = 0.0,
        amplitude: float = 0.7,
    ) -> list[VisemeFrame]:
        if duration_s <= 0:
            return [VisemeFrame(t=start_s, viseme=Viseme.SIL, amplitude=0.0, phoneme="SIL")]
        pairs = estimate_phonemes_from_text(text)
        if not pairs:
            return [VisemeFrame(t=start_s, viseme=Viseme.SIL, amplitude=0.0, phoneme="SIL")]
        total_weight = sum(weight for _p, weight in pairs)
        durations = [duration_s * weight / total_weight for _p, weight in pairs]
        return VisemeTimeline.from_phonemes(
            [p for p, _w in pairs],
            durations,
            frame_ms=frame_ms,
            start_s=start_s,
            amplitude=amplitude,
        )


@runtime_checkable
class TTSEngine(Protocol):
    """A local speech synthesizer streaming audio chunks."""

    @property
    def available(self) -> bool: ...

    def synthesize(
        self, text: str, *, language: str = "en", voice: str | None = None
    ) -> AsyncIterator[SynthesisChunk]: ...


class XTTSAdapter:
    """Coqui XTTS-v2 adapter with per-language voices.

    XTTS runs fully locally once the model is present. Loading is lazy and the
    heavy synthesis call is pushed to a worker thread so the voice loop and the
    avatar keep running while a sentence is rendered.
    """

    LANGUAGE_CODES: dict[str, str] = {
        "en": "en",
        "ja": "ja",
        "zh": "zh-cn",
        "es": "es",
    }

    #: Named speakers available inside the multilingual XTTS-v2 checkpoint.
    DEFAULT_SPEAKERS: dict[str, str] = {
        "en": "Ana Florence",
        "ja": "Ana Florence",
        "zh": "Ana Florence",
        "es": "Ana Florence",
    }

    def __init__(
        self,
        model_path: str | None = None,
        *,
        sample_rate: int = 24_000,
        speakers: dict[str, str] | None = None,
        use_gpu: bool = True,
    ) -> None:
        self._model_path = model_path
        self.sample_rate = sample_rate
        self._speakers = {**self.DEFAULT_SPEAKERS, **(speakers or {})}
        self._use_gpu = use_gpu
        self._tts: object | None = None
        self._import_checked = False
        self._module_available = False

    @property
    def available(self) -> bool:
        if not self._import_checked:
            self._import_checked = True
            try:
                import TTS  # noqa: F401
            except ImportError:
                self._module_available = False
            else:
                self._module_available = True
        return self._module_available

    def speaker_for(self, language: str) -> str:
        return self._speakers.get(language, self._speakers["en"])

    def _load(self) -> object:
        if self._tts is not None:
            return self._tts
        if not self.available:
            raise RuntimeError(
                "Coqui TTS is not installed. Run: pip install 'vespera[tts]' and fetch "
                "the XTTS-v2 checkpoint during installation."
            )
        from TTS.api import TTS as CoquiTTS  # pragma: no cover - optional dependency

        self._tts = CoquiTTS(  # pragma: no cover
            model_name="tts_models/multilingual/multi-dataset/xtts_v2",
            model_path=self._model_path,
            gpu=self._use_gpu,
            progress_bar=False,
        )
        return self._tts

    def _render(self, text: str, language: str, voice: str | None) -> SynthesisChunk:
        engine = self._load()  # pragma: no cover - optional dependency
        code = self.LANGUAGE_CODES.get(language, "en")
        speaker = voice or self.speaker_for(language)
        pcm = engine.tts(  # type: ignore[attr-defined]  # pragma: no cover
            text=text,
            language=code,
            speaker=speaker,
            split_sentences=False,
        )
        samples = tuple(float(value) for value in pcm)
        # XTTS exposes no phoneme alignment, so the streaming layer derives the
        # viseme timeline from the rendered duration (see StreamingSpeechOutput).
        return SynthesisChunk(pcm=samples, sample_rate=self.sample_rate, text=text)

    async def synthesize(
        self, text: str, *, language: str = "en", voice: str | None = None
    ) -> AsyncIterator[SynthesisChunk]:
        if not text.strip():
            return
        chunk = await asyncio.to_thread(self._render, text, language, voice)
        if chunk.pcm:
            yield chunk


class MockTTSEngine:
    """Deterministic engine that renders a soft tone for each request."""

    def __init__(
        self,
        *,
        sample_rate: int = 16_000,
        chunks_per_text: int = 1,
        chunk_ms: int = 120,
        visemes: tuple[tuple[str, float], ...] = (("AA", 0.06), ("M", 0.06)),
        on_chunk: Callable[[int], None] | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.chunks_per_text = max(1, chunks_per_text)
        self.chunk_ms = chunk_ms
        self.visemes = visemes
        self.on_chunk = on_chunk
        self.calls: list[tuple[str, str]] = []

    @property
    def available(self) -> bool:
        return True

    async def synthesize(
        self, text: str, *, language: str = "en", voice: str | None = None
    ) -> AsyncIterator[SynthesisChunk]:
        self.calls.append((text, language))
        count = int(self.sample_rate * self.chunk_ms / 1000)
        samples = tuple(
            math.sin(2 * math.pi * 220 * index / self.sample_rate) * 0.3 for index in range(count)
        )
        for index in range(self.chunks_per_text):
            if self.on_chunk is not None:
                self.on_chunk(index)
            yield SynthesisChunk(
                pcm=samples,
                sample_rate=self.sample_rate,
                visemes=self.visemes,
                text=text,
            )


class StreamingSpeechOutput:
    """Turn a stream of text chunks into ordered viseme frames.

    The orchestrator appends LLM tokens to an async queue; this class consumes
    them, synthesizes sentence fragments and publishes ``VISEME_FRAME`` events.
    ``cancel()`` is checked between frames and chunks, which is what makes
    voice barge-in feel instantaneous.
    """

    def __init__(
        self,
        engine: TTSEngine,
        *,
        bus: EventBus | None = None,
        frame_ms: int = 20,
        language: str = "en",
        voice: str | None = None,
        source: str = "voice.tts",
    ) -> None:
        if frame_ms <= 0:
            raise ValueError("frame_ms must be positive")
        self._engine = engine
        self._bus = bus
        self._frame_ms = frame_ms
        self._language = language
        self._voice = voice
        self._source = source
        self._cancelled = False
        self._t_cursor = 0.0

    @property
    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def language(self) -> str:
        return self._language

    def set_language(self, language: str) -> None:
        self._language = language

    def cancel(self) -> None:
        self._cancelled = True

    def reset(self) -> None:
        self._cancelled = False
        self._t_cursor = 0.0

    async def _emit(self, event_type: EventType, **payload: object) -> None:
        if self._bus is None:
            return
        await self._bus.publish(
            make_event(event_type, source=self._source, payload=payload)
        )

    def _frames_for_chunk(self, chunk: SynthesisChunk) -> list[VisemeFrame]:
        frame_dur = self._frame_ms / 1000.0
        if chunk.visemes:
            frames = VisemeTimeline.from_phonemes(
                [phoneme for phoneme, _duration in chunk.visemes],
                [duration for _phoneme, duration in chunk.visemes],
                frame_ms=self._frame_ms,
                start_s=self._t_cursor,
            )
        else:
            envelope = synthesize_envelope(chunk.pcm, chunk.sample_rate, self._frame_ms)
            frames = [
                VisemeFrame(
                    t=self._t_cursor + sample.t,
                    viseme=Viseme.AA if sample.amplitude > 0.05 else Viseme.SIL,
                    amplitude=sample.amplitude,
                    phoneme="AA" if sample.amplitude > 0.05 else "SIL",
                )
                for sample in envelope
            ]
            if not frames:
                frames = [
                    VisemeFrame(
                        t=self._t_cursor,
                        viseme=Viseme.SIL,
                        amplitude=0.0,
                        phoneme="SIL",
                    )
                ]
        duration = chunk.duration_s or frame_dur * len(frames)
        # Advance past whichever is longer: the rendered audio or the viseme
        # timeline (engines may report slightly different phoneme durations), so
        # timestamps stay strictly monotonic across chunk boundaries.
        self._t_cursor = max(self._t_cursor + duration, frames[-1].t + frame_dur)
        return frames

    async def stream(self, text_chunks: AsyncIterator[str]) -> list[VisemeFrame]:
        """Consume text, emit frames, and always publish a final ``TTS_END``."""

        self._cancelled = False
        self._t_cursor = 0.0
        frames_out: list[VisemeFrame] = []
        chunk_index = 0
        completed = True
        await self._emit(
            EventType.TTS_SYNTHESIS_BEGIN,
            language=self._language,
            frame_ms=self._frame_ms,
        )
        try:
            async for text in text_chunks:
                if self._cancelled:
                    completed = False
                    break
                if not text.strip():
                    continue
                async for chunk in self._engine.synthesize(
                    text, language=self._language, voice=self._voice
                ):
                    if self._cancelled:
                        completed = False
                        break
                    frames = self._frames_for_chunk(chunk)
                    await self._emit(
                        EventType.TTS_CHUNK,
                        index=chunk_index,
                        sample_rate=chunk.sample_rate,
                        duration_s=chunk.duration_s,
                        text=chunk.text,
                    )
                    for frame in frames:
                        if self._cancelled:
                            completed = False
                            break
                        frames_out.append(frame)
                        await self._emit(
                            EventType.VISEME_FRAME,
                            t=frame.t,
                            viseme=str(frame.viseme),
                            amplitude=frame.amplitude,
                            phoneme=frame.phoneme,
                        )
                    chunk_index += 1
                    if self._cancelled:
                        completed = False
                        break
                if self._cancelled:
                    completed = False
                    break
        except Exception as exc:
            log.exception("speech synthesis failed")
            completed = False
            await self._emit(
                EventType.TTS_END,
                completed=False,
                chunks=chunk_index,
                frames=len(frames_out),
                language=self._language,
                error=str(exc),
            )
            return frames_out

        await self._emit(
            EventType.TTS_END,
            completed=completed,
            chunks=chunk_index,
            frames=len(frames_out),
            language=self._language,
        )
        return frames_out


def frames_to_bus_payload(frames: Iterable[VisemeFrame]) -> list[dict[str, object]]:
    """Serialize frames for the WebSocket bridge to the 3D overlay host."""

    return [
        {"t": frame.t, "viseme": str(frame.viseme), "amplitude": frame.amplitude}
        for frame in frames
    ]
