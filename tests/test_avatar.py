"""Tests for the avatar state layer: expressions, wardrobe, hit-testing, protocol."""

from __future__ import annotations

import json

import pytest

from avatar_3d.expressions import (
    ARKIT_BLENDSHAPES,
    EMOTION_PRESETS,
    VISEME_BLENDSHAPES,
    ExpressionController,
)
from avatar_3d.hit_test import (
    AlphaMask,
    HitRegion,
    HitTester,
    Hotspot,
    default_hotspots,
    scale_to_mask,
)
from avatar_3d.overlay import (
    FPS_OPTIONS,
    PROTOCOL_VERSION,
    InMemoryOverlayTransport,
    OverlayController,
    OverlayProtocolError,
    OverlaySettings,
    decode_message,
    encode_message,
    menu_spec,
    menu_spec_payload,
)
from avatar_3d.wardrobe import (
    OUTFITS,
    OutfitLockedError,
    WardrobeController,
)


# ---------------------------------------------------------------------------
# Blendshapes
# ---------------------------------------------------------------------------
def test_arkit_rig_is_complete_and_unique() -> None:
    assert len(ARKIT_BLENDSHAPES) == 52
    assert len(set(ARKIT_BLENDSHAPES)) == 52
    assert all(name in ARKIT_BLENDSHAPES for name in ("eyeBlinkLeft", "jawOpen", "tongueOut"))


def test_every_preset_uses_known_blendshapes() -> None:
    # `neutral` is intentionally empty: every shape relaxes to zero.
    assert EMOTION_PRESETS["neutral"] == {}
    for preset, weights in EMOTION_PRESETS.items():
        if preset == "neutral":
            continue
        assert weights, preset
        for shape, value in weights.items():
            assert shape in ARKIT_BLENDSHAPES, f"{preset} references unknown {shape}"
            assert 0.0 <= value <= 1.0


def test_every_viseme_maps_to_known_blendshapes() -> None:
    for viseme, weights in VISEME_BLENDSHAPES.items():
        assert viseme
        for shape, value in weights.items():
            assert shape in ARKIT_BLENDSHAPES, f"{viseme} references unknown {shape}"
            assert 0.0 <= value <= 1.0


def test_expression_controller_smooths_towards_target() -> None:
    controller = ExpressionController(clock=lambda: 0.0)
    controller.set_emotion("happy")
    frame = controller.update(1 / 60)
    assert 0.0 < frame.blendshapes["mouthSmileLeft"] < 0.55
    for _ in range(120):
        frame = controller.update(1 / 60)
    assert frame.blendshapes["mouthSmileLeft"] == pytest.approx(0.55, abs=0.01)
    assert frame.preset == "happy"


def test_expression_controller_rejects_unknown_preset() -> None:
    controller = ExpressionController()
    with pytest.raises(ValueError, match="unknown emotion preset"):
        controller.set_emotion("murderous")


def test_forced_blink_closes_both_eyes_and_reopens() -> None:
    controller = ExpressionController(clock=lambda: 0.0, blink_interval_s=(999, 999))
    controller.force_blink(duration_s=0.1)
    mid = controller.update(0.05)
    assert mid.blendshapes["eyeBlinkLeft"] > 0.9
    assert mid.blendshapes["eyeBlinkRight"] > 0.9
    for _ in range(30):
        later = controller.update(1 / 60)
    assert later.blendshapes["eyeBlinkLeft"] < 0.3


def test_viseme_drives_mouth_shapes_and_stops_cleanly() -> None:
    controller = ExpressionController(clock=lambda: 0.0)
    controller.set_viseme("aa", 1.0)
    frame = controller.update(0.05)
    assert frame.speaking is True
    assert frame.blendshapes["jawOpen"] == pytest.approx(0.8)
    controller.stop_speaking()
    for _ in range(30):
        frame = controller.update(1 / 60)
    assert frame.speaking is False
    assert frame.blendshapes["jawOpen"] < 0.1


def test_yandere_preset_raises_aura_and_blush_presets_raise_blush() -> None:
    controller = ExpressionController(clock=lambda: 0.0)
    controller.set_emotion("yandere")
    for _ in range(60):
        frame = controller.update(1 / 60)
    assert frame.aura > 0.7

    controller.set_emotion("flustered")
    for _ in range(60):
        frame = controller.update(1 / 60)
    assert frame.blush > 0.7
    assert frame.aura < 0.1


def test_shader_override_clamps_values() -> None:
    controller = ExpressionController(clock=lambda: 0.0)
    controller.set_emotion("neutral")
    controller.override_shader(blush=5.0, aura=-2.0)
    for _ in range(30):
        frame = controller.update(1 / 60)
    assert 0.0 <= frame.blush <= 1.0
    assert frame.aura == 0.0


def test_gaze_is_clamped_and_smoothed() -> None:
    controller = ExpressionController(clock=lambda: 0.0)
    controller.set_gaze(10.0, -10.0)
    for _ in range(60):
        frame = controller.update(1 / 60)
    assert frame.gaze[0] <= 1.0
    assert frame.gaze[1] >= -1.0
    assert controller.gaze_blendshapes()["eyeLookOutRight"] >= 0.0


def test_frame_payload_is_json_safe() -> None:
    controller = ExpressionController(clock=lambda: 0.0)
    controller.set_emotion("playful")
    controller.set_viseme("mbp", 0.5)
    payload = controller.update(0.1).as_payload()
    json.dumps(payload)
    assert 0.0 <= payload["blush"] <= 1.0
    assert len(payload["gaze"]) == 2


# ---------------------------------------------------------------------------
# Wardrobe
# ---------------------------------------------------------------------------
def test_wardrobe_starts_locked_and_unlocks_with_tier() -> None:
    wardrobe = WardrobeController(tier=0)
    assert [outfit.id for outfit in wardrobe.available()] == ["academy_uniform"]
    assert wardrobe.current.id == "academy_uniform"
    with pytest.raises(OutfitLockedError):
        wardrobe.equip("date_dress")

    wardrobe.set_tier(2)
    assert wardrobe.equip("date_dress").id == "date_dress"
    assert wardrobe.current.min_tier == 2


def test_wardrobe_override_is_adopted_when_it_unlocks() -> None:
    wardrobe = WardrobeController(tier=0)
    wardrobe.equip("sleepwear", force=True)
    assert wardrobe.override == "sleepwear"
    assert wardrobe.current.id == "sleepwear"

    wardrobe.set_tier(3)
    assert wardrobe.override == "sleepwear"
    wardrobe.set_tier(4)
    assert wardrobe.override is None
    assert wardrobe.current.id == "sleepwear"


def test_wardrobe_downgrade_resets_unearned_outfit() -> None:
    wardrobe = WardrobeController(tier=5)
    wardrobe.equip("intimate_loungewear")
    wardrobe.set_tier(0)
    assert wardrobe.current.id == "academy_uniform"
    assert wardrobe.progression()["tier"] == 0


def test_wardrobe_catalog_is_unique_and_valid() -> None:
    WardrobeController.validate_catalog()
    assert len(OUTFITS) == 6
    assert len({outfit.id for outfit in OUTFITS}) == 6


# ---------------------------------------------------------------------------
# Hit testing
# ---------------------------------------------------------------------------
def _mask() -> AlphaMask:
    return AlphaMask.from_rects(20, 20, [(5, 5, 6, 6)])


def test_transparent_pixels_pass_through() -> None:
    tester = HitTester(_mask())
    result = tester.test(0, 0)
    assert result.pass_through is True
    assert result.region is HitRegion.NONE
    assert tester.test(19, 19).pass_through is True


def test_opaque_pixels_capture_and_classify_as_head() -> None:
    mask = _mask()
    tester = HitTester(
        mask,
        hotspots=[
            Hotspot(HitRegion.HEAD, 5, 5, 6, 6),
            Hotspot(HitRegion.MENU, 0, 0, 2, 2),
        ],
    )
    head = tester.test(7, 7)
    assert head.pass_through is False
    assert head.region is HitRegion.HEAD


def test_menu_hotspot_captures_even_when_transparent() -> None:
    tester = HitTester(_mask(), hotspots=[Hotspot(HitRegion.MENU, 0, 0, 2, 2)])
    result = tester.test(1, 1)
    assert result.region is HitRegion.MENU
    assert result.pass_through is False


def test_alpha_threshold_is_respected() -> None:
    mask = AlphaMask.from_rows([[0, 3, 200]])
    tester = HitTester(mask, alpha_threshold=8)
    assert tester.test(1, 0).pass_through is True
    assert tester.test(2, 0).pass_through is False


def test_out_of_bounds_is_passthrough() -> None:
    tester = HitTester(_mask())
    assert tester.test(-1, 5).pass_through is True
    assert tester.test(5, 100).pass_through is True


def test_mask_validation() -> None:
    with pytest.raises(ValueError):
        AlphaMask(width=2, height=2, data=b"\x00")
    with pytest.raises(ValueError):
        AlphaMask.from_rows([])


def test_scale_to_mask_maps_screen_coordinates() -> None:
    assert scale_to_mask(
        100, 50, screen_width=200, screen_height=100, mask_width=20, mask_height=20
    ) == (10, 10)
    assert scale_to_mask(
        1000, 50, screen_width=200, screen_height=100, mask_width=20, mask_height=20
    )[0] == 19


def test_default_hotspots_are_inside_the_frame() -> None:
    hotspots = default_hotspots(1920, 1080)
    assert {spot.region for spot in hotspots} == {HitRegion.MENU, HitRegion.HEAD, HitRegion.BODY}
    for spot in hotspots:
        assert spot.x >= 0 and spot.y >= 0
        assert spot.x + spot.width <= 1920
        assert spot.y + spot.height <= 1080


# ---------------------------------------------------------------------------
# Overlay protocol
# ---------------------------------------------------------------------------
def test_message_round_trip() -> None:
    message = encode_message("avatar.viseme", viseme="aa", amplitude=0.5, t=1.2)
    decoded = decode_message(json.dumps(message))
    assert decoded["v"] == PROTOCOL_VERSION
    assert decoded["type"] == "avatar.viseme"
    assert decoded["amplitude"] == 0.5


def test_protocol_rejects_bad_messages() -> None:
    with pytest.raises(OverlayProtocolError):
        decode_message(json.dumps({"v": 99, "type": "avatar.frame"}))
    with pytest.raises(OverlayProtocolError):
        decode_message("not json")
    with pytest.raises(OverlayProtocolError):
        decode_message(json.dumps({"v": PROTOCOL_VERSION, "type": "nope"}))
    with pytest.raises(ValueError):
        encode_message("nope")


def test_overlay_settings_validate_values() -> None:
    assert OverlaySettings().base_size == (1920, 1080)
    with pytest.raises(ValueError):
        OverlaySettings(fps=45)
    with pytest.raises(ValueError):
        OverlaySettings(resolution="8k")
    with pytest.raises(ValueError):
        OverlaySettings(scale=0.1)


def test_overlay_controller_pushes_changes() -> None:
    transport = InMemoryOverlayTransport()
    controller = OverlayController(OverlaySettings(fps=60), transport=transport)
    controller.set_fps(30)
    assert controller.settings.fps == 30
    message = transport.last("overlay.configure")
    assert message is not None
    assert message["settings"]["fps"] == 30

    controller.set_resolution("1440p")
    controller.toggle_always_on_top()
    assert controller.settings.always_on_top is False
    assert len([m for m in transport.sent if m["type"] == "overlay.configure"]) == 3


def test_overlay_fps_cycle_includes_adaptive() -> None:
    controller = OverlayController(OverlaySettings(fps=60))
    assert controller.cycle_fps() == 120
    assert controller.cycle_fps() == controller.settings.fps
    assert controller.settings.adaptive is True
    controller.cycle_fps()
    assert controller.settings.adaptive is False
    assert controller.settings.fps in FPS_OPTIONS


def test_menu_spec_has_all_required_sections() -> None:
    sections = menu_spec(OverlaySettings())
    ids = {section.id for section in sections}
    assert ids == {"performance", "appearance", "personality", "permissions", "diagnostics"}
    payload = menu_spec_payload(OverlaySettings())
    json.dumps(payload)
    item_ids = {
        item["id"] for section in payload["sections"] for item in section["items"]
    }
    assert {"fps", "outfit", "kill_switch", "vram", "quit"} <= item_ids


def test_overlay_pushes_frames_and_hitmask() -> None:
    transport = InMemoryOverlayTransport()
    controller = OverlayController(transport=transport)
    controller.push_frame({"blendshapes": {"jawOpen": 0.2}, "gaze": [0.0, 0.0]})
    controller.push_hitmask(2, 2, b"\x00\xff\xff\x00", hotspots=[])
    controller.push_viseme("aa", 0.4, 0.1)
    types = [message["type"] for message in transport.sent]
    assert types == ["avatar.frame", "avatar.hitmask", "avatar.viseme"]
    assert transport.sent[1]["width"] == 2
