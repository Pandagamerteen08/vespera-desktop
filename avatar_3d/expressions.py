"""Blendshape, gaze and shader-state controller for the 3D avatar.

The host (Godot) owns rendering; Python owns *intent*. This module turns an
emotion preset plus a viseme stream into ARKit-52 weights, eye gaze and shader
intensities (blush, tears, yandere aura), smoothed over time so nothing pops.

Keeping this logic host-agnostic also means it is testable without a GPU and can
drive a future Unity or native renderer unchanged.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

#: The 52 ARKit blendshapes VRM 1.0 avatars are standardised against.
ARKIT_BLENDSHAPES: tuple[str, ...] = (
    "eyeBlinkLeft",
    "eyeBlinkRight",
    "eyeLookDownLeft",
    "eyeLookDownRight",
    "eyeLookInLeft",
    "eyeLookInRight",
    "eyeLookOutLeft",
    "eyeLookOutRight",
    "eyeLookUpLeft",
    "eyeLookUpRight",
    "eyeSquintLeft",
    "eyeSquintRight",
    "eyeWideLeft",
    "eyeWideRight",
    "jawForward",
    "jawLeft",
    "jawRight",
    "jawOpen",
    "mouthClose",
    "mouthDimpleLeft",
    "mouthDimpleRight",
    "mouthFrownLeft",
    "mouthFrownRight",
    "mouthFunnel",
    "mouthLeft",
    "mouthLowerDownLeft",
    "mouthLowerDownRight",
    "mouthPressLeft",
    "mouthPressRight",
    "mouthPucker",
    "mouthRight",
    "mouthRollLower",
    "mouthRollUpper",
    "mouthShrugLower",
    "mouthShrugUpper",
    "mouthSmileLeft",
    "mouthSmileRight",
    "mouthStretchLeft",
    "mouthStretchRight",
    "mouthUpperUpLeft",
    "mouthUpperUpRight",
    "browDownLeft",
    "browDownRight",
    "browInnerUp",
    "browOuterUpLeft",
    "browOuterUpRight",
    "cheekPuff",
    "cheekSquintLeft",
    "cheekSquintRight",
    "noseSneerLeft",
    "noseSneerRight",
    "tongueOut",
)

#: Emotion presets. Values are absolute weights for the listed shapes; anything
#: omitted relaxes back to zero.
EMOTION_PRESETS: Mapping[str, Mapping[str, float]] = {
    "neutral": {},
    "happy": {
        "mouthSmileLeft": 0.55,
        "mouthSmileRight": 0.55,
        "cheekSquintLeft": 0.2,
        "cheekSquintRight": 0.2,
        "eyeSquintLeft": 0.15,
        "eyeSquintRight": 0.15,
        "browOuterUpLeft": 0.2,
        "browOuterUpRight": 0.2,
    },
    "smug": {
        "mouthSmileLeft": 0.5,
        "mouthSmileRight": 0.28,
        "mouthDimpleLeft": 0.3,
        "browOuterUpLeft": 0.25,
        "eyeSquintRight": 0.3,
    },
    "tsundere": {
        "browDownLeft": 0.3,
        "browDownRight": 0.2,
        "mouthFrownLeft": 0.25,
        "mouthPucker": 0.15,
        "cheekSquintLeft": 0.2,
        "eyeSquintRight": 0.15,
    },
    "shy": {
        "eyeLookDownLeft": 0.4,
        "eyeLookDownRight": 0.4,
        "mouthSmileLeft": 0.2,
        "mouthSmileRight": 0.2,
        "browInnerUp": 0.35,
        "mouthPressLeft": 0.2,
        "mouthPressRight": 0.2,
    },
    "annoyed": {
        "browDownLeft": 0.45,
        "browDownRight": 0.45,
        "mouthFrownLeft": 0.4,
        "mouthFrownRight": 0.4,
        "noseSneerLeft": 0.2,
        "eyeSquintLeft": 0.3,
        "eyeSquintRight": 0.3,
    },
    "angry": {
        "browDownLeft": 0.7,
        "browDownRight": 0.7,
        "mouthFrownLeft": 0.6,
        "mouthFrownRight": 0.6,
        "noseSneerLeft": 0.45,
        "noseSneerRight": 0.45,
        "jawForward": 0.2,
        "eyeWideLeft": 0.15,
        "eyeWideRight": 0.15,
    },
    "jealous": {
        "browDownLeft": 0.5,
        "browDownRight": 0.35,
        "mouthFrownLeft": 0.45,
        "mouthFrownRight": 0.3,
        "eyeSquintLeft": 0.4,
        "eyeSquintRight": 0.4,
        "cheekSquintLeft": 0.15,
    },
    "sad": {
        "browInnerUp": 0.6,
        "browDownLeft": 0.2,
        "browDownRight": 0.2,
        "mouthFrownLeft": 0.45,
        "mouthFrownRight": 0.45,
        "eyeLookDownLeft": 0.25,
        "eyeLookDownRight": 0.25,
    },
    "worried": {
        "browInnerUp": 0.5,
        "browOuterUpLeft": 0.15,
        "browOuterUpRight": 0.15,
        "mouthStretchLeft": 0.25,
        "mouthStretchRight": 0.25,
        "eyeWideLeft": 0.25,
        "eyeWideRight": 0.25,
    },
    "playful": {
        "mouthSmileLeft": 0.5,
        "mouthSmileRight": 0.5,
        "tongueOut": 0.25,
        "eyeSquintLeft": 0.35,
        "browOuterUpRight": 0.3,
        "cheekSquintRight": 0.2,
    },
    "affectionate": {
        "mouthSmileLeft": 0.45,
        "mouthSmileRight": 0.45,
        "eyeSquintLeft": 0.3,
        "eyeSquintRight": 0.3,
        "cheekSquintLeft": 0.2,
        "cheekSquintRight": 0.2,
        "browInnerUp": 0.2,
    },
    "surprised": {
        "browInnerUp": 0.5,
        "browOuterUpLeft": 0.6,
        "browOuterUpRight": 0.6,
        "eyeWideLeft": 0.7,
        "eyeWideRight": 0.7,
        "jawOpen": 0.45,
        "mouthFunnel": 0.2,
    },
    "yandere": {
        "browDownLeft": 0.4,
        "browDownRight": 0.4,
        "eyeWideLeft": 0.5,
        "eyeWideRight": 0.5,
        "mouthSmileLeft": 0.65,
        "mouthSmileRight": 0.65,
        "cheekSquintLeft": 0.3,
        "cheekSquintRight": 0.3,
    },
    "flustered": {
        "browInnerUp": 0.45,
        "eyeLookInLeft": 0.35,
        "eyeLookInRight": 0.35,
        "mouthPressLeft": 0.3,
        "mouthPressRight": 0.3,
        "mouthSmileLeft": 0.15,
        "mouthSmileRight": 0.15,
    },
}

#: Presets that raise the yandere aura / blush shader channels.
AURA_PRESETS: Mapping[str, float] = {
    "yandere": 0.85,
    "jealous": 0.45,
    "angry": 0.25,
    "possessive": 0.6,
}
BLUSH_PRESETS: Mapping[str, float] = {
    "shy": 0.7,
    "flustered": 0.9,
    "affectionate": 0.45,
    "tsundere": 0.35,
    "happy": 0.15,
}
TEAR_PRESETS: Mapping[str, float] = {"sad": 0.55, "worried": 0.2, "yandere": 0.35}

#: Viseme → VRM/ARKit mouth shape. Values are the primary shape only; the
#: renderer blends the companion shapes for a natural mouth.
VISEME_BLENDSHAPES: Mapping[str, Mapping[str, float]] = {
    "sil": {},
    "aa": {"jawOpen": 0.8, "mouthFunnel": 0.25},
    "e": {"jawOpen": 0.35, "mouthStretchLeft": 0.3, "mouthStretchRight": 0.3},
    "i": {"jawOpen": 0.2, "mouthSmileLeft": 0.25, "mouthSmileRight": 0.25},
    "o": {"jawOpen": 0.5, "mouthPucker": 0.65},
    "u": {"jawOpen": 0.2, "mouthPucker": 0.8, "mouthFunnel": 0.4},
    "mbp": {"mouthClose": 0.9, "mouthPressLeft": 0.3, "mouthPressRight": 0.3},
    "fv": {"mouthUpperUpLeft": 0.3, "mouthUpperUpRight": 0.3, "jawOpen": 0.1},
    "th": {"tongueOut": 0.2, "jawOpen": 0.15},
    "l": {"jawOpen": 0.25, "tongueOut": 0.1},
    "wq": {"mouthPucker": 0.55, "jawOpen": 0.15},
    "rr": {"jawOpen": 0.3, "mouthFunnel": 0.2},
    "ss": {"mouthStretchLeft": 0.35, "mouthStretchRight": 0.35, "jawOpen": 0.1},
    "dd": {"jawOpen": 0.15, "mouthStretchLeft": 0.15, "mouthStretchRight": 0.15},
    "kk": {"jawOpen": 0.3, "mouthFunnel": 0.15},
    "ch": {"mouthPucker": 0.35, "jawOpen": 0.2},
    "ng": {"jawOpen": 0.2, "mouthClose": 0.2},
}


def clamp_unit(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


@dataclass(frozen=True, slots=True)
class AvatarFrame:
    """One immutable animation frame handed to the renderer."""

    blendshapes: Mapping[str, float]
    gaze: tuple[float, float]
    blush: float
    aura: float
    tears: float
    preset: str
    speaking: bool

    def as_payload(self) -> dict[str, object]:
        return {
            "blendshapes": {key: round(value, 4) for key, value in self.blendshapes.items() if value > 0.001},
            "gaze": [round(self.gaze[0], 4), round(self.gaze[1], 4)],
            "blush": round(self.blush, 4),
            "aura": round(self.aura, 4),
            "tears": round(self.tears, 4),
            "preset": self.preset,
            "speaking": self.speaking,
        }


class ExpressionController:
    """Smooths emotion targets, drives blinks and merges viseme mouth shapes."""

    def __init__(
        self,
        *,
        attack_s: float = 0.12,
        release_s: float = 0.28,
        blink_interval_s: tuple[float, float] = (2.6, 6.4),
        blink_duration_s: float = 0.14,
        seed: int = 7,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if attack_s <= 0 or release_s <= 0:
            raise ValueError("attack/release constants must be positive")
        self._attack = attack_s
        self._release = release_s
        self._blink_interval = blink_interval_s
        self._blink_duration = blink_duration_s
        self._rng = random.Random(seed)
        self._clock = clock
        self._current: dict[str, float] = dict.fromkeys(ARKIT_BLENDSHAPES, 0.0)
        self._targets: dict[str, float] = dict.fromkeys(ARKIT_BLENDSHAPES, 0.0)
        self._preset = "neutral"
        self._preset_weight = 1.0
        self._blush = 0.0
        self._aura = 0.0
        self._tears = 0.0
        self._blush_target = 0.0
        self._aura_target = 0.0
        self._tears_target = 0.0
        self._gaze = (0.0, 0.0)
        self._gaze_target = (0.0, 0.0)
        self._viseme = "sil"
        self._viseme_amplitude = 0.0
        self._speaking = False
        self._blink_active = False
        self._blink_elapsed = 0.0
        self._next_blink = self._rng.uniform(*self._blink_interval)

    # -- intent -------------------------------------------------------------
    @property
    def preset(self) -> str:
        return self._preset

    def set_emotion(self, preset: str, *, intensity: float = 1.0) -> None:
        name = str(preset).strip().lower()
        if name not in EMOTION_PRESETS:
            raise ValueError(
                f"unknown emotion preset {preset!r}; expected one of {sorted(EMOTION_PRESETS)}"
            )
        self._preset = name
        self._preset_weight = clamp_unit(intensity)
        self._targets = dict.fromkeys(ARKIT_BLENDSHAPES, 0.0)
        for shape, value in EMOTION_PRESETS[name].items():
            self._targets[shape] = clamp_unit(value * self._preset_weight)
        self._blush_target = clamp_unit(BLUSH_PRESETS.get(name, 0.0) * self._preset_weight)
        self._aura_target = clamp_unit(AURA_PRESETS.get(name, 0.0) * self._preset_weight)
        self._tears_target = clamp_unit(TEAR_PRESETS.get(name, 0.0) * self._preset_weight)

    def override_shader(self, *, blush: float | None = None, aura: float | None = None, tears: float | None = None) -> None:
        """Manual sliders from the right-click menu (None leaves the preset)."""

        if blush is not None:
            self._blush_target = clamp_unit(blush)
        if aura is not None:
            self._aura_target = clamp_unit(aura)
        if tears is not None:
            self._tears_target = clamp_unit(tears)

    def set_gaze(self, x: float, y: float) -> None:
        """Target gaze in normalized screen space (-1 left .. 1 right)."""

        self._gaze_target = (clamp_unit(x * 0.5 + 0.5) * 2 - 1, clamp_unit(y * 0.5 + 0.5) * 2 - 1)

    def set_viseme(self, viseme: str, amplitude: float = 0.0) -> None:
        name = str(viseme).lower()
        self._viseme = name if name in VISEME_BLENDSHAPES else "sil"
        self._viseme_amplitude = clamp_unit(amplitude)
        self._speaking = self._viseme != "sil" and self._viseme_amplitude > 0.02

    def stop_speaking(self) -> None:
        self._viseme = "sil"
        self._viseme_amplitude = 0.0
        self._speaking = False

    def force_blink(self, *, duration_s: float | None = None) -> None:
        self._blink_active = True
        self._blink_elapsed = 0.0
        self._blink_duration = duration_s or self._blink_duration

    # -- animation ----------------------------------------------------------
    def _rate(self, target: float, current: float, dt: float) -> float:
        tau = self._attack if target > current else self._release
        alpha = 1.0 - math.exp(-dt / tau)
        return current + (target - current) * alpha

    def update(self, dt: float = 1 / 60) -> AvatarFrame:
        if dt <= 0:
            raise ValueError("dt must be positive")
        dt = min(dt, 0.25)
        for shape in ARKIT_BLENDSHAPES:
            self._current[shape] = self._rate(
                self._targets.get(shape, 0.0), self._current[shape], dt
            )
        self._blush = self._rate(self._blush_target, self._blush, dt)
        self._aura = self._rate(self._aura_target, self._aura, dt)
        self._tears = self._rate(self._tears_target, self._tears, dt)
        self._gaze = (
            self._rate(self._gaze_target[0], self._gaze[0], dt),
            self._rate(self._gaze_target[1], self._gaze[1], dt),
        )

        blendshapes = dict(self._current)
        self._apply_blink(blendshapes, dt)
        self._apply_viseme(blendshapes)
        blendshapes = {name: clamp_unit(value) for name, value in blendshapes.items()}
        return AvatarFrame(
            blendshapes=blendshapes,
            gaze=self._gaze,
            blush=self._blush,
            aura=self._aura,
            tears=self._tears,
            preset=self._preset,
            speaking=self._speaking,
        )

    def _apply_blink(self, blendshapes: dict[str, float], dt: float) -> None:
        if not self._blink_active:
            self._next_blink -= dt
            if self._next_blink <= 0:
                self.force_blink()
            else:
                return
        self._blink_elapsed += dt
        progress = min(1.0, self._blink_elapsed / self._blink_duration)
        # 0 → 1 → 0 half-sine so the lid closes and reopens once.
        amount = math.sin(math.pi * progress)
        blendshapes["eyeBlinkLeft"] = max(blendshapes.get("eyeBlinkLeft", 0.0), amount)
        blendshapes["eyeBlinkRight"] = max(blendshapes.get("eyeBlinkRight", 0.0), amount)
        if progress >= 1.0:
            self._blink_active = False
            self._blink_elapsed = 0.0
            self._next_blink = self._rng.uniform(*self._blink_interval)

    def _apply_viseme(self, blendshapes: dict[str, float]) -> None:
        if not self._speaking:
            return
        for shape, weight in VISEME_BLENDSHAPES.get(self._viseme, {}).items():
            blendshapes[shape] = max(
                blendshapes.get(shape, 0.0), clamp_unit(weight * self._viseme_amplitude)
            )

    def gaze_blendshapes(self) -> dict[str, float]:
        """Eye-only fallback for rigs without eye bones."""

        x, y = self._gaze
        return {
            "eyeLookOutLeft": clamp_unit(max(0.0, -x)),
            "eyeLookInLeft": clamp_unit(max(0.0, x)),
            "eyeLookInRight": clamp_unit(max(0.0, -x)),
            "eyeLookOutRight": clamp_unit(max(0.0, x)),
            "eyeLookUpLeft": clamp_unit(max(0.0, y)),
            "eyeLookUpRight": clamp_unit(max(0.0, y)),
            "eyeLookDownLeft": clamp_unit(max(0.0, -y)),
            "eyeLookDownRight": clamp_unit(max(0.0, -y)),
        }
