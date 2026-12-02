"""Tests for session accounting and maintenance cadence."""

from __future__ import annotations

from core.session import MaintenanceDecider, SessionTracker


class Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_session_counts_turns_and_characters() -> None:
    clock = Clock()
    session = SessionTracker(clock=clock)
    session.begin_user_turn("hello there, Vespera")
    session.end_assistant_turn(emotion="tsundere")
    session.begin_user_turn("how are you?")
    session.end_assistant_turn(emotion="playful")
    summary = session.summary()
    assert summary["turns"] == 4
    assert summary["user_turns"] == 2
    assert summary["assistant_turns"] == 2
    assert summary["avg_user_chars"] == 16.0
    assert summary["top_emotions"] == {"tsundere": 1, "playful": 1}


def test_idle_and_duration_follow_the_clock() -> None:
    clock = Clock(1000.0)
    session = SessionTracker(clock=clock)
    clock.now = 1060.0
    assert session.idle_seconds == 60.0
    assert session.duration_minutes == 1.0


def test_interruptions_and_proactive_are_counted() -> None:
    session = SessionTracker(clock=Clock())
    session.record_interruption()
    session.record_proactive("idle_remark")
    summary = session.summary()
    assert summary["interruptions"] == 1
    assert summary["proactive_actions"] == 1
    assert "proactive:idle_remark" in summary["top_emotions"]


def test_reset_starts_a_new_session() -> None:
    clock = Clock(1000.0)
    session = SessionTracker(clock=clock)
    original_id = session.session_id
    session.begin_user_turn("hi")
    clock.now = 5000.0
    session.reset()
    assert session.session_id != original_id
    assert session.user_turns == 0
    assert session.started_at == 5000.0


def test_reset_can_keep_the_session_id() -> None:
    session = SessionTracker(clock=Clock())
    original_id = session.session_id
    session.begin_user_turn("hi")
    session.reset(new_session=False)
    assert session.session_id == original_id
    assert session.turns == 0


def test_end_assistant_turn_can_flag_interruption() -> None:
    session = SessionTracker(clock=Clock())
    session.end_assistant_turn(emotion="annoyed", interrupted=True)
    assert session.interruptions == 1
    assert session.assistant_turns == 1


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------
def test_summarize_when_episode_threshold_reached() -> None:
    decider = MaintenanceDecider(min_episodes=12)
    assert decider.should_summarize(12, now=100.0, last_summary_at=None) is True
    assert decider.should_summarize(5, now=100.0, last_summary_at=None) is False


def test_summarize_on_interval_with_some_episodes() -> None:
    decider = MaintenanceDecider(min_episodes=12, max_interval_s=3600)
    assert decider.should_summarize(3, now=5000.0, last_summary_at=1000.0) is True
    assert decider.should_summarize(3, now=2000.0, last_summary_at=1000.0) is False
    assert decider.should_summarize(0, now=9000.0, last_summary_at=1000.0) is False


def test_prune_only_after_interval_or_explicit() -> None:
    decider = MaintenanceDecider(prune_interval_s=86_400)
    assert decider.should_prune(now=100.0, last_prune_at=None) is False
    assert decider.should_prune(now=1000.0, last_prune_at=100.0) is False
    assert decider.should_prune(now=100_000.0, last_prune_at=100.0) is True
