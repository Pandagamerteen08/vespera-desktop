"""Tests for the private mood journal."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from brain.journal import MAX_CHARS, MAX_LINES, JournalEntry, MoodJournal

DAY = 86_400.0


class FakeClock:
    """A monotonic stand-in for ``time.time``."""

    def __init__(self, now: float = 1_767_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def _day(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%Y-%m-%d")


def _journal(tmp_path: Path, clock: FakeClock, **kwargs: object) -> MoodJournal:
    return MoodJournal(tmp_path / "journal.jsonl", clock=clock, **kwargs)


def _lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_first_write_creates_the_file_and_returns_the_entry(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)

    entry = journal.write(mood="warm", lines=["a quiet evening"])

    assert journal.path.exists()
    assert entry.day == _day(clock.now)
    assert entry.mood == "warm"
    assert entry.created_at == clock.now
    assert len(_lines(journal.path)) == 1


def test_parent_directories_are_created(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = MoodJournal(tmp_path / "deep" / "nested" / "journal.jsonl", clock=clock)

    journal.write(mood="tired")

    assert journal.path.exists()


def test_second_write_on_the_same_day_returns_the_existing_entry(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)

    first = journal.write(mood="warm", lines=["first"])
    clock.tick(3600)
    again = journal.write(mood="angry", lines=["second"])

    assert again == first
    assert again.mood == "warm"
    assert len(_lines(journal.path)) == 1


def test_the_next_day_appends_a_new_entry(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)

    first = journal.write(mood="warm")
    clock.tick(DAY)
    second = journal.write(mood="teasing")

    assert second.day != first.day
    assert len(_lines(journal.path)) == 2


def test_entries_are_newest_first(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    days = []
    for mood in ("warm", "teasing", "sharp"):
        days.append(journal.write(mood=mood).day)
        clock.tick(DAY)

    rows = journal.entries()

    assert [row.mood for row in rows] == ["sharp", "teasing", "warm"]
    assert [row.day for row in rows] == list(reversed(days))


def test_entries_limit_and_zero(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    for _ in range(3):
        journal.write(mood="warm")
        clock.tick(DAY)

    assert len(journal.entries(limit=2)) == 2
    assert journal.entries(limit=0) == ()


def test_for_day_lookup(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    entry = journal.write(mood="warm")

    assert journal.for_day(entry.day) == entry
    assert journal.for_day("1999-01-01") is None
    assert journal.for_day("") is None


def test_a_torn_trailing_line_is_ignored(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    entry = journal.write(mood="warm")
    with journal.path.open("a", encoding="utf-8") as handle:
        handle.write('{"day": "2026-12-0')

    assert journal.entries()[0] == entry


def test_unparseable_lines_are_skipped(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    journal.write(mood="warm")
    existing = journal.path.read_text(encoding="utf-8")
    payload = json.dumps({"day": "2026-01-02", "mood": "sharp", "created_at": clock.now - DAY})
    journal.path.write_text(
        existing + "not json at all\n" + payload + "\n" + json.dumps([1, 2, 3]) + "\n",
        encoding="utf-8",
    )

    rows = journal.entries()

    assert [row.mood for row in rows] == ["warm", "sharp"]


def test_prune_keeps_the_newest_entries(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock, max_entries=2)
    for mood in ("warm", "teasing", "sharp", "devoted"):
        journal.write(mood=mood)
        clock.tick(DAY)

    dropped = journal.prune()

    assert dropped == 2
    assert [row.mood for row in journal.entries()] == ["devoted", "sharp"]
    assert len(_lines(journal.path)) == 2


def test_prune_is_a_no_op_below_the_cap(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock, max_entries=5)
    journal.write(mood="warm")

    assert journal.prune() == 0
    assert len(_lines(journal.path)) == 1


def test_digest_when_there_is_nothing_yet(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())

    text = journal.digest()

    assert "No entries yet." in text
    assert text.startswith("## Mood journal")


def test_digest_lists_recent_days(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    journal.write(mood="warm", highlights=["shipped the docs"])
    clock.tick(DAY)
    journal.write(mood="teasing", highlights=["he called me cute"])

    text = journal.digest(days=7)

    assert "2 entries across 7 days." in text
    assert "shipped the docs" in text
    assert "he called me cute" in text


def test_digest_uses_the_singular_for_one_entry(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())
    journal.write(mood="warm")

    assert "1 entry across 7 days." in journal.digest()


def test_digest_respects_the_window(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    journal.write(mood="warm")
    clock.tick(DAY * 5)
    journal.write(mood="sharp")

    text = journal.digest(days=1)

    assert "sharp" in text
    assert "warm" not in text


def test_lines_and_highlights_are_sanitised(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())

    entry = journal.write(
        mood="  warm   evening ",
        tone="",
        lines=["  hello   world ", "", "   ", "x" * (MAX_CHARS + 50)],
        highlights=["  a  ", "b"],
    )

    assert entry.mood == "warm evening"
    assert entry.tone == "playful"
    assert entry.lines[0] == "hello world"
    assert len(entry.lines) == 2
    assert len(entry.lines[1]) == MAX_CHARS
    assert entry.highlights == ("a", "b")


def test_item_count_is_capped(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())

    entry = journal.write(mood="warm", lines=[f"line {index}" for index in range(MAX_LINES + 20)])

    assert len(entry.lines) == MAX_LINES
    assert entry.lines[-1] == f"line {MAX_LINES - 1}"


def test_mood_and_tier_fall_back_safely(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())

    entry = journal.write(mood="", tone="  ", intimacy_tier=99)

    assert entry.mood == "neutral"
    assert entry.tone == "playful"
    assert entry.intimacy_tier == 5

    later = FakeClock(1_767_000_000.0 + DAY)
    other = MoodJournal(tmp_path / "second.jsonl", clock=later).write(
        mood="warm", intimacy_tier=-4
    )
    assert other.intimacy_tier == 0


def test_to_markdown_renders_the_entry(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())
    entry = journal.write(
        mood="warm", tone="devoted", intimacy_tier=3, lines=["quiet day"], highlights=["one"]
    )

    text = entry.to_markdown()

    assert entry.day in text
    assert "warm" in text
    assert "devoted" in text
    assert "tier 3" in text
    assert "> quiet day" in text
    assert "- one" in text


def test_to_markdown_handles_an_empty_entry() -> None:
    text = JournalEntry(day="2026-12-03", mood="neutral").to_markdown()

    assert "(nothing written down)" in text


def test_stats_reports_the_shape_of_the_journal(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = _journal(tmp_path, clock)
    journal.write(mood="warm")
    clock.tick(DAY)
    journal.write(mood="warm")

    stats = journal.stats()

    assert stats["entries"] == 2
    assert stats["days"] == 2
    assert stats["moods"] == {"warm": 2}
    assert stats["first_day"] == _day(clock.now - DAY)
    assert stats["last_day"] == _day(clock.now)
    assert stats["bytes"] > 0


def test_unicode_round_trips_through_the_file(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())
    journal.write(mood="照れ", lines=["好きって言えない"], highlights=["今日は楽しかった"])

    raw = journal.path.read_text(encoding="utf-8")
    entry = journal.entries()[0]

    assert "照れ" in raw
    assert entry.mood == "照れ"
    assert entry.lines == ("好きって言えない",)
    assert entry.highlights == ("今日は楽しかった",)


def test_payload_is_json_safe(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())
    entry = journal.write(mood="warm", lines=["a"], highlights=["b"])

    payload = entry.as_payload()
    encoded = json.dumps(payload)

    assert payload["lines"] == ["a"]
    assert payload["highlights"] == ["b"]
    assert json.loads(encoded)["day"] == entry.day


def test_max_entries_must_be_positive(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        MoodJournal(tmp_path / "journal.jsonl", max_entries=0)


def test_missing_file_reads_as_empty(tmp_path: Path) -> None:
    journal = _journal(tmp_path, FakeClock())

    assert journal.entries() == ()
    assert journal.stats()["entries"] == 0
    assert journal.path.exists() is False
