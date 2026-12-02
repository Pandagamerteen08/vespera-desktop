"""Conversation session accounting and maintenance cadence.

`SessionTracker` answers "how long have we been talking, how many turns, how
often was she interrupted" without importing the orchestrator. The right-click
diagnostics panel and the proactive engine both read it, and the maintenance
decider uses it to schedule memory rollups instead of running them mid-sentence.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any


@dataclass(slots=True)
class SessionTracker:
    """Mutable, cheap per-process session statistics."""

    clock: Callable[[], float] = time.time
    session_id: str = field(default_factory=lambda: f"s-{uuid.uuid4().hex[:10]}")
    started_at: float = field(default=0.0)
    last_user_at: float = field(default=0.0)
    last_assistant_at: float = field(default=0.0)
    user_turns: int = 0
    assistant_turns: int = 0
    interruptions: int = 0
    proactive_actions: int = 0
    user_chars: int = 0
    emotions: Counter[str] = field(default_factory=Counter)

    def __post_init__(self) -> None:
        now = self.clock()
        if not self.started_at:
            self.started_at = now
        if not self.last_user_at:
            self.last_user_at = now
        if not self.last_assistant_at:
            self.last_assistant_at = now

    # -- recording ----------------------------------------------------------
    def begin_user_turn(self, text: str = "") -> int:
        now = self.clock()
        self.user_turns += 1
        self.user_chars += len(text)
        self.last_user_at = now
        return self.user_turns

    def end_assistant_turn(self, *, emotion: str = "neutral", interrupted: bool = False) -> None:
        self.assistant_turns += 1
        self.last_assistant_at = self.clock()
        self.emotions[str(emotion).lower()] += 1
        if interrupted:
            self.interruptions += 1

    def record_interruption(self) -> None:
        self.interruptions += 1
        self.last_user_at = self.clock()

    def record_proactive(self, kind: str | None = None) -> None:
        self.proactive_actions += 1
        if kind:
            self.emotions[f"proactive:{kind}"] += 1

    # -- derived ------------------------------------------------------------
    @property
    def turns(self) -> int:
        return self.user_turns + self.assistant_turns

    @property
    def idle_seconds(self) -> float:
        return max(0.0, self.clock() - self.last_user_at)

    @property
    def duration_minutes(self) -> float:
        return round(max(0.0, self.clock() - self.started_at) / 60.0, 2)

    @property
    def avg_user_chars(self) -> float:
        if not self.user_turns:
            return 0.0
        return round(self.user_chars / self.user_turns, 1)

    def top_emotions(self, limit: int = 3) -> list[tuple[str, int]]:
        return self.emotions.most_common(limit)

    def summary(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turns": self.turns,
            "user_turns": self.user_turns,
            "assistant_turns": self.assistant_turns,
            "interruptions": self.interruptions,
            "proactive_actions": self.proactive_actions,
            "duration_minutes": self.duration_minutes,
            "idle_seconds": round(self.idle_seconds, 1),
            "avg_user_chars": self.avg_user_chars,
            "top_emotions": dict(self.top_emotions()),
        }

    def reset(self, *, new_session: bool = True) -> None:
        now = self.clock()
        self.started_at = now
        self.last_user_at = now
        self.last_assistant_at = now
        self.user_turns = 0
        self.assistant_turns = 0
        self.interruptions = 0
        self.proactive_actions = 0
        self.user_chars = 0
        self.emotions.clear()
        if new_session:
            self.session_id = f"s-{uuid.uuid4().hex[:10]}"


@dataclass(slots=True)
class MaintenanceDecider:
    """Decides when summarisation and pruning are due.

    Rollups are deliberately not tied to wall-clock turns: a quiet afternoon
    should not trigger a summary, and a burst of 40 turns should.
    """

    min_episodes: int = 12
    max_interval_s: float = 6 * 3600
    prune_interval_s: float = 24 * 3600

    def should_summarize(
        self,
        unsummarized: int,
        *,
        now: float,
        last_summary_at: float | None,
    ) -> bool:
        if unsummarized >= self.min_episodes:
            return True
        if unsummarized <= 0:
            return False
        if last_summary_at is None:
            return False
        return (now - last_summary_at) >= self.max_interval_s

    def should_prune(self, *, now: float, last_prune_at: float | None) -> bool:
        if last_prune_at is None:
            return False
        return (now - last_prune_at) >= self.prune_interval_s
