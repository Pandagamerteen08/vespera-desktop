"""Time-sliced local Vision-Language Model analysis.

The VLM is the most expensive thing Vespera owns on an 8 GB laptop GPU: a ~1.3 GB
burst on top of an already-full LLM/STT/TTS residency. This module therefore:

* throttles (minimum interval between scans, single-flight),
* acquires GPU residency through a *caller-supplied* async context manager so the
  core VRAM scheduler owns the eviction policy,
* hard-caps the burst duration and the per-call timeout,
* refuses to touch the screen when the user disabled screen vision,
* degrades to a low-confidence text summary when a small model emits prose
  instead of JSON.

No third-party imports and no Windows calls happen at import time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Protocol

from core.events import EventType, make_event
from core.permissions import Permissions

from .capture import Frame

log = logging.getLogger(__name__)

OBSERVATION_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "required": ["summary", "activity", "confidence"],
    "properties": {
        "summary": {"type": "string", "maxLength": 400},
        "app": {"type": "string", "maxLength": 64},
        "activity": {"type": "string", "maxLength": 200},
        "user_mood": {"type": "string", "maxLength": 48},
        "notable": {"type": "array", "items": {"type": "string", "maxLength": 120}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}

DEFAULT_QUESTION = (
    "In one or two sentences, describe what the user is doing on this Windows desktop. "
    "Name the app if you recognise it, then the activity. Do not guess private content."
)

DEFAULT_OBSERVATION: Mapping[str, Any] = {
    "summary": "",
    "app": "",
    "activity": "",
    "user_mood": "",
    "notable": [],
    "confidence": 0.0,
}


def build_scene_prompt(question: str = DEFAULT_QUESTION) -> str:
    """Prompt template with an explicit JSON contract for small local models."""

    return (
        f"{question}\n\n"
        "Reply with ONLY a JSON object using exactly these keys:\n"
        '  "summary": short sentence,\n'
        '  "app": application name or "",\n'
        '  "activity": what the user is doing,\n'
        '  "user_mood": neutral | focused | frustrated | relaxed | excited | tired | unknown,\n'
        '  "notable": array of at most 3 short strings,\n'
        '  "confidence": number between 0 and 1.\n'
        "Never include personal data, passwords, messages or file paths."
    )


@dataclass(frozen=True, slots=True)
class SceneObservation:
    """Validated, bounded interpretation of one screen frame."""

    summary: str
    app_guess: str = ""
    activity: str = ""
    user_mood_guess: str = ""
    notable: tuple[str, ...] = ()
    confidence: float = 0.0
    raw: Mapping[str, Any] = field(default_factory=dict)
    ts: float = field(default_factory=time.time)
    sequence: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "summary": self.summary,
            "app_guess": self.app_guess,
            "activity": self.activity,
            "user_mood_guess": self.user_mood_guess,
            "notable": list(self.notable),
            "confidence": self.confidence,
            "ts": self.ts,
            "sequence": self.sequence,
        }

    def to_event(self) -> Any:
        return make_event(
            EventType.SCENE_OBSERVATION,
            source="vision.vlm",
            payload=self.as_dict(),
        )


@dataclass(frozen=True, slots=True)
class VLMRequest:
    frame: Frame
    question: str
    schema: Mapping[str, Any]
    max_tokens: int = 256


class VLMBackend(Protocol):
    """Inference backend: takes a frame + question, returns raw model text."""

    async def infer(self, request: VLMRequest) -> str: ...

    async def close(self) -> None: ...


class MockVLM:
    """Deterministic backend for tests and offline development."""

    def __init__(
        self,
        responses: Iterable[str] | str | None = None,
        *,
        delay_s: float = 0.0,
        fail_with: Exception | None = None,
        default_response: str = json.dumps(DEFAULT_OBSERVATION),
    ) -> None:
        if isinstance(responses, str):
            responses = [responses]
        self._responses: deque[str] = deque(responses or [])
        self._default_response = default_response
        self.delay_s = delay_s
        self.fail_with = fail_with
        self.requests: list[VLMRequest] = []
        self.closed = False

    async def infer(self, request: VLMRequest) -> str:
        self.requests.append(request)
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        if self.fail_with is not None:
            raise self.fail_with
        if self._responses:
            return self._responses.popleft()
        return self._default_response

    async def close(self) -> None:
        self.closed = True


_JSON_START = re.compile(r"\{")
_CODE_FENCE = re.compile(r"```(?:json)?\s*|\s*```", re.IGNORECASE)


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Return the first decodable JSON object embedded in ``text``.

    Tolerates markdown fences, leading prose, trailing commentary and multiple
    candidate braces. Returns ``None`` for truncated or absent JSON.
    """

    if not text or "{" not in text:
        return None
    decoder = json.JSONDecoder()
    for match in _JSON_START.finditer(text):
        start = match.start()
        try:
            candidate, _end = decoder.raw_decode(text[start:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            return candidate
    return None


def _as_str(value: object, limit: int) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        value = ", ".join(str(item) for item in value[:3])
    text = " ".join(str(value).split())
    return text[:limit]


def _as_confidence(value: object) -> float:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.4
    return max(0.0, min(1.0, number))


def _as_notable(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items: list[object] = [value]
    elif isinstance(value, (list, tuple, set)):
        items = list(value)
    else:
        items = [value]
    result: list[str] = []
    for item in items[:8]:
        text = _as_str(item, 120)
        if text:
            result.append(text)
    return tuple(result)


def _clean_prose(text: str) -> str:
    stripped = _CODE_FENCE.sub(" ", text or "").strip()
    return _as_str(stripped, 400)


def parse_observation(
    text: str,
    *,
    sequence: int = 0,
    now: float | None = None,
) -> SceneObservation:
    """Parse model output into a clamped :class:`SceneObservation`."""

    payload = extract_json_object(text or "")
    if payload is None:
        return SceneObservation(
            summary=_clean_prose(text),
            confidence=0.15 if (text or "").strip() else 0.0,
            ts=time.time() if now is None else now,
            sequence=sequence,
        )

    summary = _as_str(payload.get("summary") or payload.get("description"), 400)
    app_guess = _as_str(payload.get("app") or payload.get("app_guess"), 64)
    activity = _as_str(payload.get("activity") or payload.get("action"), 200)
    mood = _as_str(payload.get("user_mood") or payload.get("mood"), 48)
    notable = _as_notable(payload.get("notable") or payload.get("notable_events"))
    confidence = _as_confidence(payload.get("confidence", 0.4))
    if not summary and not activity and not app_guess:
        confidence = min(confidence, 0.1)
    return SceneObservation(
        summary=summary,
        app_guess=app_guess,
        activity=activity,
        user_mood_guess=mood,
        notable=notable,
        confidence=confidence,
        raw=dict(payload),
        ts=time.time() if now is None else now,
        sequence=sequence,
    )


class VLMAnalyzer:
    """Single-flight, throttled, VRAM-budgeted screen understanding."""

    def __init__(
        self,
        backend: VLMBackend,
        *,
        vram_burst: Callable[[], AbstractAsyncContextManager[Any]] | None = None,
        permissions: Permissions | None = None,
        bus: object | None = None,
        min_interval_s: float = 8.0,
        timeout_s: float = 7.0,
        max_burst_s: float = 1.8,
        clock: Callable[[], float] = time.monotonic,
        question: str = DEFAULT_QUESTION,
    ) -> None:
        if min_interval_s < 0:
            raise ValueError("min_interval_s must be >= 0")
        if timeout_s <= 0 or max_burst_s <= 0:
            raise ValueError("timeouts must be > 0")
        self.backend = backend
        self.permissions = permissions or Permissions()
        self._vram_burst = vram_burst
        self._bus = bus
        self.min_interval_s = min_interval_s
        self.timeout_s = timeout_s
        self.max_burst_s = max_burst_s
        self._clock = clock
        self._question = question
        self._lock = asyncio.Lock()
        self._last_started: float | None = None
        self._counts: dict[str, int] = {
            "analysed": 0,
            "skipped_throttled": 0,
            "skipped_busy": 0,
            "skipped_permission": 0,
            "timeouts": 0,
            "failed": 0,
        }

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    @property
    def stats(self) -> dict[str, int]:
        return dict(self._counts)

    def _publish(self, observation: SceneObservation) -> None:
        bus = self._bus
        if bus is None or not hasattr(bus, "publish_nowait"):
            return
        try:
            bus.publish_nowait(observation.to_event())  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - never fail a scan over telemetry
            log.debug("failed to publish observation", exc_info=True)

    async def _infer(self, request: VLMRequest) -> str:
        budget = min(self.timeout_s, self.max_burst_s)

        async def _call() -> str:
            if self._vram_burst is None:
                return await self.backend.infer(request)
            async with self._vram_burst():
                return await self.backend.infer(request)

        # The VRAM burst is held for the whole inference, but never longer than
        # max_burst_s: an overrun releases the GPU even if the model keeps going.
        return await asyncio.wait_for(_call(), timeout=budget)

    async def analyse(
        self,
        frame: Frame | None,
        *,
        question: str | None = None,
        force: bool = False,
        now: float | None = None,
    ) -> SceneObservation | None:
        """Analyse one frame, or return ``None`` when suppressed/busy/failed."""

        if not self.permissions.screen_vision:
            self._counts["skipped_permission"] += 1
            return None
        if frame is None:
            self._counts["failed"] += 1
            return None
        moment = self._clock() if now is None else now
        if (
            not force
            and self._last_started is not None
            and (moment - self._last_started) < self.min_interval_s
        ):
            self._counts["skipped_throttled"] += 1
            return None
        if self._lock.locked():
            self._counts["skipped_busy"] += 1
            return None

        async with self._lock:
            self._last_started = self._clock() if now is None else now
            request = VLMRequest(
                frame=frame,
                question=question or self._question,
                schema=OBSERVATION_SCHEMA,
            )
            try:
                text = await self._infer(request)
            except TimeoutError:
                self._counts["timeouts"] += 1
                log.debug("VLM scan timed out after %.2fs", min(self.timeout_s, self.max_burst_s))
                return None
            except asyncio.CancelledError:
                raise
            except Exception:
                self._counts["failed"] += 1
                log.exception("VLM inference failed")
                return None
            observation = parse_observation(text, sequence=frame.sequence)
            self._counts["analysed"] += 1
            self._publish(observation)
            return observation

    async def close(self) -> None:
        await self.backend.close()
