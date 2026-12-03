"""Vespera's eyes and hands: screen capture, window telemetry, VLM, desktop control.

Public surface
--------------
* Capture: :class:`Frame`, :class:`FrameRing`, :class:`DXGICapturer`, :func:`enumerate_monitors`
* Telemetry: :class:`WindowInfo`, :func:`classify_window`, :class:`DesktopTriggerPolicy`
* Vision: :class:`VLMAnalyzer`, :func:`parse_observation`, :class:`MockVLM`
* Control: :class:`ActionRegistry`, :class:`ActionGate`, :class:`WindowsActionExecutor`
* Mischief: :class:`AnticsEngine`, :class:`KillSwitch`

All Windows-only code paths import their dependencies lazily.
"""

from __future__ import annotations

from core.permissions import ControlLevel, Permissions, RiskLevel

from .actions import (
    CAPABILITIES,
    DEFAULT_ACTIONS,
    ActionCategory,
    ActionExecutor,
    ActionGate,
    ActionRegistry,
    ActionResult,
    DesktopAction,
    GateDecision,
    MockExecutor,
    WindowsActionExecutor,
)
from .antics import (
    MESSAGE_POOLS,
    SUPPORTED_LANGUAGES,
    AnticBeat,
    AnticsEngine,
    AnticStage,
    DodgeParams,
    Provocation,
    ScreenBounds,
    clamp_to_screen,
)
from .capture import (
    CaptureBudget,
    CaptureStats,
    DXGICapturer,
    Frame,
    FrameRing,
    MockCapturer,
    MonitorInfo,
    ScreenCapturer,
    enumerate_monitors,
)
from .focus import FocusSession, FocusSnapshot, FocusTracker
from .killswitch import HOTKEY, HotkeyBinding, KillSwitch
from .telemetry import (
    AppCategory,
    DesktopTriggerPolicy,
    InMemoryWindowMonitor,
    Trigger,
    Win32WindowMonitor,
    WindowInfo,
    WindowMonitor,
    classify_window,
)
from .vlm import (
    DEFAULT_QUESTION,
    OBSERVATION_SCHEMA,
    MockVLM,
    SceneObservation,
    VLMAnalyzer,
    VLMBackend,
    VLMRequest,
    build_scene_prompt,
    extract_json_object,
    parse_observation,
)

__all__ = [
    "CAPABILITIES",
    "DEFAULT_ACTIONS",
    "DEFAULT_QUESTION",
    "HOTKEY",
    "MESSAGE_POOLS",
    "OBSERVATION_SCHEMA",
    "SUPPORTED_LANGUAGES",
    "ActionCategory",
    "ActionExecutor",
    "ActionGate",
    "ActionRegistry",
    "ActionResult",
    "AnticBeat",
    "AnticStage",
    "AnticsEngine",
    "AppCategory",
    "CaptureBudget",
    "ControlLevel",
    "CaptureStats",
    "DXGICapturer",
    "DesktopAction",
    "DesktopTriggerPolicy",
    "DodgeParams",
    "FocusSession",
    "FocusSnapshot",
    "FocusTracker",
    "Frame",
    "FrameRing",
    "GateDecision",
    "HotkeyBinding",
    "InMemoryWindowMonitor",
    "KillSwitch",
    "MockCapturer",
    "MockExecutor",
    "MockVLM",
    "MonitorInfo",
    "Permissions",
    "Provocation",
    "SceneObservation",
    "RiskLevel",
    "ScreenBounds",
    "ScreenCapturer",
    "Trigger",
    "VLMAnalyzer",
    "VLMBackend",
    "VLMRequest",
    "Win32WindowMonitor",
    "WindowInfo",
    "WindowMonitor",
    "WindowsActionExecutor",
    "build_scene_prompt",
    "clamp_to_screen",
    "classify_window",
    "enumerate_monitors",
    "extract_json_object",
    "parse_observation",
]
