"""Focus tracker tests: sessions, fragmentation, and the interruption budget."""

from __future__ import annotations

import json
import time

import pytest

from vision_desktop.focus import IDLE_APPS, FocusSession, FocusSnapshot, FocusTracker


class FakeClock:
    """A monotonic clock the test drives by hand."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture()
def clock() -> FakeClock:
    return FakeClock()


def tracker(clock: FakeClock, **kwargs: object) -> FocusTracker:
    return FocusTracker(clock=clock, **kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# sessions
# ---------------------------------------------------------------------------
def test_first_observation_starts_a_session(clock: FakeClock) -> None:
    focus = tracker(clock)
    snap = focus.observe("code.exe", "focus.py")

    assert isinstance(snap, FocusSnapshot)
    assert snap.app == "code.exe"
    assert snap.title == "focus.py"
    assert snap.seconds == 0.0
    assert snap.switches == 0
    assert snap.activity == "busy"
    assert focus.completed() == ()


def test_same_app_repeated_observation_is_idempotent(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe", "a.py")
    clock.tick(30)
    snap = focus.observe("code.exe", "a.py")

    assert snap.switches == 0
    assert snap.seconds == pytest.approx(30.0)


def test_title_change_does_not_split_the_session(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe", "a.py")
    clock.tick(60)
    focus.observe("code.exe", "b.py")
    clock.tick(60)
    snap = focus.observe("code.exe", "c.py")

    assert focus.completed() == ()
    assert snap.seconds == pytest.approx(120.0)
    assert snap.switches == 0


def test_app_change_emits_a_session_with_exact_boundaries(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe", "a.py")
    clock.tick(90)
    snap = focus.observe("browser.exe", "docs")

    sessions = focus.completed()
    assert len(sessions) == 1
    session = sessions[0]
    assert session.app == "code.exe"
    assert session.title == "a.py"
    assert session.started_at == pytest.approx(1000.0)
    assert session.ended_at == pytest.approx(1090.0)
    assert session.seconds == pytest.approx(90.0)
    assert session.switches == 0  # switches *before* this boundary
    assert snap.app == "browser.exe"
    assert snap.seconds == 0.0
    assert snap.switches == 1


def test_zero_length_run_is_not_recorded(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe")
    focus.observe("browser.exe")  # same instant: nothing to record

    assert focus.completed() == ()


def test_completed_sessions_are_oldest_first(clock: FakeClock) -> None:
    focus = tracker(clock)
    for app in ("a.exe", "b.exe", "c.exe"):
        focus.observe(app)
        clock.tick(10)

    apps = [session.app for session in focus.completed()]
    assert apps == ["a.exe", "b.exe"]


def test_title_is_kept_from_the_last_sample(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe", "first.py")
    clock.tick(10)
    focus.observe("code.exe", "second.py")
    clock.tick(10)
    focus.observe("browser.exe")

    assert focus.completed()[0].title == "second.py"


# ---------------------------------------------------------------------------
# deep work
# ---------------------------------------------------------------------------
def test_deep_work_after_the_threshold(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe")
    clock.tick(1499)
    assert focus.observe("code.exe").deep_work is False

    clock.tick(1)
    snap = focus.observe("code.exe")
    assert snap.deep_work is True
    assert snap.activity == "deep_work"
    assert snap.interruption_budget == 0


def test_deep_work_requires_low_fragmentation(clock: FakeClock) -> None:
    # The fragmentation guard only bites when the threshold is shorter than the
    # window (a 5-minute bar with an hour of history). That is a supported
    # configuration, so that is where the guard is tested.
    focus = tracker(clock, deep_work_seconds=300, window_s=3600)
    for index in range(7):  # six switches / 12 = 0.5: still thrashing
        focus.observe(f"app{index}.exe")
        clock.tick(5)
    focus.observe("app6.exe")
    clock.tick(400)
    snap = focus.observe("app6.exe")

    assert snap.seconds >= 300
    assert snap.fragmentation == pytest.approx(0.5)
    assert snap.deep_work is False
    assert snap.interruption_budget == 1


def test_deep_work_below_the_fragmentation_cutoff_is_allowed(clock: FakeClock) -> None:
    focus = tracker(clock, deep_work_seconds=300, window_s=3600)
    for index in range(4):  # three switches / 12 = 0.25, exactly the cutoff
        focus.observe(f"app{index}.exe")
        clock.tick(5)
    focus.observe("app3.exe")
    clock.tick(400)
    snap = focus.observe("app3.exe")

    assert snap.fragmentation == pytest.approx(0.25)
    assert snap.deep_work is True
    assert snap.interruption_budget == 0


def test_default_threshold_implies_a_quiet_window(clock: FakeClock) -> None:
    """With the shipped 1500 s / 900 s pair, a long run clears its own switches."""

    focus = tracker(clock)
    for index in range(7):
        focus.observe(f"app{index}.exe")
        clock.tick(5)
    focus.observe("app6.exe")
    clock.tick(1600)
    snap = focus.observe("app6.exe")

    assert snap.switches == 0
    assert snap.fragmentation == 0.0
    assert snap.deep_work is True


# ---------------------------------------------------------------------------
# fragmentation
# ---------------------------------------------------------------------------
def test_fragmentation_rises_with_switching(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("a.exe")
    assert focus.snapshot().fragmentation == 0.0

    for index in range(6):
        clock.tick(10)
        focus.observe(f"app{index}.exe")

    snap = focus.snapshot()
    assert snap.switches == 6
    assert snap.fragmentation == pytest.approx(0.5)
    assert snap.activity == "busy"


def test_fragmentation_saturates(clock: FakeClock) -> None:
    focus = tracker(clock)
    for index in range(30):
        clock.tick(1)
        focus.observe(f"app{index}.exe")

    assert focus.snapshot().fragmentation == 1.0


def test_fragmentation_recovers_after_the_window(clock: FakeClock) -> None:
    focus = tracker(clock)
    for index in range(7):
        clock.tick(10)
        focus.observe(f"app{index}.exe")
    assert focus.snapshot().switches == 6

    clock.tick(1000)  # past the 900 s window
    snap = focus.observe("app6.exe")
    assert snap.switches == 0
    assert snap.fragmentation == 0.0


# ---------------------------------------------------------------------------
# interruption budget
# ---------------------------------------------------------------------------
def test_budget_is_three_before_anything_is_observed(clock: FakeClock) -> None:
    snap = tracker(clock).snapshot()

    assert snap.activity == "unknown"
    assert snap.interruption_budget == 3
    assert snap.deep_work is False


def test_budget_is_three_on_an_idle_desktop(clock: FakeClock) -> None:
    focus = tracker(clock)
    snap = focus.observe("")

    assert snap.activity == "idle"
    assert snap.interruption_budget == 3
    assert snap.app == ""


def test_budget_is_two_for_a_settled_session(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe")
    clock.tick(120)
    snap = focus.observe("code.exe")

    assert snap.activity == "busy"
    assert snap.fragmentation < 0.5
    assert snap.interruption_budget == 2


def test_budget_is_one_when_fragmented(clock: FakeClock) -> None:
    focus = tracker(clock)
    for index in range(7):
        clock.tick(5)
        focus.observe(f"app{index}.exe")

    snap = focus.snapshot()
    assert snap.fragmentation >= 0.5
    assert snap.interruption_budget == 1


def test_budget_is_zero_during_deep_work(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe")
    clock.tick(2000)
    snap = focus.observe("code.exe")

    assert snap.interruption_budget == 0


# ---------------------------------------------------------------------------
# idle handling
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("name", sorted(IDLE_APPS))
def test_every_idle_name_is_treated_as_idle(clock: FakeClock, name: str) -> None:
    focus = tracker(clock)
    snap = focus.observe(name)

    assert snap.activity == "idle"
    assert snap.deep_work is False
    assert focus.completed() == ()


def test_unknown_app_never_becomes_deep_work(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("unknown")
    clock.tick(5000)
    snap = focus.observe("unknown")

    assert snap.activity == "idle"
    assert snap.deep_work is False


def test_idle_then_app_starts_a_new_session_without_a_switch(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("code.exe")
    clock.tick(100)
    focus.observe("")  # user walked away: session closes
    clock.tick(600)
    snap = focus.observe("code.exe")

    assert [session.app for session in focus.completed()] == ["code.exe"]
    assert snap.switches == 0
    assert snap.seconds == 0.0


# ---------------------------------------------------------------------------
# housekeeping
# ---------------------------------------------------------------------------
def test_snapshot_does_not_mutate_history(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("a.exe")
    clock.tick(10)
    focus.observe("b.exe")

    before = focus.completed()
    for _ in range(5):
        focus.snapshot()
    assert focus.completed() == before


def test_reset_clears_state_and_history(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("a.exe")
    clock.tick(10)
    focus.observe("b.exe")
    assert focus.completed()

    focus.reset()
    snap = focus.snapshot()

    assert focus.completed() == ()
    assert snap.activity == "unknown"
    assert snap.app == ""
    assert snap.switches == 0


def test_payloads_are_json_serialisable() -> None:
    session = FocusSession("a", "t", 1.0, 2.0, 1.0, 0)
    snapshot = FocusSnapshot("a", "t", 1.0, 0, 0.0, False, 2, "busy")

    assert set(session.as_payload()) == {
        "app",
        "title",
        "started_at",
        "ended_at",
        "seconds",
        "switches",
    }
    assert set(snapshot.as_payload()) == {
        "app",
        "title",
        "seconds",
        "switches",
        "fragmentation",
        "deep_work",
        "interruption_budget",
        "activity",
    }
    assert json.loads(json.dumps(snapshot.as_payload()))["activity"] == "busy"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"deep_work_seconds": 0},
        {"window_s": 0},
        {"max_switches": 0},
        {"deep_work_seconds": -1},
    ],
)
def test_configuration_is_validated(clock: FakeClock, kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        FocusTracker(clock=clock, **kwargs)


def test_history_is_bounded(clock: FakeClock) -> None:
    focus = tracker(clock)
    for index in range(600):
        clock.tick(1)
        focus.observe(f"app{index % 2}.exe")

    assert len(focus.completed()) == 256


def test_five_thousand_observations_are_cheap(clock: FakeClock) -> None:
    interval = 0.25
    focus = tracker(clock)
    started = time.perf_counter()
    for index in range(5000):
        clock.tick(interval)
        focus.observe(f"app{index % 3}.exe", f"window {index}")
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0, f"5000 observations took {elapsed:.3f}s"
    # Memory stays bounded by the trailing window, not by the observation count:
    # at most one retained switch per interval inside 900 s.
    assert focus.snapshot().switches <= int(900.0 / interval) + 1


def test_clock_going_backwards_never_produces_negative_time(clock: FakeClock) -> None:
    focus = tracker(clock)
    focus.observe("a.exe")
    snap = focus.observe("a.exe", now=clock.now - 5)

    assert snap.seconds == 0.0
