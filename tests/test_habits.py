"""Unit tests for brain.habits — the decaying routine learner."""

from __future__ import annotations

import datetime as dt
import json
import time

import pytest

from brain.habits import MAX_ACTIVITIES, OTHER, HabitTracker

#: Monday 2026-03-02 is offset 0. Timestamps are built from a fixed local date so
#: hour and weekday are deterministic on any machine timezone (and DST-safe, since
#: the date arithmetic happens before the conversion).
ANCHOR = dt.datetime(2026, 3, 2)
DAY = 86_400.0


def stamp(day_offset: int, hour: int, minute: int = 0) -> float:
    """Epoch seconds for ANCHOR + ``day_offset`` days at a local hour."""

    day = ANCHOR + dt.timedelta(days=day_offset)
    return day.replace(hour=hour, minute=minute).timestamp()


BASE = stamp(0, 9)


class FakeClock:
    def __init__(self, start: float = BASE) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def tracker(start: float = BASE, **kwargs: object) -> HabitTracker:
    clock = FakeClock(start)
    return HabitTracker(clock=clock, **kwargs)  # type: ignore[arg-type]


def seed(
    habit: HabitTracker,
    activity: str,
    *,
    hour: int = 9,
    days: int = 10,
    start_day: int = 2,
) -> None:
    for index in range(days):
        habit.observe(activity, at=stamp(start_day + index, hour))


# -- empty state -------------------------------------------------------------
def test_empty_profile_is_honest() -> None:
    habit = tracker()
    profile = habit.profile(now=BASE)

    assert profile.samples == 0
    assert profile.top_activity == ""
    assert profile.confidence == 0.0
    assert len(profile.hour_histogram) == 24
    assert len(profile.weekday_histogram) == 7
    assert sum(profile.hour_histogram) == 0.0
    assert habit.predict(now=BASE) is None
    assert habit.is_unusual("coding", now=BASE) is False


def test_predict_needs_min_samples() -> None:
    habit = tracker(min_samples=8)
    for day in range(2, 9):  # seven samples
        habit.observe("coding", at=stamp(day, 9))
    assert habit.predict(now=stamp(9, 9)) is None

    habit.observe("coding", at=stamp(9, 9))  # eighth
    guess = habit.predict(now=stamp(9, 9))
    assert guess is not None
    assert guess.activity == "coding"


def test_single_activity_accumulates() -> None:
    habit = tracker()
    seed(habit, "coding", days=12)
    profile = habit.profile(now=stamp(14, 9))

    assert profile.samples == 12
    assert profile.top_activity == "coding"
    assert profile.hour_histogram[9] == pytest.approx(1.0)
    assert sum(profile.hour_histogram) == pytest.approx(1.0)


def test_weekday_histogram_marks_the_weekday() -> None:
    habit = tracker()
    for _ in range(8):
        habit.observe("coding", at=stamp(0, 9))  # eight samples, one Monday
    profile = habit.profile(now=stamp(1, 9))

    assert profile.weekday_histogram[ANCHOR.weekday()] == pytest.approx(1.0)
    assert sum(profile.weekday_histogram) == pytest.approx(1.0)


def test_hour_and_weekday_are_independent_axes() -> None:
    habit = tracker()
    seed(habit, "coding", hour=9, days=8, start_day=0)
    seed(habit, "gaming", hour=22, days=8, start_day=0)
    profile = habit.profile(now=stamp(10, 22))

    assert profile.hour_histogram[9] > 0.2
    assert profile.hour_histogram[22] > 0.2
    assert profile.hour_histogram[9] == pytest.approx(profile.hour_histogram[22], rel=0.2)
    assert profile.weekday_histogram[ANCHOR.weekday()] > 0.0


def test_predict_returns_the_learned_activity() -> None:
    habit = tracker()
    seed(habit, "coding", hour=9, days=14)
    seed(habit, "gaming", hour=22, days=14)

    morning = habit.predict(now=stamp(16, 9))
    evening = habit.predict(now=stamp(16, 22))
    assert morning is not None and morning.activity == "coding"
    assert evening is not None and evening.activity == "gaming"
    assert morning.probability > 0.5


# -- decay -------------------------------------------------------------------
def test_decay_retires_evidence_over_time() -> None:
    habit = tracker(half_life_days=7.0)
    seed(habit, "coding", days=10)

    assert habit.profile(now=stamp(11, 9)).samples == 10
    assert habit.profile(now=stamp(11, 9) + 200 * DAY).samples < 10
    assert habit.profile(now=stamp(11, 9) + 600 * DAY).samples == 0
    assert habit.predict(now=stamp(11, 9) + 600 * DAY) is None


def test_abandoned_routine_loses_to_the_new_one() -> None:
    habit = tracker()
    seed(habit, "coding", hour=9, days=10, start_day=2)  # old habit
    for day in range(20, 32):
        habit.observe("meetings", at=stamp(day, 9))
        habit.observe("meetings", at=stamp(day, 10))

    profile = habit.profile(now=stamp(32, 9))
    guess = habit.predict(now=stamp(32, 9))
    assert profile.top_activity == "meetings"
    assert guess is not None and guess.activity == "meetings"


def test_half_life_changes_how_fast_old_weight_goes() -> None:
    slow = tracker(half_life_days=30.0)
    fast = tracker(half_life_days=2.0)
    for habit in (slow, fast):
        habit.observe("coding", at=stamp(0, 9))

    later = stamp(20, 9)
    assert slow.profile(now=later).samples == 1
    assert fast.profile(now=later).samples == 0


# -- smoothing and confidence -------------------------------------------------
def test_kernel_weights_adjacent_hours() -> None:
    habit = tracker()
    for day in range(2, 16):
        habit.observe("coding", at=stamp(day, 9, 55))  # hour 9
        habit.observe("gaming", at=stamp(day, 11, 5))  # hour 11

    nine = habit.predict(now=stamp(17, 9))
    ten = habit.predict(now=stamp(17, 10))
    assert nine is not None and nine.activity == "coding"
    # Hour 10 has no samples of its own: the winner comes from the 0.25 kernel,
    # so the full-weight neighbour (gaming at 11) outranks the diluted one.
    assert ten is not None and ten.activity == "gaming"


def test_kernel_bridges_the_hour_boundary() -> None:
    habit = tracker()
    for day in range(2, 16):
        habit.observe("coding", at=stamp(day, 9, 50))

    assert habit.predict(now=stamp(17, 10)) is not None  # hour 10, sampled at 9
    assert habit.predict(now=stamp(17, 13)) is None  # nothing near 13: no claim


def test_confidence_grows_with_samples_and_separation() -> None:
    few = tracker()
    seed(few, "coding", days=3)
    many = tracker()
    seed(many, "coding", days=30)
    split = tracker()
    seed(split, "coding", days=15)
    seed(split, "gaming", days=15)

    low = few.profile(now=stamp(5, 9)).confidence
    high = many.profile(now=stamp(32, 9)).confidence
    mixed = split.profile(now=stamp(17, 9)).confidence

    assert 0.0 < low < high <= 1.0
    assert mixed < high


# -- unusual activity ---------------------------------------------------------
def test_is_unusual_true_for_a_fresh_activity() -> None:
    habit = tracker()
    seed(habit, "coding", hour=9, days=20)  # mornings
    seed(habit, "gaming", hour=22, days=9)  # evenings

    assert habit.is_unusual("gaming", now=stamp(25, 9)) is True
    assert habit.is_unusual("gaming", now=stamp(25, 22)) is False


def test_is_unusual_false_without_evidence() -> None:
    habit = tracker()
    assert habit.is_unusual("anything", now=BASE) is False

    seed(habit, "coding", hour=9, days=2)
    assert habit.is_unusual("never-seen", now=BASE) is False


def test_is_unusual_false_for_the_routine_activity() -> None:
    habit = tracker()
    seed(habit, "coding", hour=9, days=20)
    assert habit.is_unusual("coding", now=stamp(22, 9)) is False


# -- activity cardinality -----------------------------------------------------
def test_activity_cap_folds_into_other() -> None:
    habit = tracker()
    for index in range(MAX_ACTIVITIES + 12):
        habit.observe(f"app{index}", at=stamp(2 + index % 20, 9 + index % 10))

    status = habit.status()
    assert status["activities"] <= MAX_ACTIVITIES
    assert habit.profile(now=stamp(22, 20)).top_activity != ""


def test_blank_activity_becomes_other() -> None:
    habit = tracker()
    for _ in range(9):
        habit.observe("   ", at=stamp(3, 9))
    assert habit.profile(now=stamp(3, 10)).top_activity == OTHER


# -- persistence --------------------------------------------------------------
def test_state_round_trip_preserves_the_profile() -> None:
    habit = tracker()
    seed(habit, "coding", hour=9, days=12)
    seed(habit, "gaming", hour=22, days=12)

    restored = HabitTracker.from_state(habit.to_state(), clock=FakeClock(stamp(20, 9)))
    before = habit.profile(now=stamp(20, 9)).as_payload()
    after = restored.profile(now=stamp(20, 9)).as_payload()

    assert after == before
    assert restored.predict(now=stamp(20, 9)) is not None


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"version": 2, "observations": []},
        {"version": 1},
        {"version": 1, "observations": "nope"},
        {"version": 1, "observations": [[BASE]]},
        {"version": 1, "observations": [["soon", "coding"]]},
        {"version": 1, "observations": [[BASE, 7]]},
        {"version": 1, "observations": [[BASE, "coding"]], "half_life_days": 0},
    ],
)
def test_from_state_rejects_malformed_input(state: dict[str, object]) -> None:
    with pytest.raises((ValueError, TypeError)):
        HabitTracker.from_state(state)


# -- housekeeping -------------------------------------------------------------
@pytest.mark.parametrize("kwargs", [{"half_life_days": 0}, {"min_samples": 0}])
def test_invalid_constructor_arguments(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        HabitTracker(**kwargs)  # type: ignore[arg-type]


def test_payloads_are_json_safe() -> None:
    habit = tracker()
    seed(habit, "coding", days=9)
    profile = habit.profile(now=stamp(11, 9))
    guess = habit.predict(now=stamp(11, 9))

    assert guess is not None
    json.dumps(profile.as_payload())
    json.dumps(guess.as_payload())
    assert set(guess.as_payload()) == {"activity", "hour", "probability", "sample_count"}
    assert json.loads(json.dumps(habit.status()))["activities"] == 1


def test_five_thousand_observations_stay_fast() -> None:
    habit = tracker()
    started = time.perf_counter()
    for index in range(5_000):
        habit.observe(f"app{index % 20}", at=BASE + index * 600)
    profile = habit.profile(now=BASE + 5_000 * 600)
    guess = habit.predict(now=BASE + 5_000 * 600)
    elapsed = time.perf_counter() - started

    assert profile.samples == 5_000
    assert guess is not None
    assert elapsed < 5.0


def test_reset_clears_everything() -> None:
    habit = tracker()
    seed(habit, "coding", days=10)
    habit.reset()
    assert habit.profile(now=BASE).samples == 0
    assert habit.status()["activities"] == 0
