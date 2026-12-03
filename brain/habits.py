"""Routine learning: the shape of your days, without a scheduler.

:mod:`vision_desktop.focus` answers "is now a good moment to interrupt?" This module
answers a different question: **what does he usually do around now?** It watches the
activity labels the orchestrator already produces (a focused app, a media state, an
idle desktop) and builds a decaying, hour-by-weekday profile of them.

Three ideas carry the design:

1. **Decay, not buckets.** Every observation is weighted ``0.5 ** (age_days /
   half_life_days)`` at query time, so a routine you abandoned three weeks ago
   fades out instead of having to be cleared, and nothing needs rewriting as time
   passes.
2. **A smoothed hour.** Predicting for 09:00 also counts 08:00 and 10:00 at a
   quarter of the weight (kernel ``(0.25, 1.0, 0.25)``). Routines drift by minutes;
   a profile that snaps at the hour boundary would be wrong all morning.
3. **Honest uncertainty.** ``confidence`` is the sample factor multiplied by the
   margin between the top two activities, and ``predict`` returns ``None`` until
   there are ``min_samples`` live observations. It is allowed to say "I do not
   know yet", and it should.

Everything is synchronous, clock-injected, I/O-free and deterministic, so a fake
clock is enough to test two weeks of behaviour in microseconds.

Known limits, stated plainly: this learns *when* something happens, never *why*; an
activity label is whatever the caller passes, so a bad label produces a bad habit;
it has no notion of holidays, and it assumes the machine's local timezone is the
one the person lives in.
"""

from __future__ import annotations

import datetime as dt
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "MAX_ACTIVITIES",
    "OTHER",
    "HabitProfile",
    "HabitTracker",
    "RoutineGuess",
]

#: Distinct activities kept before the least-seen ones are folded into ``other``.
MAX_ACTIVITIES = 48

#: Bucket that absorbs rare activities once :data:`MAX_ACTIVITIES` is reached.
OTHER = "other"

#: Observations below this decayed weight are treated as gone.
_MIN_WEIGHT = 1e-3

#: Hard ceiling on stored observations, so a long-running process cannot grow.
_MAX_OBSERVATIONS = 20_000

#: Kernel over the hours ``h - 1``, ``h`` and ``h + 1``.
_HOUR_KERNEL: tuple[tuple[int, float], ...] = ((-1, 0.25), (0, 1.0), (1, 0.25))


@dataclass(frozen=True, slots=True)
class HabitProfile:
    """A normalised view of the current routine."""

    samples: int
    hour_histogram: tuple[float, ...]
    weekday_histogram: tuple[float, ...]
    top_activity: str
    confidence: float

    def as_payload(self) -> dict[str, object]:
        return {
            "samples": self.samples,
            "top_activity": self.top_activity,
            "confidence": round(self.confidence, 4),
            "hour_histogram": [round(value, 4) for value in self.hour_histogram],
            "weekday_histogram": [round(value, 4) for value in self.weekday_histogram],
        }


@dataclass(frozen=True, slots=True)
class RoutineGuess:
    """The most likely activity for one hour, with the evidence behind it."""

    activity: str
    hour: int
    probability: float
    sample_count: int

    def as_payload(self) -> dict[str, object]:
        return {
            "activity": self.activity,
            "hour": self.hour,
            "probability": round(self.probability, 4),
            "sample_count": self.sample_count,
        }


class HabitTracker:
    """Accumulate activity observations into a decaying hour-by-weekday model.

    Scoring, exactly:

    * ``w_i = 0.5 ** (age_days_i / half_life_days)`` for every stored observation;
    * a histogram bucket is the sum of ``w_i`` falling in it, divided by the total;
    * ``predict(hour)`` scores each activity as
      ``0.25 * W(activity, hour-1) + W(activity, hour) + 0.25 * W(activity, hour+1)``
      and returns the winner with ``probability = score / total_score``;
    * ``confidence = min(1, samples / (min_samples * 4)) * (0.5 + 0.5 * separation)``
      where ``separation`` is the relative gap between the top two activities
      overall (``1.0`` when only one activity has any weight).
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.time,
        half_life_days: float = 14.0,
        min_samples: int = 8,
    ) -> None:
        if half_life_days <= 0:
            raise ValueError("half_life_days must be positive")
        if min_samples < 1:
            raise ValueError("min_samples must be at least 1")

        self._clock = clock
        self._half_life_days = float(half_life_days)
        self._min_samples = int(min_samples)
        self._observations: list[tuple[float, str]] = []
        self._counts: dict[str, int] = {}

    # -- writing ------------------------------------------------------------
    def observe(self, activity: str, *, at: float | None = None) -> None:
        """Record one activity sample at ``at`` (seconds since the epoch)."""

        name = (activity or "").strip().lower() or OTHER
        moment = self._clock() if at is None else float(at)
        self._observations.append((moment, name))
        self._counts[name] = self._counts.get(name, 0) + 1
        if len(self._observations) > _MAX_OBSERVATIONS:
            overflow = len(self._observations) - _MAX_OBSERVATIONS
            dropped = self._observations[:overflow]
            del self._observations[:overflow]
            for _stamp, act in dropped:
                self._counts[act] = max(0, self._counts.get(act, 1) - 1)
        self._fold()

    def reset(self) -> None:
        self._observations.clear()
        self._counts.clear()

    def _fold(self) -> None:
        """Keep the activity cardinality bounded by merging the rarest into ``other``."""

        while len(self._counts) > MAX_ACTIVITIES:
            candidates = {name: count for name, count in self._counts.items() if name != OTHER}
            if not candidates:
                break
            victim = min(candidates, key=lambda name: (candidates[name], name))
            self._observations = [
                (stamp, OTHER if act == victim else act) for stamp, act in self._observations
            ]
            self._counts[OTHER] = self._counts.get(OTHER, 0) + self._counts.pop(victim)

    # -- reading ------------------------------------------------------------
    def _weight(self, at: float, now: float) -> float:
        age_days = max(0.0, (now - at) / 86_400.0)
        return 0.5 ** (age_days / self._half_life_days)

    def _live(self, now: float) -> list[tuple[float, str, float, int, int]]:
        """``(stamp, activity, weight, hour, weekday)`` for every observation still alive."""

        rows: list[tuple[float, str, float, int, int]] = []
        for stamp, activity in self._observations:
            weight = self._weight(stamp, now)
            if weight < _MIN_WEIGHT:
                continue
            local = dt.datetime.fromtimestamp(stamp)
            rows.append((stamp, activity, weight, local.hour, local.weekday()))
        return rows

    def profile(self, *, now: float | None = None) -> HabitProfile:
        moment = self._clock() if now is None else float(now)
        rows = self._live(moment)
        hours = [0.0] * 24
        weekdays = [0.0] * 7
        totals: dict[str, float] = {}
        for _stamp, activity, weight, hour, weekday in rows:
            hours[hour] += weight
            weekdays[weekday] += weight
            totals[activity] = totals.get(activity, 0.0) + weight

        grand = sum(totals.values())
        top = max(totals, key=lambda name: (totals[name], name)) if totals else ""
        separation = 0.0
        if grand > 0:
            ordered = sorted(totals.values(), reverse=True)
            separation = 1.0 if len(ordered) == 1 else (ordered[0] - ordered[1]) / ordered[0]
        confidence = 0.0
        if rows:
            confidence = min(1.0, len(rows) / (self._min_samples * 4)) * (0.5 + 0.5 * separation)
        return HabitProfile(
            samples=len(rows),
            hour_histogram=tuple(value / grand for value in hours) if grand else (0.0,) * 24,
            weekday_histogram=tuple(value / grand for value in weekdays) if grand else (0.0,) * 7,
            top_activity=top,
            confidence=round(confidence, 6),
        )

    def _hour_scores(self, hour: int, now: float) -> tuple[dict[str, float], float, int]:
        scores: dict[str, float] = {}
        counted = 0
        for _stamp, activity, weight, sample_hour, _weekday in self._live(now):
            for offset, kernel in _HOUR_KERNEL:
                if (hour + offset) % 24 == sample_hour:
                    scores[activity] = scores.get(activity, 0.0) + kernel * weight
                    counted += 1
                    break
        return scores, sum(scores.values()), counted

    def predict(self, *, now: float | None = None) -> RoutineGuess | None:
        """Most likely activity for the current hour, or ``None`` without evidence."""

        moment = self._clock() if now is None else float(now)
        hour = dt.datetime.fromtimestamp(moment).hour
        scores, total, counted = self._hour_scores(hour, moment)
        profile = self.profile(now=moment)
        if not scores or total <= 0 or profile.samples < self._min_samples:
            return None
        activity = max(scores, key=lambda name: (scores[name], name))
        return RoutineGuess(
            activity=activity,
            hour=hour,
            probability=round(scores[activity] / total, 6),
            sample_count=counted,
        )

    def is_unusual(self, activity: str, *, now: float | None = None) -> bool:
        """True when ``activity`` is much less likely *now* than it is overall.

        Returns ``False`` when there is no evidence either way: silence is not an
        accusation.
        """

        moment = self._clock() if now is None else float(now)
        name = (activity or "").strip().lower() or OTHER
        hour = dt.datetime.fromtimestamp(moment).hour
        rows = self._live(moment)
        if not rows:
            return False
        totals: dict[str, float] = {}
        for _stamp, sample, weight, _hour, _weekday in rows:
            totals[sample] = totals.get(sample, 0.0) + weight
        grand = sum(totals.values())
        share = totals.get(name, 0.0) / grand if grand else 0.0
        if share <= 0:
            return False
        scores, total, _counted = self._hour_scores(hour, moment)
        if total <= 0:
            return False
        return scores.get(name, 0.0) / total < 0.5 * share

    # -- persistence --------------------------------------------------------
    def to_state(self) -> dict[str, object]:
        return {
            "version": 1,
            "half_life_days": self._half_life_days,
            "min_samples": self._min_samples,
            "observations": [[stamp, activity] for stamp, activity in self._observations],
        }

    @classmethod
    def from_state(
        cls,
        state: Mapping[str, object],
        *,
        clock: Callable[[], float] = time.time,
        half_life_days: float = 14.0,
        min_samples: int = 8,
    ) -> HabitTracker:
        if not isinstance(state, Mapping):
            raise ValueError("habit state must be a mapping")
        if state.get("version") != 1:
            raise ValueError(f"unsupported habit state version: {state.get('version')!r}")
        rows = state.get("observations")
        if not isinstance(rows, (list, tuple)):
            raise ValueError("habit state needs an observations list")

        tracker = cls(
            clock=clock,
            half_life_days=float(state.get("half_life_days", half_life_days)),
            min_samples=int(state.get("min_samples", min_samples)),
        )
        for row in rows:
            if not isinstance(row, (list, tuple)) or len(row) != 2:
                raise ValueError(f"malformed habit observation: {row!r}")
            stamp, activity = row
            if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
                raise ValueError(f"habit observation timestamp must be numeric: {row!r}")
            if not isinstance(activity, str):
                raise ValueError(f"habit observation activity must be text: {row!r}")
            tracker.observe(activity, at=float(stamp))
        return tracker

    # -- diagnostics --------------------------------------------------------
    def status(self) -> dict[str, Any]:
        profile = self.profile()
        guess = self.predict()
        return {
            "observed": sum(self._counts.values()),
            "activities": len(self._counts),
            "profile": profile.as_payload(),
            "guess": guess.as_payload() if guess is not None else None,
        }
