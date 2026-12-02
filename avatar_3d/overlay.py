"""Overlay settings, right-click menu specification and host messaging.

The renderer host (currently Godot) is deliberately dumb: it owns the transparent
window and the VRM scene, while Python owns timing, state and policy. They speak a
small versioned JSON protocol over loopback WebSocket or shared memory.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

PROTOCOL_VERSION = 1
FPS_OPTIONS = (30, 60, 120)
RESOLUTIONS = ("720p", "1080p", "1440p", "4k")
MAX_MESSAGE_BYTES = 64 * 1024


class OverlayProtocolError(ValueError):
    """Raised for malformed or unsupported host messages."""


@dataclass(frozen=True, slots=True)
class OverlaySettings:
    fps: int = 60
    resolution: str = "1080p"
    monitor: int = 0
    always_on_top: bool = True
    click_through: bool = True
    scale: float = 1.0
    adaptive: bool = False

    def __post_init__(self) -> None:
        if self.fps not in FPS_OPTIONS:
            raise ValueError(f"fps must be one of {FPS_OPTIONS}, got {self.fps}")
        if self.resolution not in RESOLUTIONS:
            raise ValueError(f"resolution must be one of {RESOLUTIONS}, got {self.resolution!r}")
        if self.monitor < 0:
            raise ValueError("monitor index must be >= 0")
        if not 0.25 <= self.scale <= 3.0:
            raise ValueError("scale must be between 0.25 and 3.0")

    @property
    def base_size(self) -> tuple[int, int]:
        return {
            "720p": (1280, 720),
            "1080p": (1920, 1080),
            "1440p": (2560, 1440),
            "4k": (3840, 2160),
        }[self.resolution]

    def as_dict(self) -> dict[str, Any]:
        return {
            "fps": self.fps,
            "resolution": self.resolution,
            "monitor": self.monitor,
            "always_on_top": self.always_on_top,
            "click_through": self.click_through,
            "scale": self.scale,
            "adaptive": self.adaptive,
        }


class OverlayTransport(Protocol):
    def send(self, message: Mapping[str, Any]) -> None: ...


def encode_message(message_type: str, **payload: Any) -> dict[str, Any]:
    """Build a protocol message with version and type."""

    if not message_type or "." not in message_type:
        raise ValueError(f"message type must be namespaced, got {message_type!r}")
    return {"v": PROTOCOL_VERSION, "type": message_type, **payload}


def decode_message(raw: str | bytes) -> dict[str, Any]:
    """Parse and version-check a host message."""

    if isinstance(raw, bytes):
        if len(raw) > MAX_MESSAGE_BYTES:
            raise OverlayProtocolError("message exceeds size limit")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise OverlayProtocolError("message is not valid UTF-8") from exc
    else:
        if len(raw.encode("utf-8")) > MAX_MESSAGE_BYTES:
            raise OverlayProtocolError("message exceeds size limit")
        text = raw
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OverlayProtocolError(f"invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise OverlayProtocolError("message must be a JSON object")
    if payload.get("v") != PROTOCOL_VERSION:
        raise OverlayProtocolError(
            f"unsupported protocol version {payload.get('v')!r}, expected {PROTOCOL_VERSION}"
        )
    message_type = payload.get("type")
    if not isinstance(message_type, str) or "." not in message_type:
        raise OverlayProtocolError("message is missing a namespaced type")
    return payload


class InMemoryOverlayTransport:
    """Test/offline transport that records messages."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def send(self, message: Mapping[str, Any]) -> None:
        if self.closed:
            raise RuntimeError("transport is closed")
        self.sent.append(dict(message))

    def close(self) -> None:
        self.closed = True

    def last(self, message_type: str | None = None) -> dict[str, Any] | None:
        for message in reversed(self.sent):
            if message_type is None or message.get("type") == message_type:
                return message
        return None


@dataclass(frozen=True, slots=True)
class MenuItem:
    id: str
    label: str
    kind: str = "action"  # action | toggle | choice | slider | readout
    value: Any = None
    options: tuple[Any, ...] = ()


@dataclass(frozen=True, slots=True)
class MenuSection:
    id: str
    label: str
    items: tuple[MenuItem, ...] = field(default_factory=tuple)


def menu_spec(settings: OverlaySettings) -> tuple[MenuSection, ...]:
    """The right-click customization menu, shared by every renderer host."""

    return (
        MenuSection(
            "performance",
            "Performance",
            (
                MenuItem("fps", "Frame rate", "choice", settings.fps, (*FPS_OPTIONS, "adaptive")),
                MenuItem("resolution", "Render scale", "choice", settings.resolution, RESOLUTIONS),
                MenuItem("monitor", "Display", "choice", settings.monitor, (0, 1)),
                MenuItem("always_on_top", "Always on top", "toggle", settings.always_on_top),
                MenuItem("click_through", "Click-through transparency", "toggle", settings.click_through),
            ),
        ),
        MenuSection(
            "appearance",
            "Avatar & wardrobe",
            (
                MenuItem("load_model", "Load .vrm / .fbx…"),
                MenuItem("scale", "Character scale", "slider", settings.scale),
                MenuItem("outfit", "Outfit", "choice"),
                MenuItem("blush", "Blush intensity", "slider", 0.0),
                MenuItem("aura", "Yandere aura", "slider", 0.0),
            ),
        ),
        MenuSection(
            "personality",
            "Personality & language",
            (
                MenuItem("tsundere", "Tsundere balance", "slider", 0.55),
                MenuItem("dere", "Dere balance", "slider", 0.45),
                MenuItem("yandere", "Yandere balance", "slider", 0.25),
                MenuItem("proactivity", "Proactivity", "slider", 0.55),
                MenuItem("language", "Primary language", "choice", "en", ("en", "ja", "zh", "es")),
                MenuItem("subtitles", "Subtitles", "toggle", True),
            ),
        ),
        MenuSection(
            "permissions",
            "Permissions & safety",
            (
                MenuItem("screen_vision", "Screen vision", "toggle", True),
                MenuItem("media_control", "Media control", "toggle", True),
                MenuItem("pause_music", "May pause music", "toggle", True),
                MenuItem("antics", "Desktop antics", "toggle", True),
                MenuItem("control_level", "PC control level", "choice", "playful", ("off", "playful", "assertive", "full")),
                MenuItem("kill_switch", "Emergency kill-switch: Ctrl+Alt+Shift+Backspace", "readout"),
            ),
        ),
        MenuSection(
            "diagnostics",
            "Memory & diagnostics",
            (
                MenuItem("vram", "VRAM", "readout"),
                MenuItem("ram", "System RAM", "readout"),
                MenuItem("fps_actual", "Rendered FPS", "readout"),
                MenuItem("memory_browser", "Inspect memory…"),
                MenuItem("restart_overlay", "Reload avatar host"),
                MenuItem("quit", "Quit Vespera"),
            ),
        ),
    )


def menu_spec_payload(settings: OverlaySettings) -> dict[str, Any]:
    return {
        "sections": [
            {
                "id": section.id,
                "label": section.label,
                "items": [
                    {
                        "id": item.id,
                        "label": item.label,
                        "kind": item.kind,
                        "value": item.value,
                        "options": list(item.options),
                    }
                    for item in section.items
                ],
            }
            for section in menu_spec(settings)
        ]
    }


class OverlayController:
    """Owns overlay settings and pushes changes to the renderer host."""

    def __init__(
        self,
        settings: OverlaySettings | None = None,
        *,
        transport: OverlayTransport | None = None,
    ) -> None:
        self._settings = settings or OverlaySettings()
        self.transport = transport

    @property
    def settings(self) -> OverlaySettings:
        return self._settings

    def _send_settings(self, reason: str) -> dict[str, Any]:
        message = encode_message("overlay.configure", settings=self._settings.as_dict(), reason=reason)
        if self.transport is not None:
            self.transport.send(message)
        return message

    def apply(self, **changes: Any) -> OverlaySettings:
        self._settings = replace(self._settings, **changes)
        return self._settings

    def set_fps(self, fps: int | str) -> OverlaySettings:
        if fps == "adaptive":
            self._settings = replace(self._settings, adaptive=True)
        elif isinstance(fps, str) and fps.endswith("fps"):
            self.set_fps(int(fps[:-3]))
            return self._settings
        else:
            self._settings = replace(self._settings, fps=int(fps), adaptive=False)
        self._send_settings("fps")
        return self._settings

    def cycle_fps(self) -> int:
        if self._settings.adaptive:
            self.set_fps(FPS_OPTIONS[2])
            return self._settings.fps
        index = FPS_OPTIONS.index(self._settings.fps)
        next_fps: int | str = "adaptive" if index == len(FPS_OPTIONS) - 1 else FPS_OPTIONS[index + 1]
        self.set_fps(next_fps)
        return self._settings.fps

    def set_resolution(self, resolution: str) -> OverlaySettings:
        self._settings = replace(self._settings, resolution=resolution.lower())
        self._send_settings("resolution")
        return self._settings

    def set_monitor(self, monitor: int) -> OverlaySettings:
        self._settings = replace(self._settings, monitor=int(monitor))
        self._send_settings("monitor")
        return self._settings

    def toggle_always_on_top(self) -> bool:
        self._settings = replace(self._settings, always_on_top=not self._settings.always_on_top)
        self._send_settings("always_on_top")
        return self._settings.always_on_top

    def toggle_click_through(self) -> bool:
        self._settings = replace(self._settings, click_through=not self._settings.click_through)
        self._send_settings("click_through")
        return self._settings.click_through

    def send_menu(self) -> dict[str, Any]:
        message = encode_message(
            "overlay.menu",
            settings=self._settings.as_dict(),
            menu=menu_spec_payload(self._settings),
        )
        if self.transport is not None:
            self.transport.send(message)
        return message

    def push_frame(self, frame_payload: Mapping[str, Any]) -> dict[str, Any]:
        message = encode_message("avatar.frame", frame=dict(frame_payload))
        if self.transport is not None:
            self.transport.send(message)
        return message

    def push_viseme(self, viseme: str, amplitude: float, t: float) -> dict[str, Any]:
        message = encode_message(
            "avatar.viseme", viseme=str(viseme), amplitude=float(amplitude), t=float(t)
        )
        if self.transport is not None:
            self.transport.send(message)
        return message

    def push_hitmask(self, width: int, height: int, data: bytes, *, hotspots: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        import base64

        message = encode_message(
            "avatar.hitmask",
            width=int(width),
            height=int(height),
            encoding="raw-alpha-rle-base64",
            data=base64.b64encode(data).decode("ascii"),
            hotspots=hotspots or [],
        )
        if self.transport is not None:
            self.transport.send(message)
        return message

    def request_quit(self, *, reason: str = "user") -> dict[str, Any]:
        message = encode_message("overlay.quit", reason=reason)
        if self.transport is not None:
            self.transport.send(message)
        return message
