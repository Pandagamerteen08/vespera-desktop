"""Right-click menu controller.

The renderer shows the menu spec from :mod:`avatar_3d.overlay`; clicks arrive as
``menu.select`` messages with an item id. This module applies the change to the
persistent settings store and the live subsystems, and always answers with a
structured result so the host can refresh or show an error.

No Qt/Godot code lives here: the same controller serves the Godot host, a future
Unity host and tests.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from core.events import EventBus, EventType, make_event
from core.settings import SettingsError, SettingsStore

log = logging.getLogger(__name__)

_PERMISSION_ITEMS: Mapping[str, str] = {
    "screen_vision": "screen_vision",
    "media_control": "media_control",
    "pause_music": "pause_music",
    "antics": "desktop_antics",
}

_PERSONA_ITEMS = frozenset({"tsundere", "dere", "yandere", "proactivity"})
_READOUT_ITEMS = frozenset({"vram", "ram", "fps_actual", "memory_browser"})


@dataclass(frozen=True, slots=True)
class MenuResult:
    handled: bool
    item: str
    message: str = ""
    refresh: bool = False
    data: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "handled": self.handled,
            "item": self.item,
            "message": self.message,
            "refresh": self.refresh,
            "data": dict(self.data),
        }


def _as_bool(item: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"true", "on", "yes", "1"}:
            return True
        if lowered in {"false", "off", "no", "0"}:
            return False
    raise ValueError(f"{item} expects a boolean, got {value!r}")


def _as_float(item: str, value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{item} expects a number, got {value!r}") from exc


class MenuController:
    """Applies menu selections to settings and live subsystems."""

    def __init__(
        self,
        settings: SettingsStore,
        *,
        overlay: object | None = None,
        pacing: object | None = None,
        expressions: object | None = None,
        wardrobe: object | None = None,
        router: object | None = None,
        killswitch: object | None = None,
        bus: EventBus | None = None,
        diagnostics: Callable[[], Mapping[str, Any]] | None = None,
        on_quit: Callable[[], None] | None = None,
        on_reload_overlay: Callable[[], None] | None = None,
    ) -> None:
        self.settings = settings
        self.overlay = overlay
        self.pacing = pacing
        self.expressions = expressions
        self.wardrobe = wardrobe
        self.router = router
        self.killswitch = killswitch
        self._bus = bus
        self._diagnostics = diagnostics
        self._on_quit = on_quit
        self._on_reload_overlay = on_reload_overlay
        self.applied = 0

    # -- state --------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        state = self.settings.as_menu_state()
        if self.wardrobe is not None:
            state["outfit"] = self.wardrobe.progression()
        state["adaptive"] = bool(getattr(self.pacing, "mode", "adaptive") == "adaptive")
        if hasattr(self.pacing, "current_fps"):
            state["fps_actual"] = self.pacing.current_fps
        if self.killswitch is not None:
            state["killswitch_engaged"] = bool(getattr(self.killswitch, "engaged", False))
        return state

    def _publish(self, section: str, changes: Mapping[str, Any]) -> None:
        if self._bus is None:
            return
        try:
            self._bus.publish_nowait(
                make_event(
                    EventType.SETTINGS_UPDATED,
                    source="core.menu",
                    payload={"section": section, "changes": dict(changes)},
                )
            )
        except Exception:  # pragma: no cover - diagnostics must not break the menu
            log.debug("failed to publish settings change", exc_info=True)

    def _done(
        self,
        item: str,
        *,
        section: str,
        changes: Mapping[str, Any],
        message: str,
        data: Mapping[str, Any] | None = None,
    ) -> MenuResult:
        self.applied += 1
        self._publish(section, changes)
        return MenuResult(True, item, message, refresh=True, data=dict(data or {}))

    def _failed(self, item: str, message: str) -> MenuResult:
        log.info("menu item %s rejected: %s", item, message)
        return MenuResult(False, item, message)

    # -- handling -----------------------------------------------------------
    async def handle(self, item: str, value: Any = None) -> MenuResult:
        item = str(item).strip()
        if not item:
            return self._failed(item, "empty menu item")

        try:
            return await self._handle(item, value)
        except (SettingsError, ValueError, TypeError) as exc:
            return self._failed(item, str(exc))

    async def _handle(self, item: str, value: Any) -> MenuResult:  # noqa: C901 - a menu is a dispatch table
        if item == "fps":
            if value in {None, "adaptive", "auto"}:
                if self.overlay is not None:
                    self.overlay.set_fps("adaptive")
                if self.pacing is not None:
                    self.pacing.set_mode("adaptive")
                return self._done(
                    item, section="avatar", changes={"adaptive": True}, message="adaptive frame pacing"
                )
            if isinstance(value, str) and value.endswith("fps"):
                value = value[:-3]
            fps = int(value)
            self.settings.update_avatar(fps=fps)
            if self.overlay is not None:
                self.overlay.set_fps(fps)
            if self.pacing is not None:
                self.pacing.set_mode(fps)
            return self._done(item, section="avatar", changes={"fps": fps}, message=f"{fps} FPS")

        if item == "resolution":
            resolution = str(value or "").lower()
            self.settings.update_avatar(resolution=resolution)
            if self.overlay is not None:
                self.overlay.set_resolution(resolution)
            return self._done(
                item, section="avatar", changes={"resolution": resolution}, message=resolution
            )

        if item == "monitor":
            monitor = int(value if value is not None else 0)
            if self.overlay is not None:
                self.overlay.set_monitor(monitor)
            return self._done(
                item, section="avatar", changes={"monitor": monitor}, message=f"display {monitor}"
            )

        if item in {"always_on_top", "click_through"}:
            current = bool(self.settings.as_menu_state()[item])
            enabled = (not current) if value is None else _as_bool(item, value)
            if self.overlay is not None and enabled != current:
                if item == "always_on_top":
                    self.overlay.toggle_always_on_top()
                else:
                    self.overlay.toggle_click_through()
            self.settings.update_avatar(**{item: enabled})
            return self._done(
                item, section="avatar", changes={item: enabled}, message=f"{item}: {enabled}"
            )

        if item == "scale":
            scale = _as_float(item, value)
            self.settings.update_avatar(scale=scale)
            return self._done(item, section="avatar", changes={"scale": scale}, message=f"scale {scale:.2f}")

        if item == "outfit":
            if self.wardrobe is None:
                return self._failed(item, "wardrobe is not available")
            force = False
            outfit_id = value
            if isinstance(value, Mapping):
                outfit_id = value.get("id")
                force = bool(value.get("force", False))
            if not outfit_id:
                return self._failed(item, "outfit requires an id")
            try:
                outfit = self.wardrobe.equip(str(outfit_id), force=force)
            except PermissionError as exc:
                return self._failed(item, str(exc))
            return self._done(
                item,
                section="avatar",
                changes={"outfit": outfit.id},
                message=f"outfit: {outfit.label}",
                data={"outfit": outfit.id, "tier": outfit.min_tier},
            )

        if item in {"blush", "aura"}:
            if self.expressions is None:
                return self._failed(item, "expression controller is not available")
            level = _as_float(item, value)
            self.expressions.override_shader(**{item: level})
            return self._done(item, section="avatar", changes={item: level}, message=f"{item} {level:.2f}")

        if item in _PERSONA_ITEMS:
            level = _as_float(item, value)
            self.settings.update_persona(**{item: level})
            return self._done(
                item, section="persona", changes={item: level}, message=f"{item} {level:.2f}"
            )

        if item == "language":
            language = str(value or "").lower()
            self.settings.update_voice(primary_language=language)
            return self._done(
                item, section="voice", changes={"primary_language": language}, message=f"language: {language}"
            )

        if item == "subtitles":
            enabled = _as_bool(item, value if value is not None else not self.settings.as_menu_state()["subtitles"])
            self.settings.update_voice(subtitles=enabled)
            return self._done(
                item, section="voice", changes={"subtitles": enabled}, message=f"subtitles: {enabled}"
            )

        if item in _PERMISSION_ITEMS:
            field_name = _PERMISSION_ITEMS[item]
            current = bool(self.settings.as_menu_state()["permissions"][field_name])
            enabled = not current if value is None else _as_bool(item, value)
            self.settings.set_permission(field_name, enabled)
            if self.router is not None and hasattr(self.router, "permissions"):
                self.router.permissions = self.settings.to_runtime().permissions
            return self._done(
                item,
                section="permissions",
                changes={field_name: enabled},
                message=f"{field_name}: {enabled}",
            )

        if item == "control_level":
            level = str(value or "").lower()
            self.settings.set_permission("control_level", level)
            if self.router is not None and hasattr(self.router, "permissions"):
                self.router.permissions = self.settings.to_runtime().permissions
            return self._done(
                item,
                section="permissions",
                changes={"control_level": level},
                message=f"control level: {level}",
            )

        if item == "kill_switch":
            if self.killswitch is None:
                return self._failed(item, "kill-switch is not wired")
            engage = getattr(self.killswitch, "engage", None)
            if callable(engage):
                engage("menu")
            else:  # pragma: no cover - defensive
                return self._failed(item, "kill-switch cannot engage")
            return self._done(
                item, section="safety", changes={"engaged": True}, message="kill-switch engaged"
            )

        if item in _READOUT_ITEMS:
            diagnostics: Mapping[str, Any] = {}
            if self._diagnostics is not None:
                try:
                    diagnostics = self._diagnostics()
                except Exception:  # pragma: no cover - diagnostics must not break the menu
                    log.debug("diagnostics failed", exc_info=True)
            if item == "vram":
                data = dict(diagnostics.get("vram", {}))
            elif item == "ram":
                data = dict(diagnostics.get("memory", {}))
            elif item == "fps_actual":
                data = {"fps": getattr(self.pacing, "current_fps", None)}
            else:
                data = {"memory": diagnostics.get("memory", {})}
            return MenuResult(True, item, "readout", refresh=False, data=data)

        if item == "restart_overlay":
            if self._on_reload_overlay is None:
                return self._failed(item, "overlay restart is handled by the host")
            self._on_reload_overlay()
            return MenuResult(True, item, "overlay reload requested", refresh=True)

        if item == "load_model":
            # A native file picker belongs to the host; the core only validates.
            return self._failed(item, "choose a .vrm/.fbx in the host file picker")

        if item == "quit":
            if self._on_quit is None:
                return self._failed(item, "shutdown callback is not wired")
            self._on_quit()
            return MenuResult(True, item, "shutting down", refresh=False)

        return self._failed(item, f"unknown menu item {item!r}")

    def status(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "adaptive": bool(getattr(self.pacing, "mode", "adaptive") == "adaptive"),
            "settings_path": str(self.settings.path),
            "killswitch_engaged": bool(getattr(self.killswitch, "engaged", False)),
        }
