"""Voice activity detection and self-speech (echo) gating.

Two detectors share one hysteresis state machine:

``EnergyVAD``
    Dependency-free RMS detector. It is the always-available fallback and the
    detector used by unit tests, so the responsiveness of the voice loop is
    testable without a model file or an audio device.

``SileroVAD``
    Wraps the Silero v5 ONNX model through ``onnxruntime``. If the model, the
    runtime, or both are missing it degrades to ``EnergyVAD`` instead of failing
    Vespera's startup. The active backend is reported on every frame so the
    diagnostics overlay can show why detection feels a certain way.

Timing model
------------
Audio arrives in fixed frames (512 samples == 32 ms at 16 kHz). Hysteresis is
measured in frames:

* ``onset_frames`` consecutive loud frames are required before speech starts,
  which rejects keyboard clatter and single-buffer glitches.
* ``hangover_frames`` of silence are required before speech ends, so natural
  pauses inside a sentence do not split a turn.

Clocks are injectable everywhere so the echo gate and tests never depend on
wall-clock sleeping.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, runtime_checkable

log = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE = 16_000
DEFAULT_FRAME_SAMPLES = 512
"""32 ms at 16 kHz — the frame size Silero v5 expects."""


@dataclass(frozen=True, slots=True)
class VadFrame:
    """Per-frame detection result.

    ``voiced`` is the *hysteresis-smoothed* state (what the rest of the system
    should follow). ``speech_started`` / ``speech_ended`` mark transitions and
    are emitted on exactly one frame each.
    """

    index: int
    t: float
    rms: float
    voiced: bool
    speech_started: bool = False
    speech_ended: bool = False
    suppressed: bool = False
    backend: str = "energy"

    @property
    def is_silence(self) -> bool:
        return not self.voiced


@runtime_checkable
class VoiceActivityDetector(Protocol):
    """Minimal contract every detector must satisfy."""

    def process_frame(self, samples: Sequence[float]) -> VadFrame: ...

    def reset(self) -> None: ...


@dataclass(slots=True)
class _Hysteresis:
    """Frame-count state machine shared by every detector backend."""

    onset_frames: int = 3
    hangover_frames: int = 15
    voiced: bool = False
    _run: int = 0
    _silence: int = 0

    def __post_init__(self) -> None:
        if self.onset_frames < 1:
            raise ValueError("onset_frames must be >= 1")
        if self.hangover_frames < 0:
            raise ValueError("hangover_frames must be >= 0")

    def update(self, loud: bool) -> tuple[bool, bool, bool]:
        """Return ``(voiced, started, ended)`` for this frame."""

        started = False
        ended = False
        if not self.voiced:
            if loud:
                self._run += 1
                if self._run >= self.onset_frames:
                    self.voiced = True
                    started = True
                    self._run = 0
                    self._silence = 0
            else:
                self._run = 0
        elif loud:
            self._silence = 0
        else:
            self._silence += 1
            if self._silence >= max(1, self.hangover_frames):
                self.voiced = False
                ended = True
                self._silence = 0
        return self.voiced, started, ended

    def reset(self) -> None:
        self.voiced = False
        self._run = 0
        self._silence = 0


def frame_rms(samples: Sequence[float]) -> float:
    """Root-mean-square of a normalized float frame (0.0 == silence)."""

    if not samples:
        return 0.0
    total = 0.0
    for value in samples:
        total += float(value) * float(value)
    return math.sqrt(total / len(samples))


class SelfSpeechGate:
    """Blocks detection while Vespera's own voice is playing.

    The preferred barge-in path uses WASAPI loopback echo cancellation; this
    gate is the conservative fallback for machines where AEC is unavailable.
    While the gate is closed the detector reports ``suppressed=True`` and never
    starts a new user turn from speaker bleed.
    """

    def __init__(
        self,
        *,
        echo_tail_ms: float = 350.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if echo_tail_ms < 0:
            raise ValueError("echo_tail_ms must be >= 0")
        self._echo_tail_s = echo_tail_ms / 1000.0
        self._clock = clock
        self._speaking = False
        self._resume_at = 0.0

    @property
    def echo_tail_ms(self) -> float:
        return self._echo_tail_s * 1000.0

    @property
    def speaking(self) -> bool:
        return self._speaking

    def note_playback_started(self, now: float | None = None) -> None:
        self._speaking = True
        self._resume_at = 0.0

    def note_playback_finished(self, now: float | None = None) -> None:
        moment = self._clock() if now is None else now
        self._speaking = False
        self._resume_at = moment + self._echo_tail_s

    def allows(self, now: float | None = None) -> bool:
        """True when user speech may be accepted right now."""

        if self._speaking:
            return False
        moment = self._clock() if now is None else now
        return moment >= self._resume_at

    def seconds_until_open(self, now: float | None = None) -> float:
        if self._speaking:
            return math.inf
        moment = self._clock() if now is None else now
        return max(0.0, self._resume_at - moment)


class EnergyVAD:
    """RMS-threshold detector with onset/hangover hysteresis."""

    def __init__(
        self,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        frame_samples: int = DEFAULT_FRAME_SAMPLES,
        threshold: float = 0.0125,
        onset_frames: int = 3,
        hangover_frames: int = 15,
        gate: SelfSpeechGate | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if sample_rate <= 0:
            raise ValueError("sample_rate must be positive")
        if frame_samples <= 0:
            raise ValueError("frame_samples must be positive")
        if threshold <= 0:
            raise ValueError("threshold must be positive")
        self.sample_rate = sample_rate
        self.frame_samples = frame_samples
        self.threshold = threshold
        self._gate = gate
        self._clock = clock
        self._state = _Hysteresis(onset_frames=onset_frames, hangover_frames=hangover_frames)
        self._index = 0
        self._samples_seen = 0

    @property
    def frame_duration_s(self) -> float:
        return self.frame_samples / self.sample_rate

    @property
    def is_speech_active(self) -> bool:
        return self._state.voiced

    def process_frame(self, samples: Sequence[float]) -> VadFrame:
        if not samples:
            raise ValueError("samples must be a non-empty frame")

        now = self._clock()
        suppressed = self._gate is not None and not self._gate.allows(now)
        rms = frame_rms(samples)
        loud = rms >= self.threshold and not suppressed
        voiced, started, ended = self._state.update(loud)

        frame = VadFrame(
            index=self._index,
            t=self._samples_seen / self.sample_rate,
            rms=rms,
            voiced=voiced,
            speech_started=started,
            speech_ended=ended,
            suppressed=suppressed,
            backend="energy",
        )
        self._index += 1
        self._samples_seen += len(samples)
        return frame

    def process_frames(self, frames: Iterable[Sequence[float]]) -> Iterator[VadFrame]:
        for frame in frames:
            yield self.process_frame(frame)

    def reset(self) -> None:
        self._state.reset()
        self._index = 0
        self._samples_seen = 0


@dataclass(slots=True)
class _SileroState:
    session: object | None = None
    attempted: bool = False
    state: object | None = field(default=None, repr=False)


class SileroVAD:
    """Silero v5 ONNX detector with a graceful energy fallback.

    The ONNX session is created on first use (never at import time) so the
    installer can start the UI before models finish verifying their digests.
    """

    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        threshold: float = 0.5,
        onset_frames: int = 3,
        hangover_frames: int = 15,
        gate: SelfSpeechGate | None = None,
        clock: Callable[[], float] = time.monotonic,
        fallback: EnergyVAD | None = None,
    ) -> None:
        if sample_rate != DEFAULT_SAMPLE_RATE:
            raise ValueError("Silero v5 requires sample_rate=16000")
        if not 0.0 < threshold < 1.0:
            raise ValueError("threshold must be in (0, 1)")
        self._model_path = Path(model_path) if model_path is not None else None
        self._threshold = threshold
        self._gate = gate
        self._clock = clock
        self._sample_rate = sample_rate
        self._silero = _SileroState()
        self._hysteresis = _Hysteresis(onset_frames=onset_frames, hangover_frames=hangover_frames)
        self._fallback = fallback or EnergyVAD(
            sample_rate=sample_rate,
            threshold=0.0125,
            onset_frames=onset_frames,
            hangover_frames=hangover_frames,
            gate=gate,
            clock=clock,
        )
        self._index = 0
        self._samples_seen = 0

    @property
    def backend(self) -> str:
        return "silero" if self._silero.session is not None else "energy-fallback"

    @property
    def is_speech_active(self) -> bool:
        if self._silero.session is None:
            return self._fallback.is_speech_active
        return self._hysteresis.voiced

    def _load(self) -> bool:
        """Attempt to build the ONNX session once. Never raises."""

        if self._silero.attempted:
            return self._silero.session is not None
        self._silero.attempted = True
        if self._model_path is None or not self._model_path.exists():
            log.info("Silero VAD model not found at %s; using energy VAD", self._model_path)
            return False
        try:  # pragma: no cover - requires the ONNX runtime and model file
            import numpy as np
            import onnxruntime as ort
        except ImportError:
            log.info("onnxruntime/numpy unavailable; using energy VAD")
            return False
        try:  # pragma: no cover - requires the ONNX runtime and model file
            session = ort.InferenceSession(
                str(self._model_path),
                providers=["CUDAExecutionProvider", "CPUExecutionProvider"],
            )
            self._silero.session = session
            self._silero.state = np.zeros((2, 1, 128), dtype=np.float32)
            log.info("Silero VAD loaded from %s", self._model_path)
            return True
        except Exception:  # pragma: no cover - defensive
            log.warning("failed to initialise Silero VAD; using energy VAD", exc_info=True)
            self._silero.session = None
            return False

    def process_frame(self, samples: Sequence[float]) -> VadFrame:
        if not samples:
            raise ValueError("samples must be a non-empty frame")

        if not self._load():
            frame = self._fallback.process_frame(samples)
            return VadFrame(
                index=frame.index,
                t=frame.t,
                rms=frame.rms,
                voiced=frame.voiced,
                speech_started=frame.speech_started,
                speech_ended=frame.speech_ended,
                suppressed=frame.suppressed,
                backend="energy-fallback",
            )

        now = self._clock()  # pragma: no cover - requires onnxruntime + model
        suppressed = self._gate is not None and not self._gate.allows(now)
        probability = 0.0 if suppressed else self._speech_probability(samples)
        voiced, started, ended = self._hysteresis.update(probability >= self._threshold)
        frame = VadFrame(
            index=self._index,
            t=self._samples_seen / self._sample_rate,
            rms=probability,
            voiced=voiced,
            speech_started=started,
            speech_ended=ended,
            suppressed=suppressed,
            backend="silero",
        )
        self._index += 1
        self._samples_seen += len(samples)
        return frame

    def _speech_probability(self, samples: Sequence[float]) -> float:  # pragma: no cover - optional
        """Run one Silero inference step. Requires numpy + a live session."""

        import numpy as np

        assert self._silero.session is not None
        audio = np.asarray(samples, dtype=np.float32)
        if audio.size < DEFAULT_FRAME_SAMPLES:
            audio = np.pad(audio, (0, DEFAULT_FRAME_SAMPLES - audio.size))
        elif audio.size > DEFAULT_FRAME_SAMPLES:
            audio = audio[:DEFAULT_FRAME_SAMPLES]
        audio = audio.reshape(1, -1)
        inputs = {
            "input": audio,
            "state": self._silero.state,
            "sr": np.array(self._sample_rate, dtype=np.int64),
        }
        outputs = self._silero.session.run(None, inputs)
        self._silero.state = outputs[1]
        return float(np.asarray(outputs[0]).reshape(-1)[0])

    def reset(self) -> None:
        self._hysteresis.reset()
        self._fallback.reset()
        self._index = 0
        self._samples_seen = 0
