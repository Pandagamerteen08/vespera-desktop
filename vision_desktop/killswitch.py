"""Global emergency kill-switch (``Ctrl+Alt+Shift+Backspace``).

Engaging the switch must be instant and unconditional: it disables antics,
rejects every gated desktop action and tells the rest of the system (via the
safety-priority event) to stop speaking, stop moving windows and drop any VLM
burst. Registration uses Win32 ``RegisterHotKey`` on a dedicated daemon thread;
on other platforms the switch still works programmatically.
"""

from __future__ import annotations

import contextlib
import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from core.events import EventType, make_event

log = logging.getLogger(__name__)

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_NOREPEAT = 0x4000
VK_BACK = 0x08
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

HOTKEY_ID = 0x5E5E


@dataclass(frozen=True, slots=True)
class HotkeyBinding:
    label: str = "Ctrl+Alt+Shift+Backspace"
    modifiers: int = MOD_CONTROL | MOD_ALT | MOD_SHIFT | MOD_NOREPEAT
    virtual_key: int = VK_BACK

    def as_dict(self) -> dict[str, object]:
        return {"label": self.label, "modifiers": self.modifiers, "virtual_key": self.virtual_key}


HOTKEY = HotkeyBinding()

Callback = Callable[[bool, str | None], None]


class KillSwitch:
    """Authoritative safety state for the whole application."""

    def __init__(self, *, bus: object | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._bus = bus
        self._clock = clock
        self._engaged = False
        self._reason: str | None = None
        self._engaged_at: float | None = None
        self._engaged_count = 0
        self._callbacks: list[Callback] = []
        self._hotkey_registered = False
        self.last_error: str | None = None
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._stop_flag = threading.Event()
        self._user32: object | None = None

    # -- state --------------------------------------------------------------
    @property
    def engaged(self) -> bool:
        return self._engaged

    @property
    def reason(self) -> str | None:
        return self._reason

    @property
    def engaged_at(self) -> float | None:
        return self._engaged_at

    @property
    def hotkey(self) -> HotkeyBinding:
        return HOTKEY

    @property
    def hotkey_registered(self) -> bool:
        return self._hotkey_registered

    def subscribe(self, callback: Callback) -> Callable[[], None]:
        self._callbacks.append(callback)

        def unsubscribe() -> None:
            with contextlib.suppress(ValueError):
                self._callbacks.remove(callback)

        return unsubscribe

    def _notify(self) -> None:
        for callback in tuple(self._callbacks):
            try:
                callback(self._engaged, self._reason)
            except Exception:  # pragma: no cover - a bad callback must not block safety
                log.exception("kill-switch callback failed")

    def _publish(self, engaged: bool) -> None:
        event_type = EventType.SAFETY_KILL_ENGAGED if engaged else EventType.SAFETY_KILL_RELEASED
        event = make_event(
            event_type,
            source="vision.killswitch",
            payload={
                "engaged": engaged,
                "reason": self._reason,
                "hotkey": HOTKEY.label,
                "ts": self._clock(),
            },
        )
        bus = self._bus
        if bus is not None and hasattr(bus, "publish_nowait"):
            try:
                bus.publish_nowait(event)  # type: ignore[attr-defined]
            except Exception:  # pragma: no cover
                log.debug("failed to publish kill-switch state", exc_info=True)

    def engage(self, reason: str = "manual") -> bool:
        """Engage the switch. Returns ``False`` if it was already engaged."""

        if self._engaged:
            return False
        self._engaged = True
        self._reason = reason
        self._engaged_at = self._clock()
        self._engaged_count += 1
        self._notify()
        self._publish(True)
        log.warning("kill-switch engaged (%s)", reason)
        return True

    def release(self) -> bool:
        """Release the switch. Returns ``False`` if it was not engaged."""

        if not self._engaged:
            return False
        self._engaged = False
        previous = self._reason
        self._reason = None
        self._engaged_at = None
        self._notify()
        self._publish(False)
        log.warning("kill-switch released (was: %s)", previous)
        return True

    def toggle(self, reason: str = "hotkey") -> bool:
        if self._engaged:
            self.release()
        else:
            self.engage(reason)
        return self._engaged

    # -- Win32 hotkey -------------------------------------------------------
    def _ensure_user32(self) -> object:
        if self._user32 is not None:
            return self._user32
        if sys.platform != "win32":
            raise RuntimeError("global hotkeys require Windows")
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        return self._user32

    def register_windows_hotkey(self) -> bool:
        """Register the global hotkey. Returns ``True`` on success."""

        if self._hotkey_registered:
            return True
        if sys.platform != "win32":
            self.last_error = "global hotkeys require Windows"
            return False
        try:
            user32 = self._ensure_user32()
            if not user32.RegisterHotKey(  # type: ignore[attr-defined]
                None, HOTKEY_ID, HOTKEY.modifiers, HOTKEY.virtual_key
            ):
                error = ctypes.get_last_error()
                self.last_error = f"RegisterHotKey failed (error {error})"
                log.warning(self.last_error)
                return False
        except Exception as exc:  # pragma: no cover - Win32 only
            self.last_error = str(exc)
            log.warning("hotkey registration failed: %s", exc)
            return False
        self._hotkey_registered = True
        self.last_error = None
        return True

    def _unregister_windows_hotkey(self) -> None:
        if not self._hotkey_registered:
            return
        try:
            self._ensure_user32().UnregisterHotKey(None, HOTKEY_ID)  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - teardown
            log.debug("UnregisterHotKey failed", exc_info=True)
        finally:
            self._hotkey_registered = False

    def _message_loop(self) -> None:
        try:
            from ctypes import wintypes

            user32 = self._ensure_user32()
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            self._thread_id = int(kernel32.GetCurrentThreadId())
            message = wintypes.MSG()
            while not self._stop_flag.is_set():
                result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)  # type: ignore[attr-defined]
                if result in (0, -1):
                    break
                if message.message == WM_HOTKEY and int(message.wParam) == HOTKEY_ID:
                    self.toggle("hotkey")
                user32.TranslateMessage(ctypes.byref(message))  # type: ignore[attr-defined]
                user32.DispatchMessageW(ctypes.byref(message))  # type: ignore[attr-defined]
        except Exception:  # pragma: no cover - Win32 only
            log.exception("kill-switch message loop failed")
        finally:
            self._thread_id = None

    def start_listener(self) -> bool:
        """Register the hotkey and spawn the listener thread."""

        if self._thread is not None and self._thread.is_alive():
            return True
        if not self.register_windows_hotkey():
            return False
        self._stop_flag.clear()
        self._thread = threading.Thread(
            target=self._message_loop, name="vespera-killswitch", daemon=True
        )
        self._thread.start()
        return True

    def stop_listener(self) -> None:
        self._stop_flag.set()
        thread_id = self._thread_id
        if thread_id and sys.platform == "win32":
            try:
                self._ensure_user32().PostThreadMessageW(thread_id, WM_QUIT, 0, 0)  # type: ignore[attr-defined]
            except Exception:  # pragma: no cover
                log.debug("PostThreadMessageW failed", exc_info=True)
        thread, self._thread = self._thread, None
        if thread is not None and thread.is_alive():
            thread.join(timeout=0.5)
        self._unregister_windows_hotkey()

    # -- diagnostics --------------------------------------------------------
    def stats(self) -> dict[str, object]:
        return {
            "engaged": self._engaged,
            "reason": self._reason,
            "engaged_at": self._engaged_at,
            "engagements": self._engaged_count,
            "hotkey": HOTKEY.label,
            "hotkey_registered": self._hotkey_registered,
            "last_error": self.last_error,
        }
