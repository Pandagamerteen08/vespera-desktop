"""Important dates and callbacks: the part of memory that has a calendar.

Two things make a companion feel like she was paying attention rather than
replaying a script:

* she knows that your birthday is in four days, and that you told her three weeks
  ago you had a job interview;
* she can bring either of them up herself, at a moment that is worth it.

This module turns the memory store into that. Dates are stored as ordinary facts
with a namespaced predicate (``date:birthday``) so no schema change is needed and
a date survives a restart, a backup and a restore like any other memory. The
object field carries the month/day plus the label, the year (optional, only used
for "three years since") and a note.

Design limits, stated rather than hidden:

* a date is a fixed point in the year, not an instant, so there is no timezone
  handling — a birthday is the same day wherever you are;
* a February 29 date is observed on March 1 in a non-leap year, which is the
  convention most calendars use;
* callbacks are phrased from constants, not generated text: the wording is
  predictable, testable and never invents a fact;
* a "callback" is only returned when it is old enough to be a memory (seven days)
  and recent enough to be relevant (the caller's window).
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from brain.memory import Episode, Fact, MemoryStore

__all__ = [
    "Callback",
    "DateKind",
    "ImportantDate",
    "TimelineKeeper",
    "parse_date",
]

#: Facts written by this module are namespaced so a plain fact never collides.
PREDICATE_PREFIX = "date:"

#: Field separator inside a fact object. User text is cleaned of it before use.
FIELD_SEP = "|"

#: A callback younger than this is "a minute ago", not a memory.
MIN_MENTION_AGE_DAYS = 7.0

#: Beyond this age a mention is history, not a callback.
MAX_MENTION_AGE_DAYS = 60.0

_MONTH_NAMES = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_ISO = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_SLASH = re.compile(r"^(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?$")
_MONTH_FIRST = re.compile(r"^([A-Za-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?$")
_DAY_FIRST = re.compile(r"^(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]+)\.?(?:,?\s*(\d{4}))?$")


class DateKind(StrEnum):
    """What kind of recurring date this is."""

    BIRTHDAY = "birthday"
    ANNIVERSARY = "anniversary"
    DEADLINE = "deadline"
    RITUAL = "ritual"
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class ImportantDate:
    subject: str
    kind: DateKind
    label: str
    month: int
    day: int
    year: int | None = None
    note: str = ""

    def as_payload(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "kind": str(self.kind),
            "label": self.label,
            "month": self.month,
            "day": self.day,
            "year": self.year,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class Callback:
    text: str
    kind: str
    weight: float
    days_ago: float | None = None
    episode_id: int | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "text": self.text,
            "kind": self.kind,
            "weight": self.weight,
            "days_ago": self.days_ago,
            "episode_id": self.episode_id,
        }


def _normalise_year(value: int) -> int:
    """Two-digit years follow the POSIX window: 69-99 are 1900s, 00-68 are 2000s."""

    if value >= 100:
        return value
    return 2000 + value if value <= 68 else 1900 + value


def _valid(month: int, day: int) -> bool:
    if not 1 <= month <= 12:
        return False
    return 1 <= day <= calendar.monthrange(2024, month)[1]


def parse_date(text: str) -> tuple[int, int, int | None] | None:
    """Parse a human date into ``(month, day, year|None)``.

    Accepts ``March 3``, ``Mar 3``, ``3 March``, ``03/03``, ``3/3/2027`` and
    ``2027-03-03``. Returns ``None`` rather than guessing: an unparseable or
    impossible date (``Feb 30``) is not worth a silent default.
    """

    body = " ".join(str(text).split()).strip().strip(",")
    if not body:
        return None

    iso = _ISO.match(body)
    if iso:
        year, month, day = (int(part) for part in iso.groups())
        return (month, day, year) if _valid(month, day) else None

    slash = _SLASH.match(body)
    if slash:
        month, day = int(slash.group(1)), int(slash.group(2))
        year = _normalise_year(int(slash.group(3))) if slash.group(3) else None
        return (month, day, year) if _valid(month, day) else None

    month_first = _MONTH_FIRST.match(body)
    if month_first:
        month = _MONTH_NAMES.get(month_first.group(1).lower().rstrip("."))
        if month is None:
            return None
        day = int(month_first.group(2))
        year = _normalise_year(int(month_first.group(3))) if month_first.group(3) else None
        return (month, day, year) if _valid(month, day) else None

    day_first = _DAY_FIRST.match(body)
    if day_first:
        month = _MONTH_NAMES.get(day_first.group(2).lower().rstrip("."))
        if month is None:
            return None
        day = int(day_first.group(1))
        year = _normalise_year(int(day_first.group(3))) if day_first.group(3) else None
        return (month, day, year) if _valid(month, day) else None

    return None


def _clean(value: str, field: str) -> str:
    text = str(value).strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    return text.replace(FIELD_SEP, "/")


def _encode(date: ImportantDate) -> str:
    year = f"{date.year:04d}" if date.year is not None else ""
    return FIELD_SEP.join(
        (f"{date.month:02d}-{date.day:02d}", date.label, year, date.note)
    )


def _decode(fact: Fact) -> ImportantDate | None:
    head, _sep, rest = fact.object.partition(FIELD_SEP)
    try:
        month_text, day_text = head.split("-", 1)
        month, day = int(month_text), int(day_text)
    except ValueError:
        return None
    if not _valid(month, day):
        return None
    fields = rest.split(FIELD_SEP) if rest else []
    label = fields[0] if fields and fields[0] else "a date"
    year = int(fields[1]) if len(fields) > 1 and fields[1].isdigit() else None
    note = fields[2] if len(fields) > 2 else ""
    raw_kind = fact.predicate[len(PREDICATE_PREFIX) :]
    try:
        kind = DateKind(raw_kind)
    except ValueError:
        kind = DateKind.CUSTOM
    return ImportantDate(
        subject=fact.subject,
        kind=kind,
        label=label,
        month=month,
        day=day,
        year=year,
        note=note,
    )


def _phrase_age(days: float) -> str:
    if days < 10:
        return "a week ago"
    if days < 18:
        return "a couple of weeks ago"
    if days < 28:
        return "a few weeks ago"
    if days < 60:
        return "a month ago"
    return "a couple of months ago"


def _snippet(text: str, limit: int = 90) -> str:
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


class TimelineKeeper:
    """Recurring dates and callbacks, persisted through :class:`MemoryStore`."""

    def __init__(self, memory: MemoryStore, *, clock: Callable[[], float] = time.time) -> None:
        self.memory = memory
        self._clock = clock

    # -- dates --------------------------------------------------------------
    def remember_date(
        self,
        subject: str,
        kind: DateKind | str,
        label: str,
        *,
        month: int,
        day: int,
        year: int | None = None,
        note: str = "",
    ) -> ImportantDate:
        """Store (or update) one recurring date and return it."""

        try:
            resolved = kind if isinstance(kind, DateKind) else DateKind(str(kind))
        except ValueError as exc:
            raise ValueError(
                f"unknown date kind {kind!r}; expected one of "
                f"{[member.value for member in DateKind]}"
            ) from exc
        subject_text = _clean(subject, "subject")
        label_text = _clean(label, "label")
        if not _valid(int(month), int(day)):
            raise ValueError(f"invalid date {month!r}/{day!r}")
        if year is not None and not 1900 <= int(year) <= 2200:
            raise ValueError("year must be between 1900 and 2200")

        date = ImportantDate(
            subject=subject_text,
            kind=resolved,
            label=label_text,
            month=int(month),
            day=int(day),
            year=int(year) if year is not None else None,
            note=str(note).replace(FIELD_SEP, "/").strip(),
        )
        self.memory.add_fact(
            f"{PREDICATE_PREFIX}{resolved}",
            _encode(date),
            subject=subject_text,
            confidence=0.9,
            now=self._clock(),
        )
        return date

    def dates(self) -> tuple[ImportantDate, ...]:
        """Every stored date, ordered by month, day and label."""

        # One date per label: re-stating a date with a corrected year or note
        # supersedes the older row in this view. The facts table keeps the older row
        # on disk, which is deliberate — the store is append-only and a wrong date
        # is better diagnosed than silently deleted.
        rows = [
            fact for fact in self.memory.facts(limit=1000) if fact.predicate.startswith(PREDICATE_PREFIX)
        ]
        # Confidence first, then the newest write; the id breaks a same-second tie so
        # the result never depends on SQLite's row order.
        rows.sort(key=lambda fact: (fact.confidence, fact.ts, fact.id), reverse=True)
        latest: dict[tuple[str, DateKind, str], ImportantDate] = {}
        for fact in rows:
            decoded = _decode(fact)
            if decoded is None:
                continue
            latest.setdefault((decoded.subject, decoded.kind, decoded.label.lower()), decoded)
        return tuple(
            sorted(
                latest.values(), key=lambda item: (item.month, item.day, item.label.lower())
            )
        )

    def upcoming(
        self, *, days: int = 7, now: float | None = None
    ) -> tuple[tuple[ImportantDate, int], ...]:
        """Dates falling on the next ``days`` days, inclusive of today."""

        if days < 0 or days > 366:
            raise ValueError("days must be between 0 and 366")
        today = self._today(now)
        by_day: dict[tuple[int, int], list[ImportantDate]] = {}
        for date in self.dates():
            by_day.setdefault((date.month, date.day), []).append(date)

        hits: list[tuple[ImportantDate, int]] = []
        for offset in range(days + 1):
            day = today + dt.timedelta(days=offset)
            keys = [(day.month, day.day)]
            if (day.month, day.day) == (3, 1) and not calendar.isleap(day.year):
                # A February 29 birthday is observed on March 1 in a common year.
                keys.append((2, 29))
            for key in keys:
                for date in by_day.get(key, ()):
                    hits.append((date, offset))
        hits.sort(key=lambda item: (item[1], item[0].label.lower(), item[0].subject.lower()))
        return tuple(hits)

    def due(self, *, now: float | None = None, window_days: int = 0) -> tuple[ImportantDate, ...]:
        """Dates inside a short window: 0 today, 1 today or tomorrow."""

        return tuple(
            date for date, offset in self.upcoming(days=window_days, now=now) if offset <= window_days
        )

    # -- callbacks ----------------------------------------------------------
    def mention_callback(
        self, topic: str, *, days: int = 45, now: float | None = None
    ) -> Callback | None:
        """The best older thing the user said about ``topic``, or ``None``."""

        needle = _clean(topic, "topic")
        if days <= 0:
            raise ValueError("days must be positive")
        moment = self._clock() if now is None else float(now)

        best: Callback | None = None
        for episode in self.memory.search_text(needle, limit=40):
            candidate = self._mention_from(episode, moment=moment, max_age=float(days))
            if candidate is None:
                continue
            if best is None or (candidate.weight, -float(candidate.days_ago or 0.0)) > (
                best.weight,
                -float(best.days_ago or 0.0),
            ):
                best = candidate
        return best

    def best_callback(self, *, now: float | None = None) -> Callback | None:
        """An anniversary first, then the strongest old mention, else ``None``."""

        moment = self._clock() if now is None else float(now)
        for date, offset in self.upcoming(days=1, now=moment):
            if offset == 0:
                return Callback(
                    text=f"Today is {date.label}.",
                    kind="anniversary",
                    weight=0.95,
                    days_ago=0.0,
                )
            return Callback(
                text=f"{date.label[:1].upper()}{date.label[1:]} is tomorrow.",
                kind="anniversary",
                weight=0.8,
                days_ago=1.0,
            )

        best: Callback | None = None
        for episode in self.memory.search_text("", limit=60):
            candidate = self._mention_from(episode, moment=moment, max_age=MAX_MENTION_AGE_DAYS)
            if candidate is None:
                continue
            if best is None or candidate.weight > best.weight:
                best = candidate
        return best

    # -- internals ----------------------------------------------------------
    def _mention_from(
        self, episode: Episode, *, moment: float, max_age: float
    ) -> Callback | None:
        if episode.role != "user":
            return None
        age_days = (moment - float(episode.ts)) / 86_400
        if age_days < MIN_MENTION_AGE_DAYS or age_days > max_age:
            return None
        weight = min(1.0, 0.35 + 0.005 * age_days + 0.25 * float(episode.importance))
        return Callback(
            text=f"You told me {_phrase_age(age_days)}: “{_snippet(episode.text)}”",
            kind="mention",
            weight=round(weight, 3),
            days_ago=round(age_days, 1),
            episode_id=episode.id,
        )

    def _today(self, now: float | None) -> dt.date:
        return dt.date.fromtimestamp(self._clock() if now is None else float(now))
