"""Active-window, process and fullscreen telemetry plus desktop trigger policy.

This module answers three questions with no AI involved:

1. What is the user looking at right now? (:class:`WindowInfo`)
2. What *kind* of app is it? (:func:`classify_window`)
3. Does that deserve a reaction? (:class:`DesktopTriggerPolicy`)

Classification is intentionally explicit and auditable: ordered rule tables, no
fuzzy matching, and rival-AI detection ahead of generic browser classification so
that "Claude — Chrome" is recognised as competition rather than just a browser.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol, runtime_checkable

from core.events import Event, EventType, make_event

log = logging.getLogger(__name__)


class AppCategory(StrEnum):
    GAME = "game"
    BROWSER = "browser"
    IDE = "ide"
    CHAT = "chat"
    RIVAL_AI = "rival_ai"
    MEDIA = "media"
    PRODUCTIVITY = "productivity"
    SYSTEM = "system"
    OTHER = "other"

    @property
    def is_attention_competitor(self) -> bool:
        return self in (AppCategory.RIVAL_AI, AppCategory.CHAT, AppCategory.GAME)


# ---------------------------------------------------------------------------
# Rule tables (lower-case basenames without ".exe" where marked _EXE)
# ---------------------------------------------------------------------------
SYSTEM_EXECUTABLES = frozenset(
    {
        "explorer",
        "taskmgr",
        "systemsettings",
        "searchhost",
        "dwm",
        "lockapp",
        "shellexperiencehost",
        "startmenuexperiencehost",
        "applicationframehost",
        "textinputhost",
        "vespera",
        "vesperaoverlay",
    }
)

RIVAL_AI_EXECUTABLES = frozenset(
    {
        "chatgpt",
        "claude",
        "copilot",
        "lmstudio",
        "jan",
        "gpt4all",
        "perplexity",
        "poe",
        "characterai",
    }
)

RIVAL_AI_TITLE_TOKENS = (
    "chatgpt",
    "claude",
    "gemini",
    "copilot",
    "perplexity",
    "character.ai",
    "character ai",
    "poe.com",
    "grok",
    "deepseek",
    "mistral",
    "jan.ai",
)

CHAT_EXECUTABLES = frozenset(
    {"discord", "telegram", "whatsapp", "slack", "teams", "line", "wechat", "signal"}
)

MEDIA_EXECUTABLES = frozenset(
    {"spotify", "vlc", "mpv", "wmplayer", "foobar2000", "musicbee", "obs64", "itunes"}
)

IDE_EXECUTABLES = frozenset(
    {
        "code",
        "code - insiders",
        "devenv",
        "pycharm64",
        "idea64",
        "rider64",
        "sublime_text",
        "nvim",
        "neovide",
        "zed",
        "cursor",
        "studio64",
    }
)

GAME_EXECUTABLES = frozenset(
    {
        "steam",
        "steamwebhelper",
        "riotclientservices",
        "riotclientux",
        "epicgameslauncher",
        "battle.net",
        "galaxyclient",
        "goggalaxy",
        "cs2",
        "valorant",
        "leagueclient",
        "leagueclientux",
        "genshinimpact",
        "yuanshen",
        "dota2",
        "minecraft",
        "eldenring",
        "cyberpunk2077",
    }
)

BROWSER_EXECUTABLES = frozenset(
    {"chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc", "librewolf"}
)

PRODUCTIVITY_EXECUTABLES = frozenset(
    {
        "winword",
        "excel",
        "powerpnt",
        "notion",
        "obsidian",
        "acrobat",
        "onenote",
        "notepad",
        "notepad++",
        "wordpad",
        "photoshop",
        "illustrator",
        "figma",
        "blender",
    }
)


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """A snapshot of one top-level window."""

    hwnd: int = 0
    title: str = ""
    process: str = ""
    pid: int = 0
    exe_path: str = ""
    fullscreen: bool = False
    monitor: int = 0
    is_foreground: bool = True

    @property
    def executable(self) -> str:
        """Lower-case process basename without the ``.exe`` suffix."""

        name = (self.process or "").strip().lower()
        if name.endswith(".exe"):
            name = name[:-4]
        return name

    @property
    def signature(self) -> str:
        """Stable identity used for de-duplication (prefers the HWND)."""

        if self.hwnd:
            return f"hwnd:{self.hwnd}"
        return f"{self.executable}:{self.title.strip().lower()}"

    @property
    def category(self) -> AppCategory:
        return classify_window(self)

    def as_dict(self) -> dict[str, object]:
        return {
            "hwnd": self.hwnd,
            "title": self.title,
            "process": self.process,
            "pid": self.pid,
            "exe_path": self.exe_path,
            "fullscreen": self.fullscreen,
            "monitor": self.monitor,
            "category": str(self.category),
        }

    def summary(self) -> str:
        return f"{self.category}:{self.executable or 'unknown'} — {self.title[:80]}"


def _title_mentions(title: str, tokens: Iterable[str]) -> bool:
    haystack = title.lower()
    return any(token in haystack for token in tokens)


def classify_window(window: WindowInfo) -> AppCategory:
    """Classify a window using the documented rule precedence.

    Precedence (first match wins):
        1. SYSTEM — shell/driver windows Vespera must ignore
        2. RIVAL_AI — AI executables, or AI product names inside any window title
        3. CHAT — messaging clients
        4. MEDIA — players and music apps
        5. IDE — editors and IDEs
        6. GAME — known game/store executables
        7. BROWSER — browsers not matched above
        8. PRODUCTIVITY — office/creative tools
        9. GAME — heuristic: exclusive fullscreen from an unknown app
       10. OTHER
    """

    exe = window.executable
    title = window.title or ""

    if exe in SYSTEM_EXECUTABLES:
        return AppCategory.SYSTEM
    if exe in RIVAL_AI_EXECUTABLES or _title_mentions(title, RIVAL_AI_TITLE_TOKENS):
        return AppCategory.RIVAL_AI
    if exe in CHAT_EXECUTABLES:
        return AppCategory.CHAT
    if exe in MEDIA_EXECUTABLES:
        return AppCategory.MEDIA
    if exe in IDE_EXECUTABLES:
        return AppCategory.IDE
    if exe in GAME_EXECUTABLES:
        return AppCategory.GAME
    if exe in BROWSER_EXECUTABLES:
        return AppCategory.BROWSER
    if exe in PRODUCTIVITY_EXECUTABLES:
        return AppCategory.PRODUCTIVITY
    if window.fullscreen and exe:
        # A fullscreen unknown app is far more likely a game than anything else.
        return AppCategory.GAME
    return AppCategory.OTHER


@runtime_checkable
class WindowMonitor(Protocol):
    def active_window(self) -> WindowInfo | None: ...

    def list_windows(self) -> list[WindowInfo]: ...

    def close(self) -> None: ...


class InMemoryWindowMonitor:
    """Scriptable monitor used by tests and headless development."""

    def __init__(self, windows: Iterable[WindowInfo] | None = None) -> None:
        self._windows: list[WindowInfo] = list(windows or [])
        self._active: int | None = 0 if self._windows else None

    def add(self, window: WindowInfo) -> None:
        self._windows.append(window)
        if self._active is None:
            self._active = len(self._windows) - 1

    def focus(self, signature: str) -> WindowInfo:
        for index, window in enumerate(self._windows):
            if window.signature == signature:
                self._active = index
                return window
        raise KeyError(f"unknown window signature: {signature}")

    def active_window(self) -> WindowInfo | None:
        if self._active is None:
            return None
        window = self._windows[self._active]
        if not window.is_foreground:
            return WindowInfo(**{**window.__dict__, "is_foreground": True})
        return window

    def list_windows(self) -> list[WindowInfo]:
        return list(self._windows)

    def close(self) -> None:
        self._windows.clear()
        self._active = None


class Win32WindowMonitor:
    """Win32 foreground-window / process telemetry.

    All Win32 and ``psutil`` imports are lazy. On non-Windows hosts the monitor
    raises ``RuntimeError`` from :meth:`active_window` rather than importing
    unavailable modules at module import time.
    """

    def __init__(self, *, max_windows: int = 64) -> None:
        self.max_windows = max_windows
        self._loaded = False
        self._monitors_cache: list[object] = []

    def _ensure(self) -> None:
        if self._loaded:
            return
        if sys.platform != "win32":
            raise RuntimeError("Win32 window telemetry requires Windows")
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._wintypes = wintypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._user32.GetForegroundWindow.restype = wintypes.HWND
        self._user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        self._user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        self._user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        try:
            import psutil  # type: ignore[import-not-found]
        except ImportError:  # telemetry degrades gracefully without psutil
            psutil = None
        self._psutil = psutil
        self._loaded = True

    # -- helpers ------------------------------------------------------------
    def _title(self, hwnd: int) -> str:
        length = self._user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buffer = self._ctypes.create_unicode_buffer(length + 1)
        self._user32.GetWindowTextW(hwnd, buffer, length + 1)
        return buffer.value

    def _window_rect(self, hwnd: int) -> tuple[int, int, int, int] | None:
        rect = self._wintypes.RECT()
        if not self._user32.GetWindowRect(hwnd, self._ctypes.byref(rect)):
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)

    def _process_info(self, pid: int) -> tuple[str, str]:
        if not self._psutil or pid <= 0:
            return ("", "")
        try:
            process = self._psutil.Process(pid)
            return (process.name(), process.exe())
        except Exception:  # pragma: no cover - process may have exited
            return ("", "")

    def _monitor_bounds(self) -> tuple[int, int, int, int]:
        width = self._user32.GetSystemMetrics(0)
        height = self._user32.GetSystemMetrics(1)
        return (0, 0, width, height)

    @staticmethod
    def _is_fullscreen(rect: tuple[int, int, int, int], bounds: tuple[int, int, int, int]) -> bool:
        left, top, right, bottom = rect
        bleft, btop, bright, bbottom = bounds
        return (
            left <= bleft + 2
            and top <= btop + 2
            and right >= bright - 2
            and bottom >= bbottom - 2
        )

    def _describe(self, hwnd: int) -> WindowInfo | None:
        if not hwnd:
            return None
        pid = self._wintypes.DWORD(0)
        self._user32.GetWindowThreadProcessId(hwnd, self._ctypes.byref(pid))
        process, exe_path = self._process_info(int(pid.value))
        rect = self._window_rect(hwnd)
        bounds = self._monitor_bounds()
        return WindowInfo(
            hwnd=int(hwnd),
            title=self._title(hwnd),
            process=process,
            pid=int(pid.value),
            exe_path=exe_path,
            fullscreen=bool(rect and self._is_fullscreen(rect, bounds)),
            monitor=0,
            is_foreground=True,
        )

    # -- WindowMonitor API --------------------------------------------------
    def active_window(self) -> WindowInfo | None:
        self._ensure()
        hwnd = self._user32.GetForegroundWindow()
        if not hwnd:
            return None
        return self._describe(int(hwnd))

    def list_windows(self) -> list[WindowInfo]:
        self._ensure()
        result: list[WindowInfo] = []
        enum_proc_type = self._ctypes.WINFUNCTYPE(
            self._wintypes.BOOL, self._wintypes.HWND, self._wintypes.LPARAM
        )

        def _callback(hwnd, _lparam):  # type: ignore[no-untyped-def]
            if len(result) >= self.max_windows:
                return False
            if not self._user32.IsWindowVisible(hwnd):
                return True
            if not self._title(int(hwnd)):
                return True
            info = self._describe(int(hwnd))
            if info is not None:
                result.append(info)
            return True

        self._user32.EnumWindows(enum_proc_type(_callback), 0)
        return result

    def close(self) -> None:
        self._monitors_cache.clear()


@dataclass(frozen=True, slots=True)
class Trigger:
    """A desktop observation that may warrant a reaction."""

    reason: str
    window: WindowInfo
    category: AppCategory
    detail: str = ""
    ts: float = field(default_factory=time.time)

    def to_event(self) -> Event:
        return make_event(
            EventType.DESKTOP_WINDOW_FOCUS,
            source="vision.telemetry",
            payload={
                "trigger": self.reason,
                "window": self.window.as_dict(),
                "detail": self.detail,
            },
        )


class DesktopTriggerPolicy:
    """Convert window telemetry into debounced desktop triggers.

    The policy is deliberately conservative: a trigger fires at most once per
    window per cooldown, and closing attempts must be reported explicitly by the
    Win32 close hook (we never infer them from a window disappearing).
    """

    def __init__(
        self,
        *,
        bus: object | None = None,
        cooldown_s: float = 30.0,
        ide_session_s: float = 45 * 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cooldown_s < 0:
            raise ValueError("cooldown_s must be >= 0")
        self._bus = bus
        self.cooldown_s = cooldown_s
        self.ide_session_s = ide_session_s
        self._clock = clock
        self._last_key: str | None = None
        self._focus_since: float | None = None
        self._last_emit: dict[tuple[str, str], float] = {}
        self._long_ide_emitted_for: str | None = None
        self._tick = 0

    # -- internals ----------------------------------------------------------
    def _cooldown_ok(self, reason: str, window: WindowInfo, now: float) -> bool:
        key = (reason, window.signature)
        previous = self._last_emit.get(key)
        if previous is not None and (now - previous) < self.cooldown_s:
            return False
        self._last_emit[key] = now
        return True

    def _emit(self, trigger: Trigger) -> None:
        bus = self._bus
        if bus is not None and hasattr(bus, "publish_nowait"):
            try:
                bus.publish_nowait(trigger.to_event())  # type: ignore[attr-defined]
            except Exception:  # pragma: no cover - bus failures must not break telemetry
                log.debug("failed to publish trigger", exc_info=True)

    # -- API ----------------------------------------------------------------
    def observe(self, window: WindowInfo | None, *, now: float | None = None) -> list[Trigger]:
        """Feed the currently focused window; returns newly fired triggers."""

        if window is None:
            return []
        moment = self._clock() if now is None else now
        self._tick += 1
        triggers: list[Trigger] = []
        category = classify_window(window)
        changed = window.signature != self._last_key
        if changed:
            self._last_key = window.signature
            self._focus_since = moment
            self._long_ide_emitted_for = None
            if self._cooldown_ok("window_focus", window, moment):
                triggers.append(
                    Trigger(reason="window_focus", window=window, category=category, ts=moment)
                )
        elif category is AppCategory.IDE and self._focus_since is not None:
            focused_for = moment - self._focus_since
            if (
                focused_for >= self.ide_session_s
                and self._long_ide_emitted_for != window.signature
                and self._cooldown_ok("long_ide_session", window, moment)
            ):
                self._long_ide_emitted_for = window.signature
                triggers.append(
                    Trigger(
                        reason="long_ide_session",
                        window=window,
                        category=category,
                        detail=f"{focused_for / 60:.0f} minutes in the editor",
                        ts=moment,
                    )
                )
        if category is AppCategory.RIVAL_AI and self._cooldown_ok("rival_ai", window, moment):
            triggers.append(
                Trigger(reason="rival_ai_opened", window=window, category=category, ts=moment)
            )
        if (
            category is AppCategory.GAME
            and window.fullscreen
            and self._cooldown_ok("game_fullscreen", window, moment)
        ):
            triggers.append(
                Trigger(reason="game_fullscreen", window=window, category=category, ts=moment)
            )
        for trigger in triggers:
            self._emit(trigger)
        return triggers

    def report_close_attempt(
        self, window: WindowInfo | None, *, now: float | None = None
    ) -> Trigger | None:
        """Report a WM_CLOSE attempt against Vespera (called from the overlay hook)."""

        if window is None:
            return None
        moment = self._clock() if now is None else now
        if not self._cooldown_ok("close_attempt", window, moment):
            return None
        trigger = Trigger(
            reason="close_attempt",
            window=window,
            category=classify_window(window),
            ts=moment,
        )
        event = make_event(
            EventType.DESKTOP_CLOSE_ATTEMPT,
            source="vision.telemetry",
            payload={"trigger": trigger.reason, "window": window.as_dict()},
        )
        bus = self._bus
        if bus is not None and hasattr(bus, "publish_nowait"):
            try:
                bus.publish_nowait(event)  # type: ignore[attr-defined]
            except Exception:  # pragma: no cover
                log.debug("failed to publish close attempt", exc_info=True)
        return trigger

    def note_game_state(self, window: WindowInfo, *, active: bool) -> Event:
        """Build a DESKTOP_GAME_ACTIVE event for the pacing governor."""

        return make_event(
            EventType.DESKTOP_GAME_ACTIVE,
            source="vision.telemetry",
            payload={"active": active, "window": window.as_dict()},
        )

    def reset(self) -> None:
        self._last_key = None
        self._focus_since = None
        self._last_emit.clear()
        self._long_ide_emitted_for = None

    @property
    def tick(self) -> int:
        return self._tick

    def stats(self) -> dict[str, object]:
        return {
            "ticks": self._tick,
            "tracked_windows": len({key[1] for key in self._last_emit}),
            "last_window": self._last_key,
            "cooldown_s": self.cooldown_s,
        }
