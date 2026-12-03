"""Her private mood journal: one short entry per local day, in her own voice.

The journal is deliberately the least clever thing in the repository. It is an
append-only JSONL file on the local disk, one line per calendar day, written when
the nightly maintenance pass runs. It has no schema migration, no database, no
network path and no way to lose yesterday because today failed.

What is guaranteed:

* a second write on the same local day **returns the existing entry** instead of
  appending, so restarting the core twice in an evening cannot flood the file;
* the day boundary comes from the injected clock and the local timezone, because
  "what happened today" is a human question, not a UTC one;
* a torn or hand-edited line is skipped on read, never raised: a journal that
  cannot be read is useless, and a journal that crashes the companion is worse;
* pruning rewrites through a temporary file and ``os.replace``, so an interrupted
  prune leaves the original file intact;
* text is sanitised (whitespace collapsed, empties dropped, capped at 40 items of
  400 characters) so a runaway summary cannot bloat the file.

What is *not* guaranteed:

* entries are not encrypted and sit next to the memory database — this protects
  against forgetting, not against someone with access to the disk;
* there is no de-duplication of near-identical entries across days;
* nothing here summarises: the caller decides what the day was worth writing.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

__all__ = ["JournalEntry", "MoodJournal"]

MAX_LINES = 40
MAX_CHARS = 400
MAX_TIER = 5


def _one_line(value: object, *, limit: int = 80, fallback: str = "") -> str:
    text = " ".join(str(value).split())
    if not text:
        return fallback
    return text[:limit]


def _clean(items: Sequence[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for item in items:
        text = " ".join(str(item).split())
        if not text:
            continue
        cleaned.append(text[:MAX_CHARS])
        if len(cleaned) >= MAX_LINES:
            break
    return tuple(cleaned)


@dataclass(frozen=True, slots=True)
class JournalEntry:
    """One day of the journal, already sanitised."""

    day: str
    mood: str
    tone: str = "playful"
    intimacy_tier: int = 0
    lines: tuple[str, ...] = ()
    highlights: tuple[str, ...] = ()
    created_at: float = 0.0

    def as_payload(self) -> dict[str, object]:
        return {
            "day": self.day,
            "mood": self.mood,
            "tone": self.tone,
            "intimacy_tier": self.intimacy_tier,
            "lines": list(self.lines),
            "highlights": list(self.highlights),
            "created_at": self.created_at,
        }

    def to_markdown(self) -> str:
        heading = f"### {self.day} — {self.mood} ({self.tone}, tier {self.intimacy_tier})"
        body = [f"> {line}" for line in self.lines] or ["> (nothing written down)"]
        parts = [heading, "", *body]
        if self.highlights:
            parts.append("")
            parts.extend(f"- {item}" for item in self.highlights)
        return "\n".join(parts)


def _entry_from_payload(payload: object) -> JournalEntry | None:
    if not isinstance(payload, dict):
        return None
    day = _one_line(payload.get("day"), limit=10)
    mood = _one_line(payload.get("mood"), limit=40)
    if not day or not mood:
        return None
    try:
        tier = int(payload.get("intimacy_tier", 0) or 0)
        created = float(payload.get("created_at", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    lines = payload.get("lines") or []
    highlights = payload.get("highlights") or []
    if not isinstance(lines, list) or not isinstance(highlights, list):
        return None
    return JournalEntry(
        day=day,
        mood=mood,
        tone=_one_line(payload.get("tone"), limit=24, fallback="playful"),
        intimacy_tier=max(0, min(MAX_TIER, tier)),
        lines=_clean([str(item) for item in lines]),
        highlights=_clean([str(item) for item in highlights]),
        created_at=created,
    )


class MoodJournal:
    """Append-only daily journal backed by one JSONL file."""

    def __init__(
        self,
        path: Path,
        *,
        clock: Callable[[], float] = time.time,
        max_entries: int = 400,
    ) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be at least 1")
        self.path = Path(path)
        self.max_entries = int(max_entries)
        self._clock = clock

    # -- writing ------------------------------------------------------------
    def write(
        self,
        *,
        mood: str,
        tone: str = "playful",
        intimacy_tier: int = 0,
        lines: Sequence[str] = (),
        highlights: Sequence[str] = (),
    ) -> JournalEntry:
        """Write today's entry, or return the one already written today."""

        now = float(self._clock())
        day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
        existing = self.for_day(day)
        if existing is not None:
            return existing

        entry = JournalEntry(
            day=day,
            mood=_one_line(mood, limit=40, fallback="neutral"),
            tone=_one_line(tone, limit=24, fallback="playful"),
            intimacy_tier=max(0, min(MAX_TIER, int(intimacy_tier))),
            lines=_clean(lines),
            highlights=_clean(highlights),
            created_at=now,
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry.as_payload(), ensure_ascii=False) + "\n")
        return entry

    # -- reading ------------------------------------------------------------
    def _read(self) -> list[JournalEntry]:
        if not self.path.exists():
            return []
        entries: list[JournalEntry] = []
        with self.path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                text = line.strip()
                if not text:
                    continue
                try:
                    payload = json.loads(text)
                except (json.JSONDecodeError, ValueError):
                    continue
                entry = _entry_from_payload(payload)
                if entry is not None:
                    entries.append(entry)
        return entries

    def entries(self, limit: int = 10) -> tuple[JournalEntry, ...]:
        """Newest first."""

        if limit <= 0:
            return ()
        rows = self._read()
        rows.sort(key=lambda entry: (entry.created_at, entry.day), reverse=True)
        return tuple(rows[:limit])

    def for_day(self, day: str) -> JournalEntry | None:
        wanted = _one_line(day, limit=10)
        if not wanted:
            return None
        matches = [entry for entry in self._read() if entry.day == wanted]
        if not matches:
            return None
        return max(matches, key=lambda entry: entry.created_at)

    def digest(self, *, days: int = 7, now: float | None = None) -> str:
        """A short Markdown digest of the last ``days`` of journal."""

        moment = float(self._clock()) if now is None else float(now)
        span = max(1, int(days))
        cutoff = moment - span * 86400.0
        rows = [entry for entry in self._read() if entry.created_at >= cutoff]
        rows.sort(key=lambda entry: (entry.created_at, entry.day))
        if not rows:
            return f"## Mood journal — last {span} days\n\nNo entries yet."

        blocks = [f"## Mood journal — last {span} days", ""]
        for entry in rows:
            note = f"- **{entry.day}** · {entry.mood} (tier {entry.intimacy_tier})"
            if entry.highlights:
                note += " — " + "; ".join(entry.highlights[:3])
            blocks.append(note)
        blocks += ["", f"{len(rows)} entr{'y' if len(rows) == 1 else 'ies'} across {span} days."]
        return "\n".join(blocks)

    def stats(self) -> dict[str, object]:
        rows = self._read()
        days = sorted({entry.day for entry in rows})
        moods: dict[str, int] = {}
        for entry in rows:
            moods[entry.mood] = moods.get(entry.mood, 0) + 1
        return {
            "path": str(self.path),
            "entries": len(rows),
            "days": len(days),
            "first_day": days[0] if days else None,
            "last_day": days[-1] if days else None,
            "moods": moods,
            "bytes": self.path.stat().st_size if self.path.exists() else 0,
        }

    # -- maintenance --------------------------------------------------------
    def prune(self) -> int:
        """Keep the newest ``max_entries`` days; returns how many were dropped."""

        rows = self._read()
        if len(rows) <= self.max_entries:
            return 0
        rows.sort(key=lambda entry: (entry.created_at, entry.day), reverse=True)
        kept = sorted(rows[: self.max_entries], key=lambda entry: (entry.created_at, entry.day))
        dropped = len(rows) - len(kept)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle_fd, temp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".journal-", suffix=".tmp"
        )
        try:
            with os.fdopen(handle_fd, "w", encoding="utf-8") as handle:
                for entry in kept:
                    handle.write(json.dumps(entry.as_payload(), ensure_ascii=False) + "\n")
            os.replace(temp_name, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
            raise
        return dropped
