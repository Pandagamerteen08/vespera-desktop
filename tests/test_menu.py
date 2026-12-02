"""Tests for the right-click menu controller."""

from __future__ import annotations

import asyncio
from pathlib import Path

from avatar_3d.wardrobe import WardrobeController
from core.config import load_runtime_config
from core.menu import MenuController
from core.settings import SettingsStore


class FakeOverlay:
    def __init__(self) -> None:
        self.fps: object = None
        self.resolution: str | None = None
        self.monitor: int | None = None
        self.toggles: list[str] = []

    def set_fps(self, fps: object) -> None:
        self.fps = fps

    def set_resolution(self, resolution: str) -> None:
        self.resolution = resolution

    def set_monitor(self, monitor: int) -> None:
        self.monitor = monitor

    def toggle_always_on_top(self) -> bool:
        self.toggles.append("on_top")
        return True

    def toggle_click_through(self) -> bool:
        self.toggles.append("click_through")
        return True


class FakePacing:
    def __init__(self) -> None:
        self.mode: object = "adaptive"
        self.current_fps = 60

    def set_mode(self, mode: object) -> int:
        self.mode = "adaptive" if str(mode) == "adaptive" else f"fixed:{mode}"
        if str(mode).isdigit():
            self.current_fps = int(mode)
        return self.current_fps


class FakeExpressions:
    def __init__(self) -> None:
        self.shader: list[dict[str, float]] = []

    def override_shader(self, **kwargs: float) -> None:
        self.shader.append(dict(kwargs))


class FakeKillswitch:
    def __init__(self) -> None:
        self.engaged = False
        self.reasons: list[str] = []

    def engage(self, reason: str = "") -> None:
        self.engaged = True
        self.reasons.append(reason)


class FakeRouter:
    def __init__(self) -> None:
        self.permissions = None


def _store(tmp_path: Path) -> SettingsStore:
    return SettingsStore(tmp_path / "settings.json", base=load_runtime_config())


def _controller(tmp_path: Path, **overrides):
    store = overrides.pop("settings", None) or _store(tmp_path)
    wardrobe = overrides.pop("wardrobe", None) or WardrobeController(tier=0)
    killswitch = overrides.pop("killswitch", None) or FakeKillswitch()
    quit_calls: list[bool] = []
    overlay = FakeOverlay()
    pacing = FakePacing()
    expressions = FakeExpressions()
    router = FakeRouter()
    diagnostics = lambda: {  # noqa: E731
        "vram": {"used_mb": 6650, "ceiling_mb": 7350},
        "memory": {"episodes": 12},
    }
    menu = MenuController(
        store,
        overlay=overlay,
        pacing=pacing,
        expressions=expressions,
        wardrobe=wardrobe,
        router=router,
        killswitch=killswitch,
        diagnostics=diagnostics,
        on_quit=lambda: quit_calls.append(True),
        **overrides,
    )
    return menu, store, overlay, pacing, expressions, wardrobe, killswitch, router, quit_calls


# ---------------------------------------------------------------------------
# Performance
# ---------------------------------------------------------------------------
def test_fps_fixed_updates_settings_overlay_and_pacing(tmp_path: Path) -> None:
    menu, store, overlay, pacing, *_ = _controller(tmp_path)
    result = asyncio.run(menu.handle("fps", 120))
    assert result.handled is True and result.refresh is True
    assert store.to_runtime().avatar.fps == 120
    assert overlay.fps == 120
    assert pacing.current_fps == 120
    assert store.path.exists()


def test_fps_adaptive_switches_pacing_without_persisting(tmp_path: Path) -> None:
    menu, store, overlay, pacing, *_ = _controller(tmp_path)
    result = asyncio.run(menu.handle("fps", "adaptive"))
    assert result.handled
    assert overlay.fps == "adaptive"
    assert pacing.mode == "adaptive"
    assert store.to_runtime().avatar.fps == 60


def test_resolution_and_monitor(tmp_path: Path) -> None:
    menu, store, overlay, _pacing, *_ = _controller(tmp_path)
    assert asyncio.run(menu.handle("resolution", "1440p")).handled
    assert store.to_runtime().avatar.resolution == "1440p"
    assert overlay.resolution == "1440p"
    assert asyncio.run(menu.handle("monitor", 1)).handled
    assert overlay.monitor == 1


def test_invalid_resolution_is_rejected_without_state_change(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    result = asyncio.run(menu.handle("resolution", "8k"))
    assert result.handled is False
    assert "resolution" in result.message
    assert store.to_runtime().avatar.resolution == "1080p"


def test_always_on_top_and_click_through_toggles(tmp_path: Path) -> None:
    menu, store, overlay, *_ = _controller(tmp_path)
    assert asyncio.run(menu.handle("always_on_top")).handled
    assert store.to_runtime().avatar.always_on_top is False
    assert asyncio.run(menu.handle("click_through", False)).handled
    assert store.to_runtime().avatar.click_through is False
    assert "on_top" in overlay.toggles


def test_scale_is_persisted(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    assert asyncio.run(menu.handle("scale", 1.4)).handled
    assert store.to_runtime().avatar.scale == 1.4


# ---------------------------------------------------------------------------
# Wardrobe and appearance
# ---------------------------------------------------------------------------
def test_locked_outfit_is_refused(tmp_path: Path) -> None:
    menu, _store, _overlay, _pacing, _expressions, wardrobe, *_ = _controller(tmp_path)
    result = asyncio.run(menu.handle("outfit", "date_dress"))
    assert result.handled is False
    assert "unlocks" in result.message
    assert wardrobe.current.id == "academy_uniform"


def test_forced_outfit_override_succeeds(tmp_path: Path) -> None:
    menu, *_rest = _controller(tmp_path)
    wardrobe = _rest[4]
    result = asyncio.run(menu.handle("outfit", {"id": "date_dress", "force": True}))
    assert result.handled
    assert wardrobe.current.id == "date_dress"
    assert result.data["outfit"] == "date_dress"


def test_blush_and_aura_override_shader(tmp_path: Path) -> None:
    menu, _store, _overlay, _pacing, expressions, *_ = _controller(tmp_path)
    assert asyncio.run(menu.handle("blush", 0.8)).handled
    assert asyncio.run(menu.handle("aura", 0.25)).handled
    assert {"blush": 0.8} in expressions.shader
    assert {"aura": 0.25} in expressions.shader


# ---------------------------------------------------------------------------
# Personality and language
# ---------------------------------------------------------------------------
def test_persona_slider_clamps(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    assert asyncio.run(menu.handle("tsundere", 2.0)).handled
    assert store.to_runtime().persona.tsundere == 1.0
    assert asyncio.run(menu.handle("proactivity", -1.0)).handled
    assert store.to_runtime().persona.proactivity == 0.0


def test_language_and_subtitles(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    assert asyncio.run(menu.handle("language", "ja")).handled
    assert store.to_runtime().voice.primary_language == "ja"
    assert asyncio.run(menu.handle("subtitles", False)).handled
    assert store.to_runtime().voice.subtitles is False


def test_unsupported_language_is_rejected(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    result = asyncio.run(menu.handle("language", "klingon"))
    assert result.handled is False
    assert store.to_runtime().voice.primary_language == "en"


# ---------------------------------------------------------------------------
# Permissions and safety
# ---------------------------------------------------------------------------
def test_antics_permission_toggles_and_updates_router(tmp_path: Path) -> None:
    menu, store, _overlay, _pacing, _expressions, _wardrobe, _kill, router, _quit = _controller(tmp_path)
    result = asyncio.run(menu.handle("antics"))
    assert result.handled
    assert store.to_runtime().permissions.desktop_antics is False
    assert router.permissions is not None
    assert router.permissions.desktop_antics is False


def test_control_level_validation(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    assert asyncio.run(menu.handle("control_level", "assertive")).handled
    assert store.to_runtime().permissions.control_level.value == "assertive"
    bad = asyncio.run(menu.handle("control_level", "godmode"))
    assert bad.handled is False
    assert store.to_runtime().permissions.control_level.value == "assertive"


def test_kill_switch_item_engages(tmp_path: Path) -> None:
    menu, _store, _overlay, _pacing, _expressions, _wardrobe, killswitch, *_ = _controller(tmp_path)
    result = asyncio.run(menu.handle("kill_switch"))
    assert result.handled
    assert killswitch.engaged is True


# ---------------------------------------------------------------------------
# Diagnostics and lifecycle
# ---------------------------------------------------------------------------
def test_readouts_return_live_diagnostics(tmp_path: Path) -> None:
    menu, *_ = _controller(tmp_path)
    vram = asyncio.run(menu.handle("vram"))
    assert vram.data["used_mb"] == 6650
    memory = asyncio.run(menu.handle("memory_browser"))
    assert memory.data["memory"]["episodes"] == 12
    fps = asyncio.run(menu.handle("fps_actual"))
    assert fps.data["fps"] == 60


def test_quit_calls_callback(tmp_path: Path) -> None:
    menu, *_rest = _controller(tmp_path)
    quit_calls = _rest[-1]
    result = asyncio.run(menu.handle("quit"))
    assert result.handled
    assert quit_calls == [True]


def test_unknown_item_is_refused(tmp_path: Path) -> None:
    menu, *_ = _controller(tmp_path)
    result = asyncio.run(menu.handle("launch_missiles"))
    assert result.handled is False
    assert "unknown menu item" in result.message


def test_menu_state_and_status(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    asyncio.run(menu.handle("fps", 30))
    state = menu.state()
    assert state["fps"] == 30
    status = menu.status()
    assert status["applied"] == 1
    assert status["settings_path"] == str(store.path)


def test_settings_change_is_persisted_across_reload(tmp_path: Path) -> None:
    menu, store, *_ = _controller(tmp_path)
    asyncio.run(menu.handle("fps", 120))
    reloaded = SettingsStore(store.path, base=load_runtime_config())
    assert reloaded.to_runtime().avatar.fps == 120
