"""Instant voice barge-in and assistant-turn continuity.

When the user starts speaking, Vespera must stop mid-word, drop in-flight
synthesis and hand the face over to an attentive listening posture — while
remembering *how* she was interrupted so the persona can react (a pout, a tease,
or an indignant demand to finish her sentence).

The controller is transport-agnostic: the orchestrator wires it to the event bus
and to the TTS/LLM cancellation handles.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from core.events import Event, EventBus, EventType, make_event

log = logging.getLogger(__name__)

_SENTENCE_ENDINGS = (".", "!", "?", "…", "。", "！", "？", "\n")


@dataclass(slots=True)
class SpeakingState:
    turn_id: int
    text: str = ""
    spoken: str = ""
    started_at: float = 0.0
    speaking: bool = False
    aborted: bool = False

    @property
    def remaining(self) -> str:
        return self.text[len(self.spoken) :]

    @property
    def progress(self) -> float:
        if not self.text:
            return 0.0
        return round(len(self.spoken) / len(self.text), 4)


@dataclass(frozen=True, slots=True)
class InterruptionRecord:
    """What was lost when the user cut in — the persona's raw material."""

    turn_id: int
    spoken_chars: int
    total_chars: int
    phrase: str
    was_mid_sentence: bool
    phase: str
    reaction: str
    at: float

    def as_payload(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "spoken_chars": self.spoken_chars,
            "total_chars": self.total_chars,
            "phrase": self.phrase,
            "was_mid_sentence": self.was_mid_sentence,
            "phase": self.phase,
            "reaction": self.reaction,
            "ts": self.at,
        }

    def to_event(self) -> Event:
        return make_event(
            EventType.ASSISTANT_INTERRUPTED,
            source="core.interrupts",
            payload=self.as_payload(),
        )


class InterruptController:
    """Owns assistant turns, cancellation epochs and barge-in bookkeeping."""

    def __init__(
        self,
        *,
        bus: EventBus | None = None,
        clock: Callable[[], float] = time.time,
        max_spoken_sample: int = 280,
    ) -> None:
        self._bus = bus
        self._clock = clock
        self._max_sample = max_spoken_sample
        self._turn_counter = 0
        self._current: SpeakingState | None = None
        self._epoch = 0
        self.interruptions = 0
        self.last_record: InterruptionRecord | None = None
        self._unsubscribers: list[Callable[[], None]] = []

    # -- lifecycle ----------------------------------------------------------
    @property
    def epoch(self) -> int:
        """Increments on every barge-in; stale async work compares against it."""

        return self._epoch

    @property
    def current(self) -> SpeakingState | None:
        return self._current

    @property
    def is_speaking(self) -> bool:
        return bool(self._current and self._current.speaking)

    def begin_turn(self, text: str = "", *, now: float | None = None) -> int:
        """Start a new assistant turn and invalidate any previous one."""

        self._turn_counter += 1
        self._current = SpeakingState(
            turn_id=self._turn_counter,
            text=text,
            spoken="",
            started_at=self._clock() if now is None else now,
            speaking=False,
        )
        return self._turn_counter

    def is_current(self, turn_id: int) -> bool:
        return self._current is not None and self._current.turn_id == turn_id

    def set_text(self, text: str, *, turn_id: int | None = None) -> bool:
        if not self._accepts(turn_id):
            return False
        assert self._current is not None
        self._current.text = text
        return True

    def push_token(self, token: str, *, turn_id: int | None = None) -> bool:
        """Accumulate streamed output; false once the turn is stale/aborted."""

        if not self._accepts(turn_id):
            return False
        assert self._current is not None
        self._current.text += token
        return True

    def note_spoken(self, text: str, *, turn_id: int | None = None) -> bool:
        """Record audio actually rendered (drives mid-sentence detection)."""

        if not self._accepts(turn_id):
            return False
        assert self._current is not None
        self._current.spoken += text
        self._current.speaking = True
        return True

    def _accepts(self, turn_id: int | None) -> bool:
        if self._current is None:
            return False
        if self._current.aborted:
            return False
        return turn_id is None or self._current.turn_id == turn_id

    def finish_turn(self, *, completed: bool = True, turn_id: int | None = None) -> None:
        if self._current is None:
            return
        if turn_id is not None and self._current.turn_id != turn_id:
            return
        self._current.speaking = False
        if completed:
            self._current.spoken = self._current.text
        log.debug(
            "assistant turn end turn_id=%s completed=%s chars=%d",
            self._current.turn_id,
            completed,
            len(self._current.spoken),
        )
        self._current = None

    # -- interruption -------------------------------------------------------
    def _reaction_for(self, *, spoken: str, mid_sentence: bool, phase: str) -> str:
        if not spoken:
            return "attentive"
        if mid_sentence:
            return "demand_finish"
        if phase == "thinking":
            return "pout"
        return "tease"

    def barge_in(
        self, *, reason: str = "user_speech", now: float | None = None
    ) -> InterruptionRecord | None:
        """Abort the current assistant turn.

        Returns ``None`` when she was idle — a user speaking into silence is a
        normal turn start, not an interruption.
        """

        state = self._current
        if state is None:
            return None
        spoken = state.spoken or state.text[:0]
        was_speaking = state.speaking
        mid_sentence = bool(spoken) and not spoken.rstrip().endswith(_SENTENCE_ENDINGS)
        phrase = " ".join(spoken.split())[-self._max_sample :]
        record = InterruptionRecord(
            turn_id=state.turn_id,
            spoken_chars=len(spoken),
            total_chars=len(state.text),
            phrase=phrase,
            was_mid_sentence=mid_sentence and was_speaking,
            phase="speaking" if was_speaking else "thinking",
            reaction=self._reaction_for(
                spoken=spoken, mid_sentence=mid_sentence, phase="speaking" if was_speaking else "thinking"
            ),
            at=self._clock() if now is None else now,
        )
        state.aborted = True
        state.speaking = False
        self._current = None
        self._epoch += 1
        self.interruptions += 1
        self.last_record = record
        log.info(
            "barge-in reason=%s turn_id=%d mid_sentence=%s spoken_chars=%d total_chars=%d reaction=%s",
            reason,
            record.turn_id,
            record.was_mid_sentence,
            record.spoken_chars,
            record.total_chars,
            record.reaction,
        )
        bus = self._bus
        if bus is not None:
            bus.publish_nowait(record.to_event())
            bus.publish_nowait(
                make_event(
                    EventType.PROACTIVE_ACTION,
                    source="core.interrupts",
                    payload={
                        "kind": "barge_in_stop",
                        "actions": [
                            "tts.cancel",
                            "llm.cancel",
                            "avatar.expression:attentive",
                        ],
                        "reason": reason,
                    },
                )
            )
        return record

    def hard_stop(self, *, reason: str = "safety") -> None:
        """Safety kill-switch path: drop everything without persona bookkeeping."""

        self._epoch += 1
        if self._current is not None:
            self._current.aborted = True
            self._current.speaking = False
        self._current = None
        log.warning("hard stop of speech pipeline reason=%s", reason)

    # -- bus wiring ---------------------------------------------------------
    def attach(self, bus: EventBus) -> None:
        """Subscribe to the events that must interrupt speech."""

        self._bus = bus
        self._unsubscribers.append(bus.subscribe(EventType.USER_SPEECH_START, self._on_speech_start))
        self._unsubscribers.append(bus.subscribe(EventType.SAFETY_KILL_ENGAGED, self._on_kill))
        self._unsubscribers.append(bus.subscribe(EventType.ASSISTANT_TURN_END, self._on_turn_end))

    def detach(self) -> None:
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()

    async def _on_speech_start(self, event: Event) -> None:
        self.barge_in(reason=str(event.get("reason", "user_speech")))

    async def _on_kill(self, event: Event) -> None:
        self.hard_stop(reason=str(event.get("reason", "safety")))

    async def _on_turn_end(self, event: Event) -> None:
        completed = bool(event.get("completed", True))
        self.finish_turn(completed=completed)
