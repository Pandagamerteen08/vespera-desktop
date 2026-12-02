"""Typed event envelopes, priority levels and the asynchronous event bus.

Design notes
------------
* Every message on the bus is an immutable :class:`Event` carrying a type, a
  priority, the emitting subsystem, a correlation id and a UTC timestamp.
* Priority ``0`` always wins: a safety kill-switch or a voice barge-in must be
  able to jump ahead of queued telemetry, proactive thoughts and TTS frames.
* The bus is single-writer/multi-consumer within one asyncio loop. Handlers are
  awaited **sequentially per event** so ordering is deterministic; slow handlers
  are bounded by ``handler_timeout`` and never block the queue forever.
* Publishing never raises for handler failures: errors are counted, logged and
  surfaced through :attr:`EventBus.stats` for the diagnostics panel.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import itertools
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import Any

log = logging.getLogger(__name__)

Handler = Callable[["Event"], "Awaitable[None] | None"]
"""A subscriber is either a coroutine function or a plain callable."""


class Priority(IntEnum):
    """Lower value == served first."""

    SAFETY = 0
    """Kill-switch, barge-in, hard aborts."""
    USER_TURN = 1
    """Live user voice turn / transcript."""
    DESKTOP_TRIGGER = 2
    """Anti-close, window focus, media and watchdog triggers."""
    PROACTIVE = 3
    """Companion-initiated thoughts and relationship updates."""
    TELEMETRY = 4
    """Screenshots, VRAM samples, render stats — droppable under load."""


class EventType(StrEnum):
    """Canonical event names. Subsystems must publish through these constants."""

    # Safety -----------------------------------------------------------------
    SAFETY_KILL_ENGAGED = "safety.kill.engaged"
    SAFETY_KILL_RELEASED = "safety.kill.released"

    # Voice input ------------------------------------------------------------
    USER_SPEECH_START = "voice.user_speech_start"
    USER_SPEECH_END = "voice.user_speech_end"
    USER_SPEECH_PARTIAL = "voice.user_speech_partial"
    TRANSCRIPT_PARTIAL = "voice.transcript_partial"
    TRANSCRIPT_FINAL = "voice.transcript_final"

    # Assistant turn ---------------------------------------------------------
    ASSISTANT_TURN_BEGIN = "brain.turn_begin"
    ASSISTANT_TOKEN = "brain.token"
    ASSISTANT_TURN_END = "brain.turn_end"
    ASSISTANT_INTERRUPTED = "brain.turn_interrupted"

    # Speech output ----------------------------------------------------------
    TTS_SYNTHESIS_BEGIN = "voice.tts_begin"
    TTS_CHUNK = "voice.tts_chunk"
    TTS_END = "voice.tts_end"
    VISEME_FRAME = "avatar.viseme_frame"

    # Avatar -----------------------------------------------------------------
    GAZE_TARGET = "avatar.gaze_target"
    AVATAR_EXPRESSION = "avatar.expression"
    AVATAR_OUTFIT_CHANGED = "avatar.outfit_changed"
    RENDER_STATS = "avatar.render_stats"

    # Desktop / vision -------------------------------------------------------
    DESKTOP_WINDOW_FOCUS = "vision.window_focus"
    DESKTOP_PROCESS_START = "vision.process_start"
    DESKTOP_MEDIA_STATE = "vision.media_state"
    DESKTOP_GAME_ACTIVE = "vision.game_active"
    DESKTOP_CLOSE_ATTEMPT = "vision.close_attempt"
    DESKTOP_ACTION_REQUEST = "vision.action_request"
    SCREEN_FRAME = "vision.screen_frame"
    SCENE_OBSERVATION = "vision.scene_observation"

    # Proactivity / relationship --------------------------------------------
    PROACTIVE_TICK = "core.proactive_tick"
    PROACTIVE_ACTION = "core.proactive_action"
    RELATIONSHIP_INTERACTION = "core.relationship_interaction"
    RELATIONSHIP_UPDATED = "core.relationship_updated"
    MEMORY_STORED = "brain.memory_stored"
    MEMORY_RECALLED = "brain.memory_recalled"

    # Platform ---------------------------------------------------------------
    VRAM_SAMPLE = "core.vram_sample"
    PACING_CHANGED = "core.pacing_changed"
    SETTINGS_UPDATED = "core.settings_updated"
    WATCHDOG_HEARTBEAT = "watchdog.heartbeat"
    WATCHDOG_HEARTBEAT_LOST = "watchdog.heartbeat_lost"


DEFAULT_PRIORITY: Mapping[EventType, Priority] = {
    EventType.SAFETY_KILL_ENGAGED: Priority.SAFETY,
    EventType.SAFETY_KILL_RELEASED: Priority.SAFETY,
    EventType.USER_SPEECH_START: Priority.SAFETY,
    EventType.USER_SPEECH_END: Priority.USER_TURN,
    EventType.USER_SPEECH_PARTIAL: Priority.USER_TURN,
    EventType.TRANSCRIPT_PARTIAL: Priority.USER_TURN,
    EventType.TRANSCRIPT_FINAL: Priority.USER_TURN,
    EventType.ASSISTANT_TURN_BEGIN: Priority.USER_TURN,
    EventType.ASSISTANT_TOKEN: Priority.USER_TURN,
    EventType.ASSISTANT_TURN_END: Priority.USER_TURN,
    EventType.ASSISTANT_INTERRUPTED: Priority.USER_TURN,
    EventType.TTS_SYNTHESIS_BEGIN: Priority.USER_TURN,
    EventType.TTS_CHUNK: Priority.USER_TURN,
    EventType.TTS_END: Priority.USER_TURN,
    EventType.VISEME_FRAME: Priority.USER_TURN,
    EventType.DESKTOP_WINDOW_FOCUS: Priority.DESKTOP_TRIGGER,
    EventType.DESKTOP_PROCESS_START: Priority.DESKTOP_TRIGGER,
    EventType.DESKTOP_MEDIA_STATE: Priority.DESKTOP_TRIGGER,
    EventType.DESKTOP_GAME_ACTIVE: Priority.DESKTOP_TRIGGER,
    EventType.DESKTOP_CLOSE_ATTEMPT: Priority.DESKTOP_TRIGGER,
    EventType.DESKTOP_ACTION_REQUEST: Priority.DESKTOP_TRIGGER,
    EventType.WATCHDOG_HEARTBEAT: Priority.DESKTOP_TRIGGER,
    EventType.WATCHDOG_HEARTBEAT_LOST: Priority.SAFETY,
    EventType.PROACTIVE_TICK: Priority.PROACTIVE,
    EventType.PROACTIVE_ACTION: Priority.PROACTIVE,
    EventType.RELATIONSHIP_INTERACTION: Priority.PROACTIVE,
    EventType.RELATIONSHIP_UPDATED: Priority.PROACTIVE,
    EventType.AVATAR_EXPRESSION: Priority.PROACTIVE,
    EventType.AVATAR_OUTFIT_CHANGED: Priority.PROACTIVE,
    EventType.GAZE_TARGET: Priority.TELEMETRY,
    EventType.RENDER_STATS: Priority.TELEMETRY,
    EventType.SCREEN_FRAME: Priority.TELEMETRY,
    EventType.SCENE_OBSERVATION: Priority.TELEMETRY,
    EventType.VRAM_SAMPLE: Priority.TELEMETRY,
    EventType.PACING_CHANGED: Priority.TELEMETRY,
    EventType.MEMORY_STORED: Priority.TELEMETRY,
    EventType.MEMORY_RECALLED: Priority.TELEMETRY,
    EventType.SETTINGS_UPDATED: Priority.DESKTOP_TRIGGER,
}


def default_priority(event_type: EventType | str) -> Priority:
    """Return the canonical priority for ``event_type`` (PROACTIVE if unknown)."""

    try:
        key = EventType(event_type)
    except ValueError:
        return Priority.PROACTIVE
    return DEFAULT_PRIORITY.get(key, Priority.PROACTIVE)


@dataclass(frozen=True, slots=True)
class Event:
    """An immutable message envelope."""

    type: EventType
    payload: Mapping[str, Any] = field(default_factory=dict)
    priority: Priority = Priority.PROACTIVE
    source: str = "unknown"
    correlation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = field(default_factory=time.time)
    seq: int = 0
    """Monotonic publish sequence, assigned by the bus."""

    def __post_init__(self) -> None:
        object.__setattr__(self, "priority", Priority(self.priority))

    def get(self, key: str, default: Any = None) -> Any:
        return self.payload.get(key, default)

    def derive(self, event_type: EventType, **payload: Any) -> Event:
        """Create a causally-related event sharing this event's correlation id."""

        merged = dict(self.payload)
        merged.update(payload)
        return Event(
            type=event_type,
            payload=merged,
            priority=default_priority(event_type),
            source=self.source,
            correlation_id=self.correlation_id,
        )


def make_event(
    event_type: EventType | str,
    *,
    source: str,
    payload: Mapping[str, Any] | None = None,
    priority: Priority | None = None,
    correlation_id: str | None = None,
) -> Event:
    """Build an :class:`Event`, defaulting its priority from the canonical map."""

    try:
        typed = EventType(event_type)
    except ValueError as exc:  # pragma: no cover - defensive, keeps typos loud
        raise ValueError(f"unknown event type: {event_type!r}") from exc
    return Event(
        type=typed,
        payload=payload or {},
        priority=priority if priority is not None else default_priority(typed),
        source=source,
        correlation_id=correlation_id or uuid.uuid4().hex,
    )


@dataclass(frozen=True, slots=True)
class BusStats:
    published: int = 0
    dispatched: int = 0
    dropped: int = 0
    errors: int = 0
    queue_depth: int = 0
    slow_handlers: int = 0

    @property
    def healthy(self) -> bool:
        return self.errors == 0 and self.queue_depth < 256


class EventBus:
    """Priority-ordered asyncio event bus with wildcard subscriptions.

    Parameters
    ----------
    capacity:
        Maximum queued events. When full, Priority.TELEMETRY events are dropped
        first; anything more urgent blocks the publisher briefly instead of
        silently vanishing.
    handler_timeout:
        Per-handler ceiling in seconds. A timeout counts as an error but never
        stops the dispatch loop.
    history:
        Number of recently dispatched events retained for diagnostics.
    """

    STOP = "__bus.stop__"

    def __init__(
        self,
        *,
        capacity: int = 2048,
        handler_timeout: float = 5.0,
        history: int = 128,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if capacity < 8:
            raise ValueError("capacity must be >= 8")
        self._queue: asyncio.PriorityQueue[tuple[int, int, Event]] = asyncio.PriorityQueue(
            maxsize=capacity
        )
        self._subs: dict[EventType | str, list[Handler]] = {}
        self._sequence = itertools.count(1)
        self._handler_timeout = handler_timeout
        self._clock = clock
        self._history: deque[Event] = deque(maxlen=history)
        self._waiters: list[tuple[EventType | str, Callable[[Event], bool], asyncio.Future[Event]]] = []
        self._running = False
        self._published = 0
        self._dispatched = 0
        self._dropped = 0
        self._errors = 0
        self._slow = 0

    # -- subscription -------------------------------------------------------
    def subscribe(self, event_type: EventType | str | Iterable[EventType | str], handler: Handler) -> Callable[[], None]:
        """Subscribe ``handler`` to one or many event types, or ``"*"`` for all.

        Returns an idempotent unsubscribe callable.
        """

        types = (
            [event_type]
            if isinstance(event_type, (EventType, str))
            else list(event_type)
        )
        for item in types:
            key: EventType | str = item if item == "*" else EventType(item)
            self._subs.setdefault(key, []).append(handler)

        def unsubscribe() -> None:
            for item in types:
                key = item if item == "*" else EventType(item)
                with contextlib.suppress(KeyError, ValueError):
                    self._subs[key].remove(handler)

        return unsubscribe

    def subscriber_count(self, event_type: EventType | str | None = None) -> int:
        if event_type is None:
            return sum(len(v) for v in self._subs.values())
        key: EventType | str = event_type if event_type == "*" else EventType(event_type)
        return len(self._subs.get(key, ()))

    # -- publishing ---------------------------------------------------------
    async def publish(self, event: Event) -> int:
        """Queue ``event`` and return its sequence number."""

        event = Event(
            type=event.type,
            payload=event.payload,
            priority=event.priority,
            source=event.source,
            correlation_id=event.correlation_id,
            ts=event.ts,
            seq=next(self._sequence),
        )
        self._published += 1
        if self._queue.full() and event.priority >= Priority.TELEMETRY:
            self._dropped += 1
            log.debug("dropped telemetry event %s (queue full)", event.type)
            return event.seq
        await self._queue.put((int(event.priority), event.seq, event))
        return event.seq

    def publish_nowait(self, event: Event) -> int | None:
        """Best-effort publish for synchronous contexts (hotkeys, Win32 callbacks)."""

        event = Event(
            type=event.type,
            payload=event.payload,
            priority=event.priority,
            source=event.source,
            correlation_id=event.correlation_id,
            ts=event.ts,
            seq=next(self._sequence),
        )
        self._published += 1
        try:
            self._queue.put_nowait((int(event.priority), event.seq, event))
        except asyncio.QueueFull:
            self._dropped += 1
            log.warning("event bus full, dropped %s", event.type)
            return None
        return event.seq

    # -- dispatch -----------------------------------------------------------
    async def _dispatch(self, event: Event) -> int:
        handlers: list[Handler] = []
        handlers.extend(self._subs.get(event.type, ()))
        handlers.extend(self._subs.get("*", ()))
        for handler in tuple(handlers):
            started = self._clock()
            try:
                result = handler(event)
                if inspect.isawaitable(result):
                    await asyncio.wait_for(result, self._handler_timeout)
            except TimeoutError:
                self._errors += 1
                self._slow += 1
                log.error("handler %r timed out on %s", getattr(handler, "__qualname__", handler), event.type)
            except asyncio.CancelledError:
                raise
            except Exception:
                self._errors += 1
                log.exception("handler %r failed on %s", getattr(handler, "__qualname__", handler), event.type)
            finally:
                elapsed = self._clock() - started
                if elapsed > self._handler_timeout / 2:
                    self._slow += 1
        self._dispatched += 1
        self._history.append(event)
        self._resolve_waiters(event)
        return event.seq

    async def run(self) -> None:
        """Consume events until :meth:`stop` is called."""

        self._running = True
        try:
            while self._running:
                _, _, event = await self._queue.get()
                try:
                    if event.type == self.STOP:  # type: ignore[comparison-overlap]
                        return
                    await self._dispatch(event)
                finally:
                    self._queue.task_done()
        finally:
            self._running = False

    async def stop(self) -> None:
        self._running = False
        if not self._queue.full():
            self._queue.put_nowait((-1, 0, Event(type=self.STOP, source="bus")))  # type: ignore[arg-type]

    async def drain(self, *, limit: int = 10_000) -> int:
        """Dispatch everything currently queued, awaiting handlers. Returns count."""

        processed = 0
        while processed < limit:
            try:
                _, _, event = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            try:
                if event.type != self.STOP:  # type: ignore[comparison-overlap]
                    await self._dispatch(event)
            finally:
                self._queue.task_done()
            processed += 1
        return processed

    # -- awaiting specific events -------------------------------------------
    async def wait_for(
        self,
        event_type: EventType | str,
        *,
        predicate: Callable[[Event], bool] | None = None,
        timeout: float | None = None,  # noqa: ASYNC109 - delegates to asyncio.wait_for
    ) -> Event:
        """Await the next matching event. Raises ``asyncio.TimeoutError`` if late."""

        loop = asyncio.get_running_loop()
        future: asyncio.Future[Event] = loop.create_future()
        key: EventType | str = event_type if event_type == "*" else EventType(event_type)
        entry = (key, predicate or (lambda _e: True), future)
        self._waiters.append(entry)
        try:
            if timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout)
        finally:
            if entry in self._waiters:
                self._waiters.remove(entry)

    def _resolve_waiters(self, event: Event) -> None:
        for entry in tuple(self._waiters):
            key, predicate, future = entry
            if future.done():
                continue
            if key != "*" and key != event.type:
                continue
            try:
                if not predicate(event):
                    continue
            except Exception:  # pragma: no cover - predicate bugs must not kill the bus
                log.exception("wait_for predicate failed")
                continue
            future.set_result(event)

    # -- diagnostics --------------------------------------------------------
    @property
    def history(self) -> tuple[Event, ...]:
        return tuple(self._history)

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    def stats(self) -> BusStats:
        return BusStats(
            published=self._published,
            dispatched=self._dispatched,
            dropped=self._dropped,
            errors=self._errors,
            queue_depth=self._queue.qsize(),
            slow_handlers=self._slow,
        )
