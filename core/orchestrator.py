"""Vespera orchestrator — the single process that owns all subsystems.

Responsibilities:

* own the event bus and start/stop every long-running task;
* keep the relationship ledger, memory and VRAM budget consistent;
* turn one user transcript into one in-character reply (prompt -> local LLM ->
  structured envelope -> memory -> TTS/visemes);
* run the proactive tick and the watchdog heartbeat;
* expose a diagnostics snapshot for the right-click menu.

Heavy subsystems (voice, vision, avatar host) are attached opportunistically:
missing optional dependencies degrade to a logged ``unavailable`` status instead
of crashing the companion.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import inspect
import json
import logging
import signal
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from brain.affect import Affect, AffectAnalyzer, InteractionHint
from brain.grammar import REPLY_ENVELOPE_SCHEMA, normalize, reply_grammar, validate
from brain.habits import HabitTracker
from brain.journal import JournalEntry, MoodJournal
from brain.llm import ChatMessage, LLMBackend, LLMRequest, MockLLMBackend
from brain.memory import MemoryStore
from brain.prompt import PromptContext, system_message
from brain.summarizer import LLMSummarizer, summarize_and_store
from brain.timeline import Callback, TimelineKeeper
from core.config import (
    ConfigError,
    HardwareProfile,
    RuntimeConfig,
    detect_tier,
    load_profile,
    load_runtime_config,
)
from core.dashboard import DashboardServer
from core.events import EventBus, EventType, make_event
from core.interrupts import InterruptController, InterruptionRecord
from core.logging import configure_logging, correlation_scope, new_correlation_id
from core.menu import MenuController, MenuResult
from core.pacing import FramePacingGovernor
from core.permissions import Permissions
from core.proactive import ProactiveContext, ProactiveEngine, ProactiveIntent
from core.relationship import Interaction, RelationshipSnapshot, RelationshipStateMachine
from core.router import ActionRouter
from core.session import MaintenanceDecider, SessionTracker
from core.settings import SettingsStore
from core.user_actions import register_user_actions
from core.vram import ModelSpec, VRAMScheduler, VRAMSnapshot
from vision_desktop.actions import ActionRegistry
from vision_desktop.focus import FocusSnapshot, FocusTracker
from voice.activation import VoiceActivationFlow
from voice.wakeword import WakeResult, WakeWordGate

log = logging.getLogger(__name__)

DEFAULT_SESSION_TICK_S = 15.0
DEFAULT_HEARTBEAT_S = 0.5


# ---------------------------------------------------------------------------
# Reply envelope
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ReplyEnvelope:
    reply: str
    emotion: str = "neutral"
    language: str = "en"
    intensity: float = 0.5
    memory: tuple[str, ...] = ()
    want_screen: bool = False
    parsed: bool = False
    raw: str = ""

    def as_payload(self) -> dict[str, Any]:
        return {
            "reply": self.reply,
            "emotion": self.emotion,
            "language": self.language,
            "intensity": self.intensity,
            "memory": list(self.memory),
            "want_screen": self.want_screen,
        }


def _first_json_object(text: str) -> dict[str, Any] | None:
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            return candidate
    return None


def parse_reply(text: str, *, default_language: str = "en") -> ReplyEnvelope:
    """Parse the model's JSON envelope, falling back to plain prose."""

    raw = text or ""
    payload = _first_json_object(raw)
    if payload is None:
        cleaned = " ".join(raw.replace("```", " ").split())
        return ReplyEnvelope(reply=cleaned, language=default_language, parsed=False, raw=raw)

    errors = validate(payload, REPLY_ENVELOPE_SCHEMA)
    if errors:
        log.debug("reply envelope schema issues: %s", errors)
    normalized = normalize(payload, REPLY_ENVELOPE_SCHEMA)
    reply = str(normalized.get("reply", "")).strip()
    if not reply:
        cleaned = " ".join(raw.replace("```", " ").split())
        return ReplyEnvelope(reply=cleaned, language=default_language, parsed=False, raw=raw)

    memory_items = normalized.get("memory") or []
    if not isinstance(memory_items, list):
        memory_items = []
    language = str(normalized.get("language") or default_language).lower()[:8]
    return ReplyEnvelope(
        reply=reply,
        emotion=str(normalized.get("emotion") or "neutral"),
        language=language or default_language,
        intensity=float(normalized.get("intensity", 0.5)),
        memory=tuple(str(item)[:200] for item in memory_items if str(item).strip()),
        want_screen=bool(normalized.get("want_screen", False)),
        parsed=True,
        raw=raw,
    )


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
@dataclass(slots=True)
class SubsystemStatus:
    name: str
    state: str  # ready | degraded | unavailable | disabled
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "state": self.state, "detail": self.detail}


class VesperaCore:
    """The local companion process."""

    def __init__(
        self,
        *,
        runtime: RuntimeConfig | None = None,
        profile: HardwareProfile | None = None,
        llm: LLMBackend | None = None,
        memory: MemoryStore | None = None,
        bus: EventBus | None = None,
        clock: Callable[[], float] | None = None,
        system_ram_gb: float = 16.0,
        vram_total_mb: float = 8192.0,
        data_dir: str | Path | None = None,
        settings: SettingsStore | None = None,
        settings_path: str | Path | None = None,
        avatar_runtime: Any | None = None,
        voice_runtime: Any | None = None,
        vision_runtime: Any | None = None,
        overlay_transport: Any | None = None,
        enable_runtime_loops: bool = False,
        collect_optional_subsystems: bool = True,
        heartbeat_interval_s: float = DEFAULT_HEARTBEAT_S,
        proactive_interval_s: float = DEFAULT_SESSION_TICK_S,
        dashboard: bool = False,
    ) -> None:
        import time as _time

        self._clock = clock or _time.time
        self._monotonic = _time.monotonic
        base_runtime = runtime or load_runtime_config()
        if settings is not None:
            self.settings = settings
        elif settings_path is not None or collect_optional_subsystems:
            self.settings = SettingsStore(
                settings_path or Path(base_runtime.core.data_dir) / "settings.json",
                base=base_runtime,
                clock=self._clock,
            )
        else:
            self.settings = None
        self.runtime = self.settings.to_runtime() if self.settings is not None else base_runtime
        tier = self.runtime.core.hardware_tier
        if tier == "auto":
            tier = detect_tier(system_ram_gb=system_ram_gb, vram_mb=vram_total_mb)
        self.profile = profile or load_profile(tier)

        self.bus = bus or EventBus()
        self.subsystems: list[SubsystemStatus] = []
        self._tasks: list[asyncio.Task[Any]] = []
        self._stop_event = asyncio.Event()
        self._started = False
        self._enable_runtime_loops = bool(enable_runtime_loops)
        self.overlay_transport = overlay_transport
        self.overlay_server: Any | None = None
        self.mobile_server: Any | None = None
        self.avatar_runtime = avatar_runtime
        self.voice_runtime = voice_runtime
        self.vision_runtime = vision_runtime
        self.menu: MenuController | None = None
        self.router = ActionRouter(self.runtime.permissions, clock=self._clock)
        self.session = SessionTracker(clock=self._clock)
        self.maintenance = MaintenanceDecider()
        self._interrupt_subscribed = False
        self._runtime_tasks: list[asyncio.Task[Any]] = []
        self._owns_memory = memory is None
        self.memory = memory or self._open_memory(data_dir)

        # --- GPU budget -----------------------------------------------------
        self.vram = VRAMScheduler(
            ceiling_mb=self.profile.vram_ceiling_mb,
            physical_mb=self.profile.vram_total_mb,
            ddr5_pool_mb=self.profile.ddr5_model_pool_mb,
            bus=self.bus,
            clock=self._monotonic,
        )
        self._register_models()

        # --- pacing ---------------------------------------------------------
        self.pacing = FramePacingGovernor(
            default_fps=self.runtime.avatar.fps,
            downshift_fps=self.profile.render.downshift_fps,
            fps_options=tuple(self.profile.render.fps_options),
            mode="adaptive",
            bus=self.bus,
            clock=self._monotonic,
        )

        # --- persona --------------------------------------------------------
        self.relationship = self._load_relationship()
        self.permissions: Permissions = self.runtime.permissions
        self.interrupts = InterruptController(bus=self.bus, clock=self._clock)
        self.proactive = ProactiveEngine(clock=self._clock, seed=17)
        self._last_user_turn = self._clock()
        self._session_started = self._clock()
        self._last_proactive: ProactiveIntent | None = None
        self._last_interruption: InterruptionRecord | None = None

        # --- interpretation ------------------------------------------------
        # Three small readers that look at the person rather than the machine:
        # what he said (affect), whether he addressed her (wake phrase) and what
        # he is doing (focus). None of them is allowed to decide anything on its
        # own; they only annotate a turn or adjust an existing gate.
        self.affect = AffectAnalyzer()
        self.wake_word = WakeWordGate()
        self.focus = FocusTracker(clock=self._monotonic)
        self._last_affect: Affect | None = None
        self._last_wake: WakeResult | None = None
        self._focus_subscribed = False

        # --- companion depth -----------------------------------------------
        # A life between turns: dates that matter, a private journal, the
        # routines she has learned, and the window in which she is listening.
        self._data_dir = Path(data_dir) if data_dir is not None else Path(
            self.runtime.core.data_dir
        )
        self.timeline = TimelineKeeper(self.memory, clock=self._clock)
        self.journal = MoodJournal(self._data_dir / "journal.jsonl", clock=self._clock)
        self.habits = HabitTracker(clock=self._clock)
        self.activation = VoiceActivationFlow()
        self.dashboard: DashboardServer | None = None
        self._dashboard_enabled = bool(dashboard)
        self._last_callback: Callback | None = None
        self.actions = ActionRegistry()
        self.user_action_count = 0

        # --- language model ------------------------------------------------
        self.llm: LLMBackend = llm or MockLLMBackend(
            '{"reply": "I am here. The local model is not installed yet, so I am '
            'answering from the fallback voice.", "emotion": "neutral", '
            '"language": "en", "intensity": 0.3, "memory": [], "want_screen": false}'
        )
        if isinstance(self.llm, MockLLMBackend):
            self.subsystems.append(
                SubsystemStatus(
                    "brain_llm",
                    "degraded",
                    "no local model loaded; using deterministic fallback replies",
                )
            )
        else:
            self.subsystems.append(SubsystemStatus("brain_llm", "ready", self.llm.name))

        self._conversation: list[ChatMessage] = []
        self._history_limit = 12
        self.heartbeat_interval_s = heartbeat_interval_s
        self.proactive_interval_s = proactive_interval_s

        if collect_optional_subsystems:
            self._attach_optional_subsystems()
        self._wire_runtime_layer()
        self._register_user_actions()

    # -- construction helpers ----------------------------------------------
    def _register_models(self) -> None:
        models = self.profile.models
        plan: list[tuple[str, str, int, int, bool, bool]] = [
            # name, role, vram, priority, offloadable, resident
            ("avatar_3d", "avatar_3d", self.profile.residency("avatar_3d")[1], 0, False, True),
            ("brain_llm", "brain_llm", models["llm"].min_vram_mb, 1, True, True),
            ("voice_stt", "voice_stt", models["stt"].min_vram_mb, 2, True, True),
            ("voice_tts", "voice_tts", models["tts"].min_vram_mb, 3, True, True),
            ("vision_vlm", "vision_vlm", models["vlm"].min_vram_mb, 2, True, False),
            ("embeddings_vad", "embeddings_vad", 0, 0, False, True),
        ]
        for name, role, vram_mb, priority, offloadable, resident in plan:
            try:
                self.vram.register(
                    ModelSpec(
                        name=name,
                        role=role,
                        vram_mb=vram_mb,
                        priority=priority,
                        offloadable=offloadable,
                        pinned=(priority == 0),
                    ),
                    resident=resident,
                )
            except Exception as exc:  # VRAMExhausted or duplicate
                log.warning("could not register %s residency: %s", name, exc)

    def _open_memory(self, data_dir: str | Path | None) -> MemoryStore:
        base = Path(data_dir) if data_dir is not None else Path(self.runtime.core.data_dir)
        base.mkdir(parents=True, exist_ok=True)
        return MemoryStore(base / "vespera_state.db")

    def _load_relationship(self) -> RelationshipStateMachine:
        raw = self.memory.meta("relationship_state")
        if not raw:
            return RelationshipStateMachine(clock=self._clock)
        try:
            return RelationshipStateMachine.from_state(json.loads(raw), clock=self._clock)
        except (ValueError, TypeError, json.JSONDecodeError):
            log.exception("relationship state corrupt; starting a fresh ledger")
            return RelationshipStateMachine(clock=self._clock)

    def _attach_optional_subsystems(self) -> None:
        try:  # avatar host bridge -------------------------------------------------
            from avatar_3d.expressions import ExpressionController
            from avatar_3d.overlay import (
                InMemoryOverlayTransport,
                OverlayController,
                OverlaySettings,
            )
            from avatar_3d.wardrobe import WardrobeController

            self.overlay_transport = InMemoryOverlayTransport()
            self.overlay = OverlayController(
                OverlaySettings(
                    fps=self.runtime.avatar.fps,
                    resolution=self.runtime.avatar.resolution,
                    always_on_top=self.runtime.avatar.always_on_top,
                    click_through=self.runtime.avatar.click_through,
                    scale=self.runtime.avatar.scale,
                ),
                transport=self.overlay_transport,
            )
            self.expressions = ExpressionController(clock=self._monotonic)
            self.wardrobe = WardrobeController(tier=self.relationship.intimacy_tier)
            self.subsystems.append(
                SubsystemStatus("avatar_3d", "degraded", "renderer host not started (headless)")
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("avatar layer unavailable: %s", exc)
            self.subsystems.append(SubsystemStatus("avatar_3d", "unavailable", str(exc)))

        try:  # antics + kill-switch ---------------------------------------------
            from vision_desktop.antics import AnticsEngine
            from vision_desktop.killswitch import KillSwitch

            self.killswitch = KillSwitch(bus=self.bus)
            self.antics = AnticsEngine(
                bus=self.bus,
                killswitch=self.killswitch,
                language=self.runtime.voice.primary_language,
            )
            self.subsystems.append(
                SubsystemStatus("vision_desktop", "degraded", "Win32 capture/hotkey not started")
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("vision layer unavailable: %s", exc)
            self.subsystems.append(SubsystemStatus("vision_desktop", "unavailable", str(exc)))

        try:  # speech synthesis -------------------------------------------------
            from voice.tts import XTTSAdapter

            self.tts = XTTSAdapter()
            state = "ready" if self.tts.available else "unavailable"
            self.subsystems.append(
                SubsystemStatus("voice_tts", state, "XTTS-v2 adapter")
            )
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("TTS layer unavailable: %s", exc)
            self.subsystems.append(SubsystemStatus("voice_tts", "unavailable", str(exc)))

        try:
            from voice.audio_session import NullMediaController

            self.media = NullMediaController()
            self.subsystems.append(
                SubsystemStatus("voice_audio", "degraded", "GSMTC session not opened")
            )
        except Exception as exc:  # pragma: no cover - defensive
            self.subsystems.append(SubsystemStatus("voice_audio", "unavailable", str(exc)))

    # -- runtime wiring -----------------------------------------------------
    def _wire_runtime_layer(self) -> None:
        """Attach routers, the menu, settings subscriptions and runtime loops."""

        if self.avatar_runtime is None and getattr(self, "expressions", None) is not None:
            overlay = getattr(self, "overlay", None)
            if overlay is not None:
                try:
                    from core.avatar_runtime import AvatarRuntime

                    self.avatar_runtime = AvatarRuntime(
                        self.expressions,
                        overlay,
                        pacing=self.pacing,
                        wardrobe=getattr(self, "wardrobe", None),
                        bus=self.bus,
                        clock=self._monotonic,
                        target_fps=self.runtime.avatar.fps,
                    )
                    self.subsystems.append(
                        SubsystemStatus("avatar_runtime", "ready", "frame pump constructed")
                    )
                except Exception as exc:  # pragma: no cover - defensive
                    log.warning("avatar runtime unavailable: %s", exc)
                    self.subsystems.append(SubsystemStatus("avatar_runtime", "unavailable", str(exc)))
        elif self.avatar_runtime is not None:
            self.subsystems.append(SubsystemStatus("avatar_runtime", "ready", "injected"))

        if self.overlay_transport is not None and getattr(self, "overlay", None) is not None:
            self.overlay.transport = self.overlay_transport

        self.router = ActionRouter(
            self.permissions,
            killswitch=getattr(self, "killswitch", None),
            bus=self.bus,
            clock=self._clock,
            speak=self._speak_text,
            notify=self._notify,
        )
        self.router.register_defaults(
            avatar=self.avatar_runtime or getattr(self, "expressions", None),
            antics=getattr(self, "antics", None),
            media=getattr(self, "media", None),
        )

        if self.settings is not None:
            self.menu = MenuController(
                self.settings,
                overlay=getattr(self, "overlay", None),
                pacing=self.pacing,
                expressions=getattr(self, "expressions", None),
                wardrobe=getattr(self, "wardrobe", None),
                router=self.router,
                killswitch=getattr(self, "killswitch", None),
                diagnostics=self.status,
                on_quit=self.request_stop,
            )
            self.settings.subscribe(self._on_settings_change)

        for name, runtime in (("voice_runtime", self.voice_runtime), ("vision_runtime", self.vision_runtime)):
            if runtime is not None:
                self.subsystems.append(SubsystemStatus(name, "ready", "injected runtime"))

    def attach_overlay_server(self, server: Any) -> None:
        """Route the host bridge through a live overlay server."""

        self.overlay_server = server
        register = getattr(server, "register_handler", None)
        if callable(register):
            register(self._schedule_host_message)
        if getattr(self, "overlay", None) is not None:
            self.overlay.transport = server
        self.subsystems.append(
            SubsystemStatus(
                "overlay_ipc",
                "ready",
                f"ws://{getattr(server, 'host', '127.0.0.1')}:{getattr(server, 'port', 8788)}",
            )
        )

    def _schedule_host_message(self, message: Mapping[str, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(self.handle_host_message(message))
        self._runtime_tasks.append(task)
        return task

    async def handle_host_message(self, message: Mapping[str, Any]) -> MenuResult | None:
        """Handle one message from the renderer host (menu input)."""

        message_type = str(message.get("type", ""))
        if message_type == "menu.open":
            if getattr(self, "overlay", None) is not None:
                self.overlay.send_menu()
            return MenuResult(True, "menu.open", "menu pushed")
        if message_type == "menu.select":
            return await self.apply_menu_item(
                str(message.get("item", "")), message.get("value")
            )
        return None

    async def apply_menu_item(self, item: str, value: Any = None) -> MenuResult:
        if self.menu is None:
            return MenuResult(False, item, "settings store is not available")
        result = await self.menu.handle(item, value)
        if result.refresh and getattr(self, "overlay", None) is not None:
            self.overlay.send_menu()
        return result

    def request_stop(self) -> None:
        self._stop_event.set()

    def _sync_runtime_from_settings(self) -> None:
        if self.settings is None:
            return
        updated = self.settings.to_runtime()
        self.runtime = updated
        self.permissions = updated.permissions
        self.router.permissions = updated.permissions
        antics = getattr(self, "antics", None)
        if antics is not None:
            antics.enabled = updated.permissions.desktop_antics
            if not updated.permissions.desktop_antics:
                antics.stand_down()
        if self.voice_runtime is not None and hasattr(self.voice_runtime, "language"):
            self.voice_runtime.language = updated.voice.primary_language

    def _on_settings_change(self, section: object, changes: Mapping[str, Any]) -> None:
        self._sync_runtime_from_settings()
        self.bus.publish_nowait(
            make_event(
                EventType.SETTINGS_UPDATED,
                source="core.orchestrator",
                payload={"section": str(section), "changes": dict(changes)},
            )
        )

    def _notify(self, message: str) -> None:
        log.info("notification: %s", message)
        self.bus.publish_nowait(
            make_event(
                EventType.PROACTIVE_ACTION,
                source="core.orchestrator",
                payload={"kind": "notification", "message": message},
            )
        )

    async def _speak_text(self, text: str) -> int:
        if self.voice_runtime is not None:
            return await self.voice_runtime.speak(text)
        return await self.speak(text)

    async def _on_interrupted(self, _event: Any) -> None:
        self.session.record_interruption()

    # -- lifecycle ----------------------------------------------------------
    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.interrupts.attach(self.bus)
        if not self._interrupt_subscribed:
            self.bus.subscribe(EventType.ASSISTANT_INTERRUPTED, self._on_interrupted)
            self._interrupt_subscribed = True
        if not self._focus_subscribed:
            self.bus.subscribe(EventType.DESKTOP_WINDOW_FOCUS, self._on_window_focus)
            self._focus_subscribed = True
        if self._enable_runtime_loops:
            if self.avatar_runtime is not None:
                self._runtime_tasks.append(
                    asyncio.create_task(self.avatar_runtime.run(), name="vespera-avatar")
                )
            if self.vision_runtime is not None:
                self._runtime_tasks.append(
                    asyncio.create_task(self.vision_runtime.run(), name="vespera-vision")
                )
        self._tasks.append(asyncio.create_task(self.bus.run(), name="vespera-bus"))
        self._tasks.append(
            asyncio.create_task(self._proactive_loop(), name="vespera-proactive")
        )
        self._tasks.append(
            asyncio.create_task(self._heartbeat_loop(), name="vespera-heartbeat")
        )
        if self._dashboard_enabled and self.dashboard is None:
            try:
                dashboard = DashboardServer(self.status, journal=self.journal)
                dashboard.start()
            except OSError:
                log.warning("dashboard unavailable; continuing without it", exc_info=True)
            else:
                self.dashboard = dashboard
                log.info("dashboard on %s", dashboard.url)
        await self.bus.publish(
            make_event(
                EventType.SETTINGS_UPDATED,
                source="core.orchestrator",
                payload={"status": "started", "tier": self.profile.tier},
            )
        )
        log.info(
            "Vespera started tier=%s bus=%s memory=%s",
            self.profile.tier,
            self.bus.stats().queue_depth,
            self.memory.stats(),
        )

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._stop_event.set()
        for runtime in (self.avatar_runtime, self.voice_runtime, self.vision_runtime):
            stop = getattr(runtime, "stop", None)
            if callable(stop):
                stop()
        cancel = getattr(self.voice_runtime, "cancel", None)
        if callable(cancel):
            cancel()
        for task in [*self._tasks, *self._runtime_tasks]:
            task.cancel()
        for task in [*self._tasks, *self._runtime_tasks]:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        self._runtime_tasks.clear()
        if self.dashboard is not None:
            self.dashboard.stop()
            self.dashboard = None
        self.interrupts.detach()
        await self.bus.stop()
        if self._owns_memory:
            self.memory.close()
        log.info("Vespera stopped")

    async def run_forever(self) -> None:
        await self.start()
        try:
            await self._stop_event.wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self.stop()

    # -- background loops ---------------------------------------------------
    async def _proactive_loop(self) -> None:
        while True:
            await asyncio.sleep(self.proactive_interval_s)
            try:
                await self.proactive_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("proactive tick failed")

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_interval_s)
            await self.bus.publish(
                make_event(
                    EventType.WATCHDOG_HEARTBEAT,
                    source="core.orchestrator",
                    payload={"pid": _safe_pid(), "ts": self._clock()},
                )
            )

    # -- interaction --------------------------------------------------------
    def note_activity(self) -> None:
        self._last_user_turn = self._clock()

    def note_window(
        self, app: str, title: str = "", *, now: float | None = None
    ) -> FocusSnapshot:
        """Feed one foreground-window sample into the focus tracker."""

        if app:
            self.habits.observe(app.lower(), at=now)
        return self.focus.observe(app, title, now=now)

    def _register_user_actions(self) -> None:
        """Load `user_actions.json` from the data directory, if the owner made one."""

        path = self._data_dir / "user_actions.json"
        if not path.exists():
            return
        try:
            count = register_user_actions(self.actions, path)
        except Exception:
            log.warning("user action file rejected: %s", path, exc_info=True)
            return
        self.user_action_count = count
        if count:
            log.info("registered %d user-defined action(s)", count)

    async def _on_window_focus(self, event: Any) -> None:
        payload = getattr(event, "payload", None) or {}
        window = payload.get("window") if isinstance(payload, Mapping) else None
        if not isinstance(window, Mapping):
            return
        self.note_window(str(window.get("process") or ""), str(window.get("title") or ""))

    @property
    def idle_seconds(self) -> float:
        return max(0.0, self._clock() - self._last_user_turn)

    def _persist_state(self) -> None:
        self.memory.set_meta("relationship_state", json.dumps(self.relationship.to_state()))
        self.memory.set_meta("intimacy_tier", str(self.relationship.intimacy_tier))
        self.memory.set_meta("updated_at", str(self._clock()))

    def apply_interaction(
        self, interaction: Interaction | str, *, magnitude: float = 1.0
    ) -> RelationshipSnapshot:
        snapshot = self.relationship.apply(interaction, magnitude=magnitude, now=self._clock())
        self._persist_state()
        if hasattr(self, "wardrobe"):
            self.wardrobe.set_tier(snapshot.intimacy_tier)
        self.bus.publish_nowait(
            make_event(
                EventType.RELATIONSHIP_UPDATED,
                source="core.orchestrator",
                payload={
                    "interaction": str(interaction),
                    "tone": snapshot.tone,
                    "tier": snapshot.intimacy_tier,
                    "bond": snapshot.bond,
                    "axes": snapshot.axes.as_dict(),
                },
            )
        )
        return snapshot

    def _prompt_context(self, *, interrupted: InterruptionRecord | None = None) -> PromptContext:
        recent_summaries = [text for _id, text, _ts in self.memory.summaries(limit=3)]
        facts = [f"{fact.predicate}: {fact.object}" for fact in self.memory.facts(limit=5)]
        now = dt.datetime.fromtimestamp(self._clock())
        return PromptContext(
            relationship=self.relationship.snapshot(),
            permissions=self.permissions,
            name=self.runtime.avatar.name,
            primary_language=self.runtime.voice.primary_language,
            secondary_languages=self.runtime.voice.secondary_languages,
            subtitles=self.runtime.voice.subtitles,
            memory_lines=recent_summaries,
            recalled_facts=facts,
            user_local_time=now.strftime("%A %H:%M"),
            idle_minutes=self.idle_seconds / 60.0,
            session_minutes=(self._clock() - self._session_started) / 60.0,
            intimacy_tier=self.relationship.intimacy_tier,
            tone=self.relationship.tone,
            dials=self.relationship.dials,
            interrupted=interrupted is not None,
            interruption_reaction=interrupted.reaction if interrupted else "",
            active_app=self.focus.snapshot().app,
            extra_rules=tuple(self._context_rules()),
        )

    def _context_rules(self) -> list[str]:
        """Live facts she may bring up: a date that matters, something you once said."""

        rules: list[str] = []
        now = self._clock()
        for date, days in self.timeline.upcoming(days=1, now=now)[:1]:
            when = "today" if days == 0 else "tomorrow"
            rules.append(
                f"{date.label} is {when}. Mention it once, warmly, without making a scene."
            )
        callback = self._last_callback or self.timeline.best_callback(now=now)
        if callback is not None and callback.weight >= 0.5:
            rules.append(
                "You may refer back to this once, only if it fits: " + callback.text
            )
        return rules

    async def generate_reply(
        self,
        text: str,
        *,
        language: str | None = None,
        publish_events: bool = True,
        turn_hint: str = "",
    ) -> ReplyEnvelope:
        """Run one full persona turn without persisting it."""

        if not text.strip():
            raise ValueError("cannot reply to an empty transcript")
        correlation = new_correlation_id()
        with correlation_scope(correlation):
            turn_id = self.interrupts.begin_turn()
            if publish_events:
                await self.bus.publish(
                    make_event(
                        EventType.ASSISTANT_TURN_BEGIN,
                        source="core.orchestrator",
                        payload={"turn_id": turn_id, "input_chars": len(text)},
                        correlation_id=correlation,
                    )
                )
            ctx = self._prompt_context(interrupted=self._last_interruption)
            if turn_hint:
                ctx = replace(ctx, extra_rules=(*ctx.extra_rules, turn_hint))
            messages: list[ChatMessage] = [
                ChatMessage("system", system_message(ctx)),
                *self._conversation[-self._history_limit :],
                ChatMessage("user", text),
            ]
            request = LLMRequest(
                messages=tuple(messages),
                temperature=0.85,
                top_p=0.92,
                max_tokens=360,
                grammar=reply_grammar(),
                stop=("\n\n",),
            )
            chunks: list[str] = []
            async for chunk in self.llm.stream(request):
                if chunk.done:
                    break
                if not self.interrupts.is_current(turn_id):
                    break
                chunks.append(chunk.text)
                self.interrupts.push_token(chunk.text, turn_id=turn_id)
                if publish_events:
                    await self.bus.publish(
                        make_event(
                            EventType.ASSISTANT_TOKEN,
                            source="brain.llm",
                            payload={"turn_id": turn_id, "token": chunk.text, "index": chunk.index},
                            correlation_id=correlation,
                        )
                    )
            raw = "".join(chunks)
            envelope = parse_reply(raw, default_language=language or self.runtime.voice.primary_language)
            self.interrupts.finish_turn(completed=True, turn_id=turn_id)
            if publish_events:
                await self.bus.publish(
                    make_event(
                        EventType.ASSISTANT_TURN_END,
                        source="core.orchestrator",
                        payload={
                            "turn_id": turn_id,
                            "reply": envelope.reply,
                            "emotion": envelope.emotion,
                            "language": envelope.language,
                            "parsed": envelope.parsed,
                        },
                        correlation_id=correlation,
                    )
                )
            return envelope

    async def handle_transcript(
        self,
        text: str,
        *,
        language: str | None = None,
        turn_hint: str = "",
    ) -> ReplyEnvelope:
        """Full turn: reply, remember, update relationship, update avatar."""

        # The wake gate never rejects a turn on its own: when it hears a phrase it
        # strips it, so "Vespera, what time is it?" reaches the model as a command.
        self._last_wake = self.wake_word.check(text)
        if self._last_wake.triggered and self._last_wake.command:
            text = self._last_wake.command

        self.session.begin_user_turn(text)
        envelope = await self.generate_reply(text, language=language, turn_hint=turn_hint)
        self.session.end_assistant_turn(emotion=envelope.emotion)
        self.note_activity()

        self.memory.add_episode("user", text, importance=0.55, session_id=self._session_id())
        self.memory.add_episode(
            "assistant",
            envelope.reply,
            importance=0.5,
            session_id=self._session_id(),
            meta={"emotion": envelope.emotion, "language": envelope.language},
        )
        for fact in envelope.memory:
            self.memory.add_fact("mentioned", fact, confidence=0.55)

        # A long, substantive exchange raises trust more than small talk.
        word_count = len(text.split())
        if word_count >= 6:
            self.relationship.apply(Interaction.QUALITY_CONVERSATION, now=self._clock())
        self.relationship.apply(Interaction.LET_HER_FINISH, now=self._clock())

        # What he actually said moves the needle: "you are amazing" and "you are
        # useless" used to land on the same axes because nothing read the words.
        self._last_affect = self.affect.analyze(text)
        if self._last_affect.interaction is not InteractionHint.NEUTRAL:
            self.relationship.apply(
                self._last_affect.interaction,
                magnitude=self.affect.magnitude(self._last_affect),
                now=self._clock(),
            )
        self._persist_state()
        self.bus.publish_nowait(
            make_event(
                EventType.RELATIONSHIP_UPDATED,
                source="core.orchestrator",
                payload={
                    "tone": self.relationship.tone,
                    "tier": self.relationship.intimacy_tier,
                    "bond": self.relationship.bond,
                    "affect": self._last_affect.as_payload(),
                },
            )
        )

        self._conversation.append(ChatMessage("user", text))
        self._conversation.append(ChatMessage("assistant", envelope.reply))
        self._conversation = self._conversation[-(self._history_limit * 2) :]

        if hasattr(self, "expressions"):
            try:
                self.expressions.set_emotion(envelope.emotion, intensity=max(0.2, envelope.intensity))
            except ValueError:
                self.expressions.set_emotion("neutral")

        await self.bus.publish(
            make_event(
                EventType.MEMORY_STORED,
                source="brain.memory",
                payload={"episodes": self.memory.count("episodes")},
            )
        )
        return envelope

    def _session_id(self) -> str:
        return getattr(self, "_session_token", self._ensure_session_token())

    def _ensure_session_token(self) -> str:
        self._session_token = f"session-{int(self._session_started)}"
        return self._session_token

    async def speak(self, text: str, *, language: str | None = None) -> int:
        """Stream visemes for an already-generated reply (no LLM call)."""

        try:
            from voice.tts import StreamingSpeechOutput, XTTSAdapter
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("speech output unavailable: %s", exc)
            return 0
        engine = getattr(self, "tts", None) or XTTSAdapter()
        if not engine.available:
            log.info("TTS model not installed; skipping audio for %d chars", len(text))
            return 0
        output = StreamingSpeechOutput(
            engine,
            bus=self.bus,
            language=language or self.runtime.voice.primary_language,
        )
        turn_id = self.interrupts.begin_turn(text)
        self.interrupts.note_spoken(text, turn_id=turn_id)

        async def source():  # pragma: no cover - requires the TTS model
            yield text

        frames = await output.stream(source())
        if hasattr(self, "overlay"):
            for frame in frames[:120]:
                self.overlay.push_viseme(str(frame.viseme), frame.amplitude, frame.t)
        return len(frames)

    # -- proactive ----------------------------------------------------------
    async def proactive_tick(self, *, now: float | None = None) -> ProactiveIntent | None:
        moment = self._clock() if now is None else now
        hour = dt.datetime.fromtimestamp(moment).hour
        focus = self.focus.snapshot(now=moment)
        self._last_callback = self.timeline.best_callback(now=moment)
        routine = self.habits.predict(now=moment)
        ctx = ProactiveContext(
            now_hour=hour,
            idle_seconds=self.idle_seconds,
            since_last_user_turn_s=self.idle_seconds,
            session_minutes=(moment - self._session_started) / 60.0,
            fullscreen_game=bool(getattr(self, "_fullscreen_game", False)),
            music_playing=bool(getattr(self, "_music_playing", False)),
            rival_ai_open=bool(getattr(self, "_rival_ai_open", False)),
            user_speaking=self.interrupts.is_speaking,
            tone=self.relationship.tone,
            intimacy_tier=self.relationship.intimacy_tier,
            proactivity=self.runtime.persona.proactivity,
            activity=focus.activity,
        )
        await self.bus.publish(
            make_event(
                EventType.PROACTIVE_TICK,
                source="core.proactive",
                payload={
                    "idle_seconds": ctx.idle_seconds,
                    "tone": ctx.tone,
                    "hour": hour,
                    "activity": focus.activity,
                    "interruption_budget": focus.interruption_budget,
                    "callback": self._last_callback.as_payload()
                    if self._last_callback is not None
                    else None,
                    "routine": routine.as_payload() if routine is not None else None,
                },
            )
        )
        if focus.interruption_budget == 0:
            # Deep work beats affection: an interruption is never worth this.
            log.debug("proactive suppressed during deep work (%.0fs)", focus.seconds)
            return None
        intents = self.proactive.evaluate(ctx)
        for intent in intents:
            if not self._intent_allowed(intent):
                continue
            self.proactive.mark_emitted(intent.kind, at=moment)
            self._last_proactive = intent
            self.session.record_proactive(str(intent.kind))
            outcomes = await self.router.execute_many(intent.actions)
            executed = sum(1 for outcome in outcomes if outcome.ok)
            await self.bus.publish(
                make_event(
                    EventType.PROACTIVE_ACTION,
                    source="core.proactive",
                    payload={
                        **intent.as_payload(),
                        "outcomes": [outcome.as_dict() for outcome in outcomes],
                    },
                )
            )
            log.info(
                "proactive intent=%s weight=%.2f actions=%d/%d",
                intent.kind,
                intent.weight,
                executed,
                len(outcomes),
            )
            return intent
        return None

    def _intent_allowed(self, intent: ProactiveIntent) -> bool:
        actions = " ".join(intent.actions)
        if "antics." in actions and not self.permissions.desktop_antics:
            return False
        if "audio." in actions and not self.permissions.pause_music:
            return False
        return not ("system." in actions and self.permissions.control_level.value == "off")

    # -- diagnostics --------------------------------------------------------
    def status(self) -> dict[str, Any]:
        snapshot: RelationshipSnapshot = self.relationship.snapshot()
        vram: VRAMSnapshot = self.vram.snapshot()
        return {
            "version": "0.5.0",
            "tier": self.profile.tier,
            "started": self._started,
            "subsystems": [status.as_dict() for status in self.subsystems],
            "bus": asdict(self.bus.stats()),
            "vram": {
                "used_mb": vram.used_mb,
                "ceiling_mb": vram.ceiling_mb,
                "headroom_mb": vram.headroom_mb,
                "pressure": vram.pressure,
                "states": dict(vram.states),
            },
            "pacing": self.pacing.snapshot(),
            "relationship": snapshot.as_dict(),
            "permissions": self.permissions.as_dict(),
            "memory": self.memory.stats(),
            "interruptions": self.interrupts.interruptions,
            "idle_seconds": round(self.idle_seconds, 1),
            "session": self.session.summary(),
            "settings": self.settings.snapshot() if self.settings is not None else None,
            "router": self.router.status(),
            "menu": self.menu.status() if self.menu is not None else None,
            "runtimes": {
                "avatar": self.avatar_runtime.status() if self.avatar_runtime is not None else None,
                "voice": self.voice_runtime.status() if self.voice_runtime is not None else None,
                "vision": self.vision_runtime.status() if self.vision_runtime is not None else None,
            },
            "overlay_server": self.overlay_server.status() if self.overlay_server is not None else None,
            "mobile": self.mobile_server.status() if self.mobile_server is not None else None,
            "affect": self._last_affect.as_payload() if self._last_affect is not None else None,
            "wake_word": self._last_wake.as_payload() if self._last_wake is not None else None,
            "focus": self.focus.snapshot().as_payload(),
            "activation": self.activation.state.value,
            "callback": self._last_callback.as_payload()
            if self._last_callback is not None
            else None,
            "timeline": [
                {"date": date.as_payload(), "days": days}
                for date, days in self.timeline.upcoming(days=14)[:6]
            ],
            "habits": self.habits.profile().as_payload(),
            "journal": self.journal.stats(),
            "actions": {"catalog": len(self.actions), "user_defined": self.user_action_count},
            "dashboard": self.dashboard.status() if self.dashboard is not None else None,
        }

    async def run_maintenance(self) -> None:
        """Summarise old turns and prune the ledger. Called nightly."""

        summarizer = LLMSummarizer(
            self.llm if not isinstance(self.llm, MockLLMBackend) else None
        )
        result = await summarize_and_store(self.memory, summarizer=summarizer)
        if result is not None:
            log.info("memory summarised episodes=%d sentences=%d", result.episodes, result.sentences)
        pruned = self.memory.prune_episodes()
        if pruned:
            log.info("memory pruned %d summarised episodes", pruned)
        entry = self._write_journal_entry()
        if entry is not None:
            log.info("journal entry for %s (%s)", entry.day, entry.mood)
        await self.vram.publish_snapshot()

    def _write_journal_entry(self) -> JournalEntry | None:
        """One short entry per day, in her voice, kept locally."""

        summary = self.session.summary()
        lines = [
            f"Turns {summary.get('turns', 0)} · interruptions {summary.get('interruptions', 0)}",
            f"Bond {self.relationship.bond:.2f} at tier {self.relationship.intimacy_tier}",
        ]
        if self._last_affect is not None and self._last_affect.hits:
            lines.append("What landed: " + ", ".join(self._last_affect.hits[:3]))
        highlights = [text for _id, text, _ts in self.memory.summaries(limit=2)]
        try:
            return self.journal.write(
                mood=self.relationship.tone,
                tone=self.relationship.tone,
                intimacy_tier=self.relationship.intimacy_tier,
                lines=lines,
                highlights=highlights,
            )
        except OSError:
            log.warning("journal write failed", exc_info=True)
            return None


def _safe_pid() -> int:
    try:
        import os

        return os.getpid()
    except Exception:  # pragma: no cover - extremely defensive
        return -1


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vespera", description="Local 3D desktop companion")
    parser.add_argument("--config", type=Path, default=None, help="path to vespera.toml")
    parser.add_argument("--tier", default=None, help="override hardware tier")
    parser.add_argument("--log-level", default=None, help="DEBUG/INFO/WARNING")
    parser.add_argument("--json-logs", action="store_true", help="force JSON log lines")
    parser.add_argument("--overlay", action="store_true", help="start the overlay WebSocket server")
    parser.add_argument("--settings", type=Path, default=None, help="path to settings.json")
    parser.add_argument("--runtimes", action="store_true", help="start avatar/vision runtime loops")
    parser.add_argument("--mobile", action="store_true", help="serve the phone companion on the LAN")
    parser.add_argument("--mobile-host", default="0.0.0.0", help="phone companion bind address")
    parser.add_argument("--mobile-port", type=int, default=8790, help="phone companion port")
    parser.add_argument(
        "--dashboard", action="store_true", help="serve the loopback operator dashboard"
    )
    parser.add_argument("--model", default=None, help="path to a local .gguf model")
    parser.add_argument("--ollama", default=None, help="Ollama model name to use instead of GGUF")
    parser.add_argument("--duration", type=float, default=None, help="run for N seconds then exit")
    return parser


async def _async_main(args: argparse.Namespace) -> int:
    runtime = load_runtime_config(args.config)
    if args.log_level or args.json_logs:
        configure_logging(
            args.log_level or runtime.core.log_level,
            json_output=True if args.json_logs else runtime.core.json_logs,
            service="vespera",
            force=True,
        )
    llm: LLMBackend | None = None
    if args.ollama:
        from brain.llm import OllamaBackend

        llm = OllamaBackend(model=args.ollama)
    elif args.model:
        from brain.llm import LlamaCppBackend

        llm = LlamaCppBackend(args.model, n_ctx=8192, kv_cache_type="q8_0")

    profile = load_profile(args.tier) if args.tier else None
    core = VesperaCore(
        runtime=runtime,
        profile=profile,
        llm=llm,
        settings_path=args.settings,
        enable_runtime_loops=bool(args.runtimes),
        dashboard=bool(getattr(args, "dashboard", False)),
    )
    server = None
    if args.overlay:
        from core.ipc import OverlayServer

        server = OverlayServer(bus=core.bus)
        core.attach_overlay_server(server)
        try:
            await server.start()
            core._enable_runtime_loops = True
        except Exception as exc:
            log.error("overlay server failed to start: %s", exc)
            core.subsystems.append(SubsystemStatus("overlay_ipc", "unavailable", str(exc)))
            server = None

    loop = asyncio.get_running_loop()
    mobile = None
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, core._stop_event.set)

    try:
        await core.start()
        if args.mobile:
            from core.mobile import MobileBridge, MobileServer

            mobile = MobileServer(
                MobileBridge(core, loop), host=args.mobile_host, port=args.mobile_port
            )
            mobile.start()
            core.mobile_server = mobile
            url = mobile.lan_url() or f"http://127.0.0.1:{mobile.port}"
            print(
                f"Vespera Pocket: {url}  pairing code: {mobile.pairing_code}",
                flush=True,
            )
            core.subsystems.append(
                SubsystemStatus("mobile_web", "ready", f"{args.mobile_host}:{mobile.port}")
            )
        if args.duration:
            await asyncio.sleep(args.duration)
        else:
            await core._stop_event.wait()
    finally:
        if mobile is not None:
            mobile.stop()
        await core.stop()
        if server is not None:
            with contextlib.suppress(Exception):
                result = server.stop()
                if inspect.isawaitable(result):
                    await result
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        runtime = load_runtime_config(args.config)
    except ConfigError as exc:
        print(f"vespera: configuration error: {exc}", file=sys.stderr)
        return 2
    configure_logging(
        args.log_level or runtime.core.log_level,
        json_output=True if args.json_logs else runtime.core.json_logs,
        service="vespera",
        log_file=Path(runtime.core.data_dir) / "vespera.log",
    )
    try:
        return asyncio.run(_async_main(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
