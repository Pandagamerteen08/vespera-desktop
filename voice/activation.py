"""Voice activation: deciding *when* she is listening.

``voice.wakeword`` answers a question about one transcript that already exists —
*was that addressed to her?* This module answers the question around it: a
microphone is open all day, so something has to decide when a sentence belongs to
Vespera at all, how long the window stays open after she is called, and what
happens when the room goes quiet halfway through.

The flow
--------

```
          speech                                  silence
  IDLE ──► ARMED ──► LISTENING ────────────► COMMAND ──► IDLE
    ▲        │            │                                 ▲
    │        │ open_window│ close_silence / max_utterance   │
    └────────┴────────────┴──► TIMEOUT ─────────────────────┘
```

* ``IDLE`` — nothing is happening.
* ``ARMED`` — a voice was heard and the wake word may be in it. The caller decides
  whether the utterance was really addressed to her; the flow only tracks the
  window and expires it.
* ``LISTENING`` — she is taking a command. Further speech extends it; going quiet
  closes it.
* ``COMMAND`` and ``TIMEOUT`` are **transient**: they are the state of the returned
  :class:`ActivationUpdate`, and the flow is already back in ``IDLE`` for the next
  call. Read :attr:`VoiceActivationFlow.state` after a call and it will be ``IDLE``
  — this is deliberate, so a caller cannot accidentally feed a second command into
  a finished window.

Deliberate choices, stated so they can be argued with
-----------------------------------------------------
* **Speech ends do not always emit a command.** If speech recognition has produced
  no text yet, ``on_speech_end()`` starts the close timer instead of firing an
  empty command; the transcript that arrives inside that window becomes the
  command. Firing on VAD alone would send her an empty turn every time somebody
  coughed.
* **A stuck microphone is capped.** ``max_utterance_s`` closes a window that never
  ends — a fan, a television, a broken driver. If text was heard, it is submitted
  as the command; if not, the window times out. Deterministic either way.
* **Direct transcripts are commands.** A non-empty transcript while ``IDLE`` is
  treated as push-to-talk (``reason="direct"``): the caller has already decided this
  speech was for her. Open-microphone callers should use the ``ARMED`` path.
* It is pure logic: injected clock, no sleeps, no threads, no I/O, no models.

Limits
------
* No speaker verification — anyone in the room can call her.
* No echo cancellation of her own voice; the caller feeds the flow only what the
  wake gate accepted, and ``voice.vad.SelfSpeechGate`` already exists for that.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

__all__ = ["ActivationState", "ActivationUpdate", "VoiceActivationFlow"]


class ActivationState(StrEnum):
    """Where the microphone window currently is."""

    IDLE = "idle"
    ARMED = "armed"
    LISTENING = "listening"
    COMMAND = "command"
    TIMEOUT = "timeout"


@dataclass(frozen=True, slots=True)
class ActivationUpdate:
    """The result of one interaction with the flow.

    ``state`` is what the caller should act on *now*; the flow itself has already
    moved on, so ``COMMAND`` and ``TIMEOUT`` never persist.
    """

    state: ActivationState
    command: str = ""
    reason: str = ""
    window_remaining_s: float = 0.0

    def as_payload(self) -> dict[str, object]:
        """JSON-friendly form for the bus and the diagnostics overlay."""

        return {
            "state": str(self.state),
            "command": self.command,
            "reason": self.reason,
            "window_remaining_s": round(self.window_remaining_s, 3),
        }


class VoiceActivationFlow:
    """A small, deterministic state machine for an always-open microphone."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        open_window_s: float = 6.0,
        close_silence_s: float = 1.2,
        max_utterance_s: float = 20.0,
        min_command_chars: int = 2,
    ) -> None:
        if open_window_s <= 0:
            raise ValueError("open_window_s must be positive")
        if close_silence_s <= 0:
            raise ValueError("close_silence_s must be positive")
        if max_utterance_s <= 0:
            raise ValueError("max_utterance_s must be positive")
        if min_command_chars < 0:
            raise ValueError("min_command_chars must be zero or greater")

        self._clock = clock
        self._open_window_s = float(open_window_s)
        self._close_silence_s = float(close_silence_s)
        self._max_utterance_s = float(max_utterance_s)
        self._min_command_chars = int(min_command_chars)

        self._state = ActivationState.IDLE
        self._armed_at = 0.0
        self._speech_started_at: float | None = None
        self._speech_ended_at: float | None = None
        self._fragments: list[str] = []

    # -- inspection ---------------------------------------------------------
    @property
    def state(self) -> ActivationState:
        """The resting state. Never ``COMMAND`` or ``TIMEOUT``."""

        return self._state

    @property
    def open_window_s(self) -> float:
        return self._open_window_s

    # -- events -------------------------------------------------------------
    def on_speech_start(self, *, now: float | None = None) -> ActivationUpdate:
        """Voice activity began.

        ``IDLE`` → ``ARMED`` (something was said and it may be for her);
        ``ARMED`` → ``LISTENING`` (she is being spoken to continuously).
        """

        moment = self._moment(now)
        if self._state is ActivationState.IDLE:
            self._enter_armed(moment)
            return self._update(ActivationState.ARMED, reason="speech", now=moment)
        if self._state is ActivationState.ARMED:
            self._enter_listening(moment)
            return self._update(ActivationState.LISTENING, reason="speech", now=moment)
        # Already listening: a new speech burst inside the window extends it.
        if self._speech_started_at is None:
            self._speech_started_at = moment
        self._speech_ended_at = None
        return self._update(ActivationState.LISTENING, reason="speech", now=moment)

    def on_speech_end(self, *, now: float | None = None) -> ActivationUpdate:
        """Voice activity stopped.

        With text already recognised this completes the command immediately;
        without text it starts the silence timer that ``tick()`` expires.
        """

        moment = self._moment(now)
        if self._state is not ActivationState.LISTENING:
            # Nothing was being listened to; report where we are without moving.
            return self._update(self._state, reason="ignored", now=moment)

        self._speech_ended_at = moment
        if self._joined():
            return self._emit_command(reason="end", now=moment)
        return self._update(ActivationState.LISTENING, reason="waiting", now=moment)

    def on_transcript(self, text: str, *, now: float | None = None) -> ActivationUpdate:
        """A recognised transcript arrived."""

        moment = self._moment(now)
        spoken = (text or "").strip()

        if self._state is ActivationState.IDLE:
            if not spoken:
                return self._update(ActivationState.IDLE, reason="empty", now=moment)
            # Push-to-talk: the caller already decided this was addressed to her.
            self._fragments = [spoken]
            return self._emit_command(reason="direct", now=moment)

        if self._state is ActivationState.ARMED:
            if not spoken:
                return self._update(ActivationState.ARMED, reason="empty", now=moment)
            self._enter_listening(moment)
            self._fragments.append(spoken)
            return self._update(ActivationState.LISTENING, reason="heard", now=moment)

        # LISTENING
        if not spoken:
            return self._update(ActivationState.LISTENING, reason="empty", now=moment)
        self._fragments.append(spoken)
        return self._emit_command(reason="transcript", now=moment)

    def tick(self, *, now: float | None = None) -> ActivationUpdate:
        """Drive the timers. Call it on whatever cadence the caller already has."""

        moment = self._moment(now)

        if self._state is ActivationState.IDLE:
            return self._update(ActivationState.IDLE, reason="idle", now=moment)

        if self._state is ActivationState.ARMED:
            if moment - self._armed_at >= self._open_window_s:
                return self._timeout(reason="window_expired", now=moment)
            return self._update(ActivationState.ARMED, reason="waiting", now=moment)

        # LISTENING
        started = self._speech_started_at if self._speech_started_at is not None else self._armed_at
        if moment - started >= self._max_utterance_s:
            if self._joined():
                return self._emit_command(reason="max_utterance", now=moment)
            return self._timeout(reason="max_utterance", now=moment)

        if self._speech_ended_at is not None:
            silence = moment - self._speech_ended_at
            if silence >= self._close_silence_s:
                return self._timeout(reason="silence", now=moment)

        return self._update(ActivationState.LISTENING, reason="waiting", now=moment)

    def reset(self) -> ActivationUpdate:
        """Abandon the window — a kill-switch, a settings change, a new session."""

        self._state = ActivationState.IDLE
        self._armed_at = 0.0
        self._speech_started_at = None
        self._speech_ended_at = None
        self._fragments = []
        return ActivationUpdate(ActivationState.IDLE, "", "reset", 0.0)

    # -- internals ----------------------------------------------------------
    def _moment(self, now: float | None) -> float:
        return self._clock() if now is None else float(now)

    def _enter_armed(self, moment: float) -> None:
        self._state = ActivationState.ARMED
        self._armed_at = moment
        self._speech_started_at = None
        self._speech_ended_at = None
        self._fragments = []

    def _enter_listening(self, moment: float) -> None:
        self._state = ActivationState.LISTENING
        if self._speech_started_at is None:
            self._speech_started_at = moment

    def _joined(self) -> str:
        return " ".join(part for part in self._fragments if part).strip()

    def _emit_command(self, *, reason: str, now: float) -> ActivationUpdate:
        text = self._joined()
        self._reset_to_idle()
        if len(text) < self._min_command_chars:
            return ActivationUpdate(ActivationState.IDLE, "", "too_short", 0.0)
        return ActivationUpdate(ActivationState.COMMAND, text, reason, 0.0)

    def _timeout(self, *, reason: str, now: float) -> ActivationUpdate:
        self._reset_to_idle()
        return ActivationUpdate(ActivationState.TIMEOUT, "", reason, 0.0)

    def _reset_to_idle(self) -> None:
        self._state = ActivationState.IDLE
        self._armed_at = 0.0
        self._speech_started_at = None
        self._speech_ended_at = None
        self._fragments = []

    def _remaining(self, now: float) -> float:
        if self._state is ActivationState.ARMED:
            return max(0.0, self._open_window_s - (now - self._armed_at))
        if self._state is ActivationState.LISTENING:
            started = (
                self._speech_started_at if self._speech_started_at is not None else self._armed_at
            )
            left = max(0.0, self._max_utterance_s - (now - started))
            if self._speech_ended_at is not None:
                left = min(left, max(0.0, self._close_silence_s - (now - self._speech_ended_at)))
            return left
        return 0.0

    def _update(self, state: ActivationState, *, reason: str, now: float) -> ActivationUpdate:
        return ActivationUpdate(
            state=state,
            command="",
            reason=reason,
            window_remaining_s=self._remaining(now),
        )
