"""Focus tracking: window samples in, uninterrupted work out.

The desktop telemetry layer already reports *what* is focused. This module answers
the question the proactive engine actually cares about: **is now a good moment to
interrupt him?**

It is deliberately separate from :mod:`vision_desktop.telemetry` and from
:mod:`core.proactive`:

* telemetry classifies a single window; this module accrues history over time;
* the proactive engine decides *what* to say; this module says whether to stay
  quiet, and how quiet.

Three ideas carry the whole design:

1. **A session** is one uninterrupted run in a single app. A title change inside
   the same app (a new browser tab, a new file) is *not* a session boundary; an
   app change is.
2. **Fragmentation** is the number of app switches inside a trailing window,
   normalised against a ceiling. It recovers by itself once you settle down,
   because old switches expire.
3. **An interruption budget** converts both numbers into a small integer the
   orchestrator can apply without knowing anything about windows.

Everything is synchronous, clock-injected and I/O-free, so the whole policy is
testable with a fake clock and no Windows.

Known limits, stated plainly: this cannot see how productive the work actually was
(typing, reading, thinking all look identical), it treats every app change as a
switch even when two windows belong to the same task, and it has no concept of
"meeting" or "call" beyond the app name.
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

__all__ = ["IDLE_APPS", "FocusSession", "FocusSnapshot", "FocusTracker"]

#: App names that mean "nobody is in front of a window right now". Compared
#: case-insensitively after stripping whitespace.
IDLE_APPS: frozenset[str] = frozenset({"", "unknown", "idle", "none", "desktop", "lockapp"})

#: How many completed sessions are retained for inspection. A full working day
#: produces a few hundred; the bound keeps a forgotten process from growing.
_SESSION_HISTORY = 256


@dataclass(frozen=True, slots=True)
class FocusSession:
    """One uninterrupted run in a single application."""

    app: str
    title: str
    started_at: float
    ended_at: float
    seconds: float
    switches: int

    def as_payload(self) -> dict[str, object]:
        return {
            "app": self.app,
            "title": self.title,
            "started_at": round(self.started_at, 3),
            "ended_at": round(self.ended_at, 3),
            "seconds": round(self.seconds, 3),
            "switches": self.switches,
        }


@dataclass(frozen=True, slots=True)
class FocusSnapshot:
    """The current answer to "should she interrupt?"."""

    app: str
    title: str
    seconds: float
    switches: int
    fragmentation: float
    deep_work: bool
    interruption_budget: int
    activity: str

    def as_payload(self) -> dict[str, object]:
        return {
            "app": self.app,
            "title": self.title,
            "seconds": round(self.seconds, 3),
            "switches": self.switches,
            "fragmentation": round(self.fragmentation, 4),
            "deep_work": self.deep_work,
            "interruption_budget": self.interruption_budget,
            "activity": self.activity,
        }


class FocusTracker:
    """Accrue window samples into sessions, fragmentation and a budget.

    Args:
        clock: monotonic source; inject a fake in tests.
        deep_work_seconds: an uninterrupted run at least this long counts as deep
            work *if* fragmentation is also low (1500 s = 25 minutes).
        window_s: trailing window used for switch counting (900 s = 15 minutes).
        max_switches: switch count that saturates fragmentation at 1.0.

    Budget table (also what :attr:`FocusSnapshot.interruption_budget` returns):

    ==============================  ======  =====================================
    situation                       budget  meaning
    ==============================  ======  =====================================
    deep work, settled                  0    say nothing; log it for later
    busy, fragmented (>= 0.5)           1    one short line at most
    busy, settled (< 0.5)               2    normal conversation is fine
    idle / nothing observed yet         3    she may start something
    ==============================  ======  =====================================
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        deep_work_seconds: float = 1500.0,
        window_s: float = 900.0,
        max_switches: int = 12,
    ) -> None:
        if deep_work_seconds <= 0:
            raise ValueError("deep_work_seconds must be positive")
        if window_s <= 0:
            raise ValueError("window_s must be positive")
        if max_switches <= 0:
            raise ValueError("max_switches must be positive")

        self._clock = clock
        self._deep_work_seconds = float(deep_work_seconds)
        self._window_s = float(window_s)
        self._max_switches = int(max_switches)

        self._app = ""
        self._title = ""
        self._since: float | None = None
        self._switches: deque[float] = deque()
        self._sessions: deque[FocusSession] = deque(maxlen=_SESSION_HISTORY)
        self._observed = False

    # -- public API ---------------------------------------------------------
    def observe(self, app: str, title: str = "", *, now: float | None = None) -> FocusSnapshot:
        """Record one window sample and return the resulting snapshot.

        Repeated samples of the same app are idempotent: they extend the current
        session instead of manufacturing a switch. A sample with an empty or
        unknown app closes the current session.
        """

        when = self._stamp(now)
        name = (app or "").strip()
        self._observed = True

        if self._is_idle(name):
            self._close(when)
            self._app = ""
            self._title = ""
            self._since = None
            self._prune(when)
            return self.snapshot(now=when)

        if not self._app:
            # First app since idle: a new run, but not a "switch" — he was not
            # looking at anything else a moment ago.
            self._app = name
            self._title = title
            self._since = when
            self._prune(when)
            return self.snapshot(now=when)

        if name != self._app:
            self._close(when)
            self._app = name
            self._title = title
            self._since = when
            self._switches.append(when)
        else:
            # Same app: a new tab or a new file is not a distraction.
            self._title = title

        self._prune(when)
        return self.snapshot(now=when)

    def snapshot(self, *, now: float | None = None) -> FocusSnapshot:
        """Current state without recording a sample."""

        when = self._stamp(now)
        self._prune(when)
        switches = len(self._switches)
        fragmentation = min(switches / self._max_switches, 1.0)

        idle = not self._app
        seconds = 0.0 if idle or self._since is None else max(when - self._since, 0.0)

        deep_work = not idle and seconds >= self._deep_work_seconds and fragmentation <= 0.25

        if not self._observed:
            activity = "unknown"
            budget = 3
        elif idle:
            activity = "idle"
            budget = 3
        elif deep_work:
            activity = "deep_work"
            budget = 0
        else:
            activity = "busy"
            budget = 1 if fragmentation >= 0.5 else 2

        return FocusSnapshot(
            app=self._app,
            title=self._title,
            seconds=seconds,
            switches=switches,
            fragmentation=fragmentation,
            deep_work=deep_work,
            interruption_budget=budget,
            activity=activity,
        )

    def completed(self) -> tuple[FocusSession, ...]:
        """Sessions that have already ended, oldest first."""

        return tuple(self._sessions)

    def reset(self) -> None:
        """Forget everything, including history. Keeps configuration."""

        self._app = ""
        self._title = ""
        self._since = None
        self._switches.clear()
        self._sessions.clear()
        self._observed = False

    # -- internals ----------------------------------------------------------
    def _stamp(self, now: float | None) -> float:
        return float(self._clock() if now is None else now)

    @staticmethod
    def _is_idle(name: str) -> bool:
        return name.casefold() in IDLE_APPS

    def _close(self, when: float) -> None:
        if not self._app or self._since is None:
            return
        seconds = max(when - self._since, 0.0)
        if seconds <= 0:
            return
        self._sessions.append(
            FocusSession(
                app=self._app,
                title=self._title,
                started_at=self._since,
                ended_at=when,
                seconds=seconds,
                switches=len(self._switches),
            )
        )

    def _prune(self, now: float) -> None:
        cutoff = now - self._window_s
        while self._switches and self._switches[0] < cutoff:
            self._switches.popleft()
