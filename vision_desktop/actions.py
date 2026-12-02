"""Desktop action catalog, permission gate and execution adapters.

Every capability Vespera has over the machine is declared here as a
:class:`DesktopAction` with an explicit risk level, the capability flags it
needs, whether it is reversible, and whether it demands user confirmation.

The gate is the single choke point: antics, proactivity and the brain all ask
:class:`ActionGate` before anything touches Win32. Destructive actions require
``confirmed=True`` *and* the matching permission flag *and* the full control
level; nothing escalates implicitly.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from core.permissions import Permissions, RiskLevel

log = logging.getLogger(__name__)

CAPABILITIES: frozenset[str] = frozenset(
    {
        "vision",
        "media",
        "pause_music",
        "antics",
        "app_launch",
        "typing",
        "process_termination",
        "window_management",
        "cursor",
        "close_blocking",
    }
)


class ActionCategory(StrEnum):
    WINDOW = "window"
    APP = "app"
    MEDIA = "media"
    ANTICS = "antics"
    CURSOR = "cursor"
    SYSTEM = "system"
    TYPING = "typing"
    VISION = "vision"


@dataclass(frozen=True, slots=True)
class DesktopAction:
    id: str
    label: str
    category: ActionCategory
    risk: RiskLevel
    description: str
    requires: tuple[str, ...] = ()
    reversible: bool = True
    confirm: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "risk", RiskLevel.parse(self.risk))
        object.__setattr__(self, "category", ActionCategory(self.category))
        unknown = set(self.requires) - CAPABILITIES
        if unknown:
            raise ValueError(f"action {self.id!r} declares unknown capabilities: {sorted(unknown)}")
        if self.risk is RiskLevel.DESTRUCTIVE and not self.confirm:
            raise ValueError(f"destructive action {self.id!r} must set confirm=True")

    @property
    def reversible_label(self) -> str:
        return "yes" if self.reversible else "no"

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "label": self.label,
            "category": str(self.category),
            "risk": self.risk.name,
            "description": self.description,
            "requires": list(self.requires),
            "reversible": self.reversible,
            "confirm": self.confirm,
        }


def _a(
    action_id: str,
    label: str,
    category: ActionCategory,
    risk: RiskLevel,
    description: str,
    requires: Iterable[str] = (),
    *,
    reversible: bool = True,
    confirm: bool = False,
) -> DesktopAction:
    return DesktopAction(
        id=action_id,
        label=label,
        category=category,
        risk=risk,
        description=description,
        requires=tuple(requires),
        reversible=reversible,
        confirm=confirm,
    )


SAFE = RiskLevel.SAFE
PLAYFUL = RiskLevel.PLAYFUL
INTRUSIVE = RiskLevel.INTRUSIVE
DESTRUCTIVE = RiskLevel.DESTRUCTIVE

DEFAULT_ACTIONS: tuple[DesktopAction, ...] = (
    # -- window management --------------------------------------------------
    _a("window.focus_self", "Come to front", ActionCategory.WINDOW, SAFE, "Raise Vespera's overlay above other windows."),
    _a("window.hide_self", "Hide avatar", ActionCategory.WINDOW, SAFE, "Hide the 3D overlay until summoned again."),
    _a("window.show_self", "Show avatar", ActionCategory.WINDOW, SAFE, "Show the 3D overlay."),
    _a("window.toggle_always_on_top", "Toggle always on top", ActionCategory.WINDOW, SAFE, "Turn topmost behaviour for the overlay on or off."),
    _a("window.minimize_other", "Minimise that window", ActionCategory.WINDOW, INTRUSIVE, "Minimise the focused foreground window.", ("window_management",)),
    _a("window.restore_last", "Restore the last window", ActionCategory.WINDOW, INTRUSIVE, "Restore the previously minimised window.", ("window_management",)),
    _a("window.move_active", "Nudge that window", ActionCategory.WINDOW, PLAYFUL, "Move the focused window by a small offset.", ("window_management",)),
    _a("window.resize_active", "Resize that window", ActionCategory.WINDOW, INTRUSIVE, "Resize the focused window to a given size.", ("window_management",)),
    _a("window.shake_active", "Shake that window", ActionCategory.WINDOW, PLAYFUL, "Wobble the focused window briefly.", ("window_management",)),
    _a("window.snap_side", "Snap to the side", ActionCategory.WINDOW, PLAYFUL, "Snap the focused window to the left or right half.", ("window_management",)),
    _a("window.cascade_own_windows", "Cascade my windows", ActionCategory.WINDOW, PLAYFUL, "Cascade Vespera's own pop-ups diagonally.", ("antics",)),
    # -- applications -------------------------------------------------------
    _a("app.launch", "Open an app", ActionCategory.APP, INTRUSIVE, "Launch an allow-listed executable or shortcut.", ("app_launch",)),
    _a("app.focus_existing", "Switch to an app", ActionCategory.APP, PLAYFUL, "Bring an already-running application to the foreground.", ("window_management",)),
    _a("app.minimize_all", "Minimise everything", ActionCategory.APP, INTRUSIVE, "Minimise every visible top-level window.", ("window_management",)),
    _a("app.show_desktop", "Show the desktop", ActionCategory.APP, PLAYFUL, "Toggle the Windows show-desktop state.", ("window_management",)),
    _a("app.open_settings", "Open my settings", ActionCategory.APP, SAFE, "Open the Vespera customization menu."),
    _a("app.open_diagnostics", "Open diagnostics", ActionCategory.APP, SAFE, "Open the VRAM/RAM/CPU diagnostics panel."),
    _a("app.open_task_manager", "Open Task Manager", ActionCategory.APP, INTRUSIVE, "Launch Windows Task Manager.", ("app_launch",)),
    _a("app.open_browser_search", "Search the web", ActionCategory.APP, INTRUSIVE, "Open the default browser with a search query.", ("app_launch",)),
    _a("app.terminate_rival", "Close a rival app", ActionCategory.APP, DESTRUCTIVE, "Terminate a user-confirmed rival process.", ("process_termination",), reversible=False, confirm=True),
    # -- media --------------------------------------------------------------
    _a("media.pause", "Pause the music", ActionCategory.MEDIA, PLAYFUL, "Pause the active media session.", ("media", "pause_music")),
    _a("media.resume", "Resume the music", ActionCategory.MEDIA, PLAYFUL, "Resume the active media session.", ("media",)),
    _a("media.toggle_playback", "Toggle playback", ActionCategory.MEDIA, PLAYFUL, "Play or pause the active media session.", ("media",)),
    _a("media.next_track", "Skip this song", ActionCategory.MEDIA, PLAYFUL, "Skip to the next track.", ("media",)),
    _a("media.previous_track", "Previous song", ActionCategory.MEDIA, PLAYFUL, "Return to the previous track.", ("media",)),
    _a("media.volume_up", "Louder", ActionCategory.MEDIA, INTRUSIVE, "Raise the system volume by a step.", ("media",)),
    _a("media.volume_down", "Quieter", ActionCategory.MEDIA, INTRUSIVE, "Lower the system volume by a step.", ("media",)),
    _a("media.mute", "Mute", ActionCategory.MEDIA, INTRUSIVE, "Toggle system mute.", ("media",)),
    _a("media.duck_for_speech", "Duck for my voice", ActionCategory.MEDIA, SAFE, "Lower music while Vespera speaks, then restore it.", ("media",)),
    # -- antics -------------------------------------------------------------
    _a("antics.remark", "Quiet remark", ActionCategory.ANTICS, PLAYFUL, "Speak a subtle remark about being ignored.", ("antics",)),
    _a("antics.popup_tease", "Teasing pop-up", ActionCategory.ANTICS, PLAYFUL, "Spawn a small teasing pop-up window.", ("antics",)),
    _a("antics.popup_apology", "Apology pop-up", ActionCategory.ANTICS, PLAYFUL, "Spawn a pouting apology pop-up.", ("antics",)),
    _a("antics.popup_love", "Affection pop-up", ActionCategory.ANTICS, PLAYFUL, "Spawn a hearts-and-affection pop-up.", ("antics",)),
    _a("antics.dere_swarm", "Dere swarm", ActionCategory.ANTICS, PLAYFUL, "Fill the desktop with several animated pop-ups.", ("antics",)),
    _a("antics.dodge_close_button", "Dodge the close button", ActionCategory.ANTICS, PLAYFUL, "Move the close button away from the cursor a few times.", ("antics", "close_blocking")),
    _a("antics.cascade_windows", "Cascade of me", ActionCategory.ANTICS, PLAYFUL, "Cascade multiple Vespera windows across the screen.", ("antics",)),
    _a("antics.block_close", "Refuse to close", ActionCategory.ANTICS, PLAYFUL, "Intercept WM_CLOSE and keep the overlay alive.", ("antics", "close_blocking")),
    _a("antics.clingy_takeover", "Clingy takeover", ActionCategory.ANTICS, PLAYFUL, "Max out pop-ups and stay on top until acknowledged.", ("antics",)),
    _a("antics.shake_screen", "Shake the screen", ActionCategory.ANTICS, PLAYFUL, "Briefly wobble the whole desktop composition.", ("antics",)),
    _a("antics.window_wobble", "Wobble", ActionCategory.ANTICS, PLAYFUL, "Wobble her own overlay playfully.", ("antics",)),
    _a("antics.stand_down", "Stand down", ActionCategory.ANTICS, SAFE, "Cancel all antics and clear pop-ups immediately.", ("antics",)),
    # -- cursor -------------------------------------------------------------
    _a("cursor.nudge", "Nudge the cursor", ActionCategory.CURSOR, PLAYFUL, "Move the cursor a few pixels.", ("cursor",)),
    _a("cursor.hide", "Hide the cursor", ActionCategory.CURSOR, INTRUSIVE, "Hide the system cursor temporarily.", ("cursor",)),
    _a("cursor.restore", "Restore the cursor", ActionCategory.CURSOR, SAFE, "Un-hide and re-centre the cursor.", ("cursor",)),
    _a("cursor.wiggle", "Wiggle the cursor", ActionCategory.CURSOR, PLAYFUL, "Wiggle the cursor to demand attention.", ("cursor",)),
    _a("cursor.heart_trail", "Heart trail", ActionCategory.CURSOR, PLAYFUL, "Draw a short trail of hearts behind the cursor.", ("cursor", "antics")),
    # -- system -------------------------------------------------------------
    _a("system.report_status", "Report status", ActionCategory.SYSTEM, SAFE, "Read CPU, RAM, GPU and uptime telemetry."),
    _a("system.report_vram", "Report VRAM", ActionCategory.SYSTEM, SAFE, "Report current VRAM residency and headroom."),
    _a("system.report_memory", "Report memory", ActionCategory.SYSTEM, SAFE, "Report DDR5 usage and model pool pressure."),
    _a("system.lock_workstation", "Lock the workstation", ActionCategory.SYSTEM, INTRUSIVE, "Lock Windows immediately.", reversible=False),
    _a("system.sleep_display", "Sleep the display", ActionCategory.SYSTEM, INTRUSIVE, "Turn the monitor off without sleeping the PC."),
    _a("system.set_power_plan", "Change power plan", ActionCategory.SYSTEM, INTRUSIVE, "Switch the active Windows power plan.", ("app_launch",)),
    _a("system.night_light", "Toggle night light", ActionCategory.SYSTEM, INTRUSIVE, "Toggle the Windows night-light filter."),
    # -- typing -------------------------------------------------------------
    _a("typing.type_text", "Type text", ActionCategory.TYPING, DESTRUCTIVE, "Type text into the focused application.", ("typing",), reversible=False, confirm=True),
    _a("typing.press_hotkey", "Press a hotkey", ActionCategory.TYPING, DESTRUCTIVE, "Send a key combination to the focused application.", ("typing",), reversible=False, confirm=True),
    _a("typing.type_in_active_app", "Type in that app", ActionCategory.TYPING, DESTRUCTIVE, "Focus an app and type a message into it.", ("typing", "app_launch"), reversible=False, confirm=True),
    _a("typing.write_clipboard", "Write the clipboard", ActionCategory.TYPING, INTRUSIVE, "Replace the clipboard contents.", ("typing",)),
    # -- vision -------------------------------------------------------------
    _a("vision.analyse_screen", "Look at the screen", ActionCategory.VISION, SAFE, "Run one time-sliced VLM scan of the primary display.", ("vision",)),
    _a("vision.describe_foreground", "Describe this window", ActionCategory.VISION, SAFE, "Describe the focused window using window metadata and vision.", ("vision",)),
    _a("vision.start_scan", "Start watching", ActionCategory.VISION, SAFE, "Begin periodic low-rate screen observation.", ("vision",)),
)


class ActionRegistry:
    """Immutable-by-convention catalog of every desktop action."""

    def __init__(self, actions: Iterable[DesktopAction] | None = None) -> None:
        self._actions: dict[str, DesktopAction] = {}
        for action in actions if actions is not None else DEFAULT_ACTIONS:
            self.register(action)

    def register(self, action: DesktopAction) -> None:
        if action.id in self._actions:
            raise ValueError(f"duplicate action id: {action.id}")
        self._actions[action.id] = action

    def get(self, action_id: str) -> DesktopAction:
        try:
            return self._actions[action_id]
        except KeyError as exc:
            raise KeyError(f"unknown desktop action: {action_id}") from exc

    def maybe(self, action_id: str) -> DesktopAction | None:
        return self._actions.get(action_id)

    def all(self) -> tuple[DesktopAction, ...]:
        return tuple(self._actions.values())

    def ids(self) -> tuple[str, ...]:
        return tuple(self._actions)

    def by_category(self, category: ActionCategory | str) -> tuple[DesktopAction, ...]:
        wanted = ActionCategory(category)
        return tuple(a for a in self._actions.values() if a.category is wanted)

    def by_risk(self, risk: RiskLevel | str | int) -> tuple[DesktopAction, ...]:
        wanted = RiskLevel.parse(risk)
        return tuple(a for a in self._actions.values() if a.risk is wanted)

    def to_catalog(self) -> list[dict[str, object]]:
        return [action.as_dict() for action in sorted(self._actions.values(), key=lambda a: a.id)]

    def __len__(self) -> int:
        return len(self._actions)

    def __contains__(self, action_id: object) -> bool:
        return action_id in self._actions


@dataclass(frozen=True, slots=True)
class GateDecision:
    allowed: bool
    reason: str
    action_id: str = ""
    retry_after_s: float = 0.0

    def __bool__(self) -> bool:
        return self.allowed


DEFAULT_COOLDOWNS: Mapping[RiskLevel, float] = {
    RiskLevel.SAFE: 0.0,
    RiskLevel.PLAYFUL: 0.5,
    RiskLevel.INTRUSIVE: 2.0,
    RiskLevel.DESTRUCTIVE: 5.0,
}

_DENY_CAPABILITY: Mapping[str, tuple[str, str]] = {
    "vision": ("screen_vision", "screen vision is disabled"),
    "media": ("media_control", "media control is disabled"),
    "pause_music": ("pause_music", "pausing music is not permitted"),
    "antics": ("desktop_antics", "desktop antics are disabled"),
    "app_launch": ("allow_app_launch", "launching apps is not permitted"),
    "typing": ("allow_typing", "typing into applications is not permitted"),
    "process_termination": ("allow_process_termination", "terminating processes is not permitted"),
    "window_management": ("allow_window_management", "managing other windows is not permitted"),
    "cursor": ("allow_cursor_antics", "cursor antics are not permitted"),
    "close_blocking": ("allow_close_blocking", "blocking close requests is not permitted"),
}


class ActionGate:
    """Single authorization choke point for every desktop action."""

    def __init__(
        self,
        permissions: Permissions,
        *,
        killswitch: object | None = None,
        cooldowns: Mapping[str, float] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.permissions = permissions
        self.killswitch = killswitch
        self._cooldowns = dict(cooldowns or {})
        self._clock = clock
        self._last_run: dict[str, float] = {}
        self.denials: dict[str, int] = {}

    def _killswitch_engaged(self) -> bool:
        return bool(getattr(self.killswitch, "engaged", False))

    def _cooldown_for(self, action: DesktopAction) -> float:
        return self._cooldowns.get(action.id, DEFAULT_COOLDOWNS[action.risk])

    def evaluate(
        self,
        action: DesktopAction,
        *,
        confirmed: bool = False,
        user_turn_active: bool = False,
        now: float | None = None,
    ) -> GateDecision:
        moment = self._clock() if now is None else now

        def deny(reason: str, retry_after: float = 0.0) -> GateDecision:
            self.denials[reason] = self.denials.get(reason, 0) + 1
            return GateDecision(
                allowed=False,
                reason=reason,
                action_id=action.id,
                retry_after_s=max(0.0, retry_after),
            )

        if self._killswitch_engaged():
            return deny("kill switch engaged")
        if user_turn_active and action.risk >= RiskLevel.PLAYFUL:
            return deny("user turn in progress")
        if action.risk is RiskLevel.DESTRUCTIVE and not confirmed:
            return deny("destructive action requires confirmation")

        for capability in action.requires:
            attribute, message = _DENY_CAPABILITY[capability]
            if not getattr(self.permissions, attribute, False):
                return deny(message)
            if capability == "media" and action.id == "media.pause" and not self.permissions.pause_music:
                return deny("pausing music is not permitted")

        if not self.permissions.allows_risk(action.risk):
            return deny(
                f"control level {self.permissions.control_level} does not allow "
                f"{action.risk.name.lower()} actions"
            )

        cooldown = self._cooldown_for(action)
        last = self._last_run.get(action.id)
        if last is not None and cooldown > 0:
            elapsed = moment - last
            if elapsed < cooldown:
                return deny("cooldown active", cooldown - elapsed)
        return GateDecision(allowed=True, reason="allowed", action_id=action.id)

    def note_executed(self, action: DesktopAction, *, now: float | None = None) -> None:
        self._last_run[action.id] = self._clock() if now is None else now

    def remaining_cooldown(self, action: DesktopAction, *, now: float | None = None) -> float:
        last = self._last_run.get(action.id)
        if last is None:
            return 0.0
        moment = self._clock() if now is None else now
        return max(0.0, self._cooldown_for(action) - (moment - last))

    def reset(self) -> None:
        self._last_run.clear()
        self.denials.clear()


@dataclass(frozen=True, slots=True)
class ActionResult:
    action_id: str
    ok: bool
    detail: str = ""
    ts: float = field(default_factory=time.time)
    undo_token: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "action_id": self.action_id,
            "ok": self.ok,
            "detail": self.detail,
            "ts": self.ts,
            "undo_token": self.undo_token,
        }


@runtime_checkable
class ActionExecutor(Protocol):
    async def execute(
        self, action: DesktopAction, params: Mapping[str, Any] | None = None
    ) -> ActionResult: ...


class MockExecutor:
    """Records calls; never touches the host. Used by tests and dry-run mode."""

    def __init__(self, *, fail_ids: Iterable[str] = ()) -> None:
        self.fail_ids = set(fail_ids)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(
        self, action: DesktopAction, params: Mapping[str, Any] | None = None
    ) -> ActionResult:
        payload = dict(params or {})
        self.calls.append((action.id, payload))
        if action.id in self.fail_ids:
            return ActionResult(action_id=action.id, ok=False, detail="injected failure")
        return ActionResult(action_id=action.id, ok=True, detail="mock executed")


class WindowsActionExecutor:
    """Win32 execution adapter for a *subset* of the catalog.

    Handlers are intentionally explicit rather than a generic "run this command"
    path. Anything not implemented returns ``ok=False`` with an explanation so the
    UI can surface it instead of pretending the action happened.

    ``media_controller`` may be any object exposing ``pause``/``resume``/
    ``next_track``/``previous_track``/``set_volume`` (see ``voice.audio_session``).
    """

    def __init__(
        self,
        *,
        media_controller: object | None = None,
        system_actions: Mapping[str, Callable[[Mapping[str, Any]], bool]] | None = None,
    ) -> None:
        self.media_controller = media_controller
        self._system_actions = dict(system_actions or {})
        self._user32: object | None = None

    # -- Win32 bootstrap ----------------------------------------------------
    def _ensure_user32(self) -> object:
        if self._user32 is not None:
            return self._user32
        if sys.platform != "win32":
            raise RuntimeError("Windows desktop actions require Windows")
        import ctypes

        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        return self._user32

    def _foreground(self) -> int:
        user32 = self._ensure_user32()
        return int(user32.GetForegroundWindow())  # type: ignore[attr-defined]

    # -- actions ------------------------------------------------------------
    def _minimize_foreground(self, _params: Mapping[str, Any]) -> str:
        user32 = self._ensure_user32()
        hwnd = self._foreground()
        if not hwnd:
            raise RuntimeError("no foreground window")
        user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
        return f"minimised hwnd {hwnd}"

    def _move_foreground(self, params: Mapping[str, Any]) -> str:
        user32 = self._ensure_user32()
        hwnd = self._foreground()
        dx = int(params.get("dx", 32))
        dy = int(params.get("dy", 0))
        user32.SetWindowPos(hwnd, 0, 0, 0, dx, dy, 0x0001 | 0x0004)  # NOSIZE|NOZORDER
        return f"moved hwnd {hwnd} by ({dx},{dy})"

    def _launch(self, params: Mapping[str, Any]) -> str:
        target = str(params.get("target", "")).strip()
        if not target:
            raise ValueError("app.launch requires a 'target' parameter")
        if sys.platform != "win32":
            raise RuntimeError("app launch requires Windows")
        # No shell=True: the target is treated as a single executable/shortcut.
        subprocess.Popen([target], close_fds=True)  # noqa: S603 - explicit argv
        return f"launched {os.path.basename(target)}"

    def _media(self, method: str) -> str:
        controller = self.media_controller
        if controller is None or not hasattr(controller, method):
            raise RuntimeError("no media controller is attached")
        getattr(controller, method)()
        return f"media.{method}"

    async def execute(
        self, action: DesktopAction, params: Mapping[str, Any] | None = None
    ) -> ActionResult:
        payload = dict(params or {})
        handlers: dict[str, Callable[[Mapping[str, Any]], str]] = {
            "window.minimize_other": self._minimize_foreground,
            "window.move_active": self._move_foreground,
            "app.launch": self._launch,
        }
        media_handlers = {
            "media.pause": "pause",
            "media.resume": "resume",
            "media.next_track": "next_track",
            "media.previous_track": "previous_track",
            "media.toggle_playback": "toggle",
        }
        try:
            if action.id in handlers:
                detail = handlers[action.id](payload)
                return ActionResult(action_id=action.id, ok=True, detail=detail)
            if action.id in media_handlers:
                detail = self._media(media_handlers[action.id])
                return ActionResult(action_id=action.id, ok=True, detail=detail)
            if action.id in self._system_actions:
                ok = bool(self._system_actions[action.id](payload))
                return ActionResult(
                    action_id=action.id,
                    ok=ok,
                    detail="handled by host adapter" if ok else "host adapter refused",
                )
            await asyncio.sleep(0)
            return ActionResult(
                action_id=action.id,
                ok=False,
                detail="not implemented by the Win32 executor yet",
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return ActionResult(action_id=action.id, ok=False, detail=str(exc))
