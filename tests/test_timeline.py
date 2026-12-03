"""Tests for important dates and callbacks."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
from pathlib import Path

import pytest

from brain.memory import MemoryStore
from brain.timeline import (
    Callback,
    DateKind,
    ImportantDate,
    TimelineKeeper,
    parse_date,
)


def _ts(year: int, month: int, day: int, hour: int = 12) -> float:
    return dt.datetime(year, month, day, hour, tzinfo=dt.UTC).timestamp()


@pytest.fixture()
def memory(tmp_path: Path):
    store = MemoryStore(tmp_path / "state.db")
    try:
        yield store
    finally:
        store.close()


def _keeper(memory: MemoryStore, moment: float) -> TimelineKeeper:
    return TimelineKeeper(memory, clock=lambda: moment)


# ---------------------------------------------------------------------------
# storage
# ---------------------------------------------------------------------------
def test_a_date_round_trips_through_the_database(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 1)
    keeper = _keeper(memory, moment)
    keeper.remember_date(
        "user",
        DateKind.BIRTHDAY,
        "my birthday",
        month=3,
        day=14,
        year=1997,
        note="chocolate cake, not vanilla",
    )

    reopened = _keeper(memory, moment).dates()

    assert len(reopened) == 1
    stored = reopened[0]
    assert stored.subject == "user"
    assert stored.kind is DateKind.BIRTHDAY
    assert stored.label == "my birthday"
    assert (stored.month, stored.day) == (3, 14)
    assert stored.year == 1997
    assert stored.note == "chocolate cake, not vanilla"


def test_the_same_date_twice_updates_instead_of_duplicating(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    keeper.remember_date("user", "birthday", "my birthday", month=3, day=14)
    keeper.remember_date("user", "birthday", "my birthday", month=3, day=14, year=1997)

    dates = keeper.dates()

    assert len(dates) == 1
    assert dates[0].year == 1997


def test_facts_that_are_not_dates_are_ignored(memory: MemoryStore) -> None:
    memory.add_fact("likes", "green tea")
    keeper = _keeper(memory, _ts(2026, 3, 1))

    assert keeper.dates() == ()


def test_dates_are_scoped_by_subject(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    keeper.remember_date("user", "birthday", "my birthday", month=3, day=14)
    keeper.remember_date("her", "ritual", "our anniversary", month=6, day=2)

    subjects = {date.subject for date in keeper.dates()}

    assert subjects == {"user", "her"}


def test_dates_are_sorted_by_calendar_day(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    keeper.remember_date("user", "deadline", "tax return", month=4, day=15)
    keeper.remember_date("user", "birthday", "my birthday", month=1, day=9)
    keeper.remember_date("user", "ritual", "movie night", month=1, day=2)

    assert [date.label for date in keeper.dates()] == ["movie night", "my birthday", "tax return"]


def test_a_label_cannot_break_the_field_separator(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    keeper.remember_date("user", "custom", "a|b", month=5, day=5, note="x|y")

    stored = keeper.dates()[0]

    assert stored.label == "a/b"
    assert stored.note == "x/y"


# ---------------------------------------------------------------------------
# validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("month", "day"),
    [(0, 1), (13, 1), (2, 30), (4, 31), (-1, 5)],
)
def test_impossible_dates_are_rejected(memory: MemoryStore, month: int, day: int) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    with pytest.raises(ValueError):
        keeper.remember_date("user", "birthday", "birthday", month=month, day=day)


def test_empty_subject_and_label_are_rejected(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    with pytest.raises(ValueError):
        keeper.remember_date("  ", "birthday", "birthday", month=3, day=1)
    with pytest.raises(ValueError):
        keeper.remember_date("user", "birthday", "   ", month=3, day=1)


def test_an_unknown_kind_is_rejected(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    with pytest.raises(ValueError):
        keeper.remember_date("user", "solstice", "party", month=6, day=21)


def test_a_silly_year_is_rejected(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    with pytest.raises(ValueError):
        keeper.remember_date("user", "birthday", "birthday", month=3, day=1, year=1200)


# ---------------------------------------------------------------------------
# parse_date
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("March 3", (3, 3, None)),
        ("Mar 3", (3, 3, None)),
        ("march 3rd", (3, 3, None)),
        ("3 March", (3, 3, None)),
        ("3rd of March", (3, 3, None)),
        ("03/03", (3, 3, None)),
        ("3/3/2027", (3, 3, 2027)),
        ("3/3/27", (3, 3, 2027)),
        ("2027-03-03", (3, 3, 2027)),
        ("March 3, 2027", (3, 3, 2027)),
        ("  december   25  ", (12, 25, None)),
    ],
)
def test_parse_date_accepts_the_common_forms(text: str, expected: tuple) -> None:
    assert parse_date(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "   ", "sometime", "Feb 30", "13/13", "2027-02-30", "March", "3"],
)
def test_parse_date_refuses_to_guess(text: str) -> None:
    assert parse_date(text) is None


# ---------------------------------------------------------------------------
# upcoming / due
# ---------------------------------------------------------------------------
def test_today_counts_as_upcoming(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    keeper.remember_date("user", "birthday", "my birthday", month=3, day=1)

    assert [(date.label, offset) for date, offset in keeper.upcoming(days=7)] == [
        ("my birthday", 0)
    ]


def test_upcoming_is_ordered_by_day_offset(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    keeper.remember_date("user", "deadline", "a deadline", month=3, day=4)
    keeper.remember_date("user", "birthday", "a birthday", month=3, day=2)
    keeper.remember_date("user", "ritual", "a film", month=3, day=6)

    offsets = [offset for _date, offset in keeper.upcoming(days=7)]

    assert offsets == [1, 3, 5]


def test_the_year_boundary_wraps(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 12, 30))
    keeper.remember_date("user", "anniversary", "new year", month=1, day=2)

    upcoming = keeper.upcoming(days=7)

    assert [(date.label, offset) for date, offset in upcoming] == [("new year", 3)]


def test_a_leap_day_is_observed_on_march_first_in_a_common_year(
    memory: MemoryStore,
) -> None:
    keeper = _keeper(memory, _ts(2027, 2, 27))
    keeper.remember_date("user", "birthday", "leap birthday", month=2, day=29)

    assert [(date.label, offset) for date, offset in keeper.upcoming(days=3)] == [
        ("leap birthday", 2)
    ]


def test_a_leap_day_lands_on_its_own_day_in_a_leap_year(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2028, 2, 28))
    keeper.remember_date("user", "birthday", "leap birthday", month=2, day=29)

    assert keeper.upcoming(days=2)[0][1] == 1


def test_due_windows(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    keeper.remember_date("user", "deadline", "today", month=3, day=1)
    keeper.remember_date("user", "deadline", "tomorrow", month=3, day=2)
    keeper.remember_date("user", "deadline", "next week", month=3, day=8)

    assert [date.label for date in keeper.due()] == ["today"]
    assert [date.label for date in keeper.due(window_days=1)] == ["today", "tomorrow"]
    assert len(keeper.due(window_days=7)) == 3


@pytest.mark.parametrize("days", [-1, 400])
def test_upcoming_rejects_absurd_windows(memory: MemoryStore, days: int) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 1))
    with pytest.raises(ValueError):
        keeper.upcoming(days=days)


# ---------------------------------------------------------------------------
# callbacks
# ---------------------------------------------------------------------------
def test_a_two_day_old_mention_is_not_a_memory(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    memory.add_episode("user", "I have a job interview", importance=0.8, now=moment - 2 * 86_400)
    keeper = _keeper(memory, moment)

    assert keeper.mention_callback("interview") is None


def test_an_old_mention_becomes_a_callback(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    memory.add_episode(
        "user",
        "I have a job interview at the design studio on Friday",
        importance=0.8,
        now=moment - 21 * 86_400,
    )
    keeper = _keeper(memory, moment)

    callback = keeper.mention_callback("interview")

    assert isinstance(callback, Callback)
    assert callback.kind == "mention"
    assert "job interview" in callback.text
    assert callback.days_ago == pytest.approx(21.0, abs=0.1)
    assert 0.5 < callback.weight <= 1.0


def test_mentions_only_come_from_the_user(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    memory.add_episode(
        "assistant", "you mentioned an interview", importance=0.9, now=moment - 30 * 86_400
    )
    keeper = _keeper(memory, moment)

    assert keeper.mention_callback("interview") is None


def test_an_unknown_topic_has_no_callback(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    memory.add_episode("user", "the weather is fine", importance=0.5, now=moment - 30 * 86_400)
    keeper = _keeper(memory, moment)

    assert keeper.mention_callback("interview") is None


def test_mention_lookback_is_bounded(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    memory.add_episode("user", "an interview long ago", importance=0.9, now=moment - 200 * 86_400)
    keeper = _keeper(memory, moment)

    assert keeper.mention_callback("interview", days=45) is None


def test_best_callback_prefers_today_over_a_mention(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    memory.add_episode("user", "an interview story", importance=0.9, now=moment - 30 * 86_400)
    keeper = _keeper(memory, moment)
    keeper.remember_date("user", "birthday", "my birthday", month=3, day=20)

    callback = keeper.best_callback()

    assert callback is not None
    assert callback.kind == "anniversary"
    assert callback.text == "Today is my birthday."
    assert callback.weight == pytest.approx(0.95)


def test_best_callback_announces_tomorrow(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    keeper = _keeper(memory, moment)
    keeper.remember_date("user", "deadline", "the tax deadline", month=3, day=21)

    callback = keeper.best_callback()

    assert callback is not None
    assert callback.text == "The tax deadline is tomorrow."
    assert callback.weight < 0.95


def test_best_callback_falls_back_to_the_strongest_mention(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    memory.add_episode("user", "a small thing", importance=0.1, now=moment - 8 * 86_400)
    memory.add_episode("user", "a big thing", importance=1.0, now=moment - 40 * 86_400)
    keeper = _keeper(memory, moment)

    callback = keeper.best_callback()

    assert callback is not None
    assert callback.kind == "mention"
    assert "a big thing" in callback.text


def test_best_callback_is_none_when_nothing_is_worth_saying(memory: MemoryStore) -> None:
    keeper = _keeper(memory, _ts(2026, 3, 20))

    assert keeper.best_callback() is None


# ---------------------------------------------------------------------------
# payloads
# ---------------------------------------------------------------------------
def test_payloads_are_json_safe(memory: MemoryStore) -> None:
    moment = _ts(2026, 3, 20)
    keeper = _keeper(memory, moment)
    date = keeper.remember_date(
        "user", "birthday", "my birthday", month=3, day=20, year=1997, note="cake"
    )
    memory.add_episode("user", "an interview", importance=0.7, now=moment - 20 * 86_400)
    callback = keeper.mention_callback("interview")

    assert json.loads(json.dumps(date.as_payload()))["kind"] == "birthday"
    assert callback is not None
    assert json.loads(json.dumps(callback.as_payload()))["kind"] == "mention"


def test_dataclasses_are_frozen() -> None:
    date = ImportantDate("user", DateKind.CUSTOM, "x", 1, 1)
    with pytest.raises(dataclasses.FrozenInstanceError):
        date.month = 2  # type: ignore[misc]
