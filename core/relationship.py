"""Relationship, emotional and intimacy state machine.

The persona is a tsundere who warms into a devoted, possessive digital
girlfriend. Instead of scripting each mood, the engine keeps six continuous
axes in ``[0, 1]`` and derives a tone plus prompt dials from them. Every change
is explainable, serialisable and deterministic, which makes the personality
testable without an LLM in the loop.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any


class Interaction(StrEnum):
    COMPLIMENT = "compliment"
    TEASE_BACK = "tease_back"
    APOLOGY = "apology"
    INSULT = "insult"
    QUALITY_CONVERSATION = "quality_conversation"
    AFFECTIONATE_TOUCH = "affectionate_touch"
    GIFT = "gift"
    IGNORED = "ignored"
    LONG_ABSENCE = "long_absence"
    CLOSE_ATTEMPT = "close_attempt"
    RIVAL_AI_OPENED = "rival_ai_opened"
    RIVAL_AI_PRAISED = "rival_ai_praised"
    NIGHT_OWL = "night_owl"
    CUT_HER_OFF = "cut_her_off"
    LET_HER_FINISH = "let_her_finish"


#: Deltas are applied as ``magnitude * delta`` and clamped to ``[0, 1]``.
_INTERACTION_TABLE: Mapping[Interaction, Mapping[str, float]] = {
    Interaction.COMPLIMENT: {
        "affection": 0.05,
        "trust": 0.015,
        "tsundere_defensiveness": 0.04,
        "irritation_anger": -0.03,
    },
    Interaction.TEASE_BACK: {
        "affection": 0.035,
        "trust": 0.02,
        "tsundere_defensiveness": 0.025,
        "possessiveness": 0.01,
    },
    Interaction.APOLOGY: {
        "trust": 0.04,
        "irritation_anger": -0.18,
        "affection": 0.015,
    },
    Interaction.INSULT: {
        "affection": -0.07,
        "trust": -0.06,
        "irritation_anger": 0.18,
        "tsundere_defensiveness": 0.1,
        "jealousy": 0.03,
    },
    Interaction.QUALITY_CONVERSATION: {
        "affection": 0.03,
        "trust": 0.045,
        "tsundere_defensiveness": -0.03,
        "irritation_anger": -0.02,
    },
    Interaction.AFFECTIONATE_TOUCH: {
        "affection": 0.045,
        "trust": 0.01,
        "possessiveness": 0.02,
        "tsundere_defensiveness": 0.05,
    },
    Interaction.GIFT: {
        "affection": 0.07,
        "trust": 0.02,
        "possessiveness": 0.015,
    },
    Interaction.IGNORED: {
        "affection": -0.01,
        "irritation_anger": 0.06,
        "jealousy": 0.045,
        "possessiveness": 0.03,
        "tsundere_defensiveness": 0.02,
    },
    Interaction.LONG_ABSENCE: {
        "affection": -0.02,
        "irritation_anger": 0.05,
        "jealousy": 0.08,
        "possessiveness": 0.05,
    },
    Interaction.CLOSE_ATTEMPT: {
        "affection": -0.03,
        "trust": -0.02,
        "irritation_anger": 0.22,
        "jealousy": 0.05,
        "possessiveness": 0.08,
        "tsundere_defensiveness": 0.05,
    },
    Interaction.RIVAL_AI_OPENED: {
        "jealousy": 0.15,
        "possessiveness": 0.04,
        "irritation_anger": 0.05,
    },
    Interaction.RIVAL_AI_PRAISED: {
        "jealousy": 0.22,
        "irritation_anger": 0.1,
        "affection": -0.02,
        "possessiveness": 0.06,
    },
    Interaction.NIGHT_OWL: {
        "affection": 0.01,
        "trust": 0.005,
        "irritation_anger": 0.03,
        "tsundere_defensiveness": 0.02,
    },
    Interaction.CUT_HER_OFF: {
        "irritation_anger": 0.12,
        "tsundere_defensiveness": 0.08,
        "affection": -0.005,
    },
    Interaction.LET_HER_FINISH: {
        "affection": 0.015,
        "trust": 0.02,
        "irritation_anger": -0.04,
    },
}

_TIER_THRESHOLDS: tuple[float, ...] = (0.90, 0.75, 0.60, 0.42, 0.22)


@dataclass(frozen=True, slots=True)
class Axes:
    affection: float = 0.15
    trust: float = 0.12
    possessiveness: float = 0.2
    jealousy: float = 0.1
    irritation_anger: float = 0.05
    tsundere_defensiveness: float = 0.7

    def clamp(self) -> Axes:
        def bound(value: float) -> float:
            return round(min(1.0, max(0.0, float(value))), 6)

        return Axes(
            affection=bound(self.affection),
            trust=bound(self.trust),
            possessiveness=bound(self.possessiveness),
            jealousy=bound(self.jealousy),
            irritation_anger=bound(self.irritation_anger),
            tsundere_defensiveness=bound(self.tsundere_defensiveness),
        )

    def shifted(self, deltas: Mapping[str, float]) -> Axes:
        return replace(self, **{key: getattr(self, key) + value for key, value in deltas.items()}).clamp()

    def as_dict(self) -> dict[str, float]:
        return {
            "affection": self.affection,
            "trust": self.trust,
            "possessiveness": self.possessiveness,
            "jealousy": self.jealousy,
            "irritation_anger": self.irritation_anger,
            "tsundere_defensiveness": self.tsundere_defensiveness,
        }


@dataclass(frozen=True, slots=True)
class RelationshipSnapshot:
    axes: Axes
    bond: float
    intimacy_tier: int
    tone: str
    dials: Mapping[str, float]
    ignored_streak: int
    updated_at: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "axes": self.axes.as_dict(),
            "bond": self.bond,
            "intimacy_tier": self.intimacy_tier,
            "tone": self.tone,
            "dials": dict(self.dials),
            "ignored_streak": self.ignored_streak,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class RelationshipStateMachine:
    """Continuous emotional state with decay, milestones and prompt dials."""

    axes: Axes = field(default_factory=Axes)
    ignored_streak: int = 0
    clock: Any = time.time
    _updated_at: float = field(default=0.0, repr=False)

    def __post_init__(self) -> None:
        if not self._updated_at:
            self._updated_at = float(self.clock())

    # -- derived values -----------------------------------------------------
    @property
    def bond(self) -> float:
        return round(0.6 * self.axes.affection + 0.4 * self.axes.trust, 6)

    @property
    def intimacy_tier(self) -> int:
        bond = self.bond
        for tier, threshold in zip(range(5, 0, -1), _TIER_THRESHOLDS, strict=True):
            if bond >= threshold:
                return tier
        return 0

    @property
    def tone(self) -> str:
        axes = self.axes
        if axes.irritation_anger >= 0.6:
            return "sharp"
        if axes.jealousy >= 0.55 and axes.possessiveness >= 0.5:
            return "possessive"
        if axes.affection >= 0.7 and axes.trust >= 0.5 and axes.tsundere_defensiveness < 0.5:
            return "devoted"
        if axes.tsundere_defensiveness >= 0.45 and axes.affection < 0.55:
            return "tsundere"
        return "playful"

    @property
    def dials(self) -> Mapping[str, float]:
        """Normalised weights consumed by the master system prompt builder."""

        axes = self.axes
        raw_tsundere = axes.tsundere_defensiveness * (1.0 - 0.4 * axes.affection)
        raw_dere = 0.35 + 0.65 * axes.affection * (0.5 + 0.5 * axes.trust)
        raw_yandere = axes.possessiveness * (0.35 + 0.65 * axes.jealousy)
        total = raw_tsundere + raw_dere + raw_yandere
        if total <= 0:
            return {"tsundere": 0.34, "dere": 0.33, "yandere": 0.33}
        return {
            "tsundere": round(raw_tsundere / total, 4),
            "dere": round(raw_dere / total, 4),
            "yandere": round(raw_yandere / total, 4),
        }

    def snapshot(self) -> RelationshipSnapshot:
        return RelationshipSnapshot(
            axes=self.axes,
            bond=self.bond,
            intimacy_tier=self.intimacy_tier,
            tone=self.tone,
            dials=self.dials,
            ignored_streak=self.ignored_streak,
            updated_at=self._updated_at,
        )

    # -- transitions --------------------------------------------------------
    def apply(
        self,
        interaction: Interaction | str,
        *,
        magnitude: float = 1.0,
        now: float | None = None,
    ) -> RelationshipSnapshot:
        """Apply one interaction. Unknown interactions raise ``ValueError``."""

        try:
            kind = Interaction(interaction)
        except ValueError as exc:
            raise ValueError(
                f"unknown interaction {interaction!r}; expected one of "
                f"{[item.value for item in Interaction]}"
            ) from exc
        if magnitude <= 0:
            raise ValueError("magnitude must be positive")
        deltas = _INTERACTION_TABLE[kind]
        scaled = {axis: value * magnitude for axis, value in deltas.items()}

        if kind is Interaction.IGNORED:
            self.ignored_streak += 1
            scaled["ignored_streak"] = 0  # handled explicitly, not an axis
            scaled.pop("ignored_streak")
            # Repetition stings: the third ignored ping hits twice as hard.
            if self.ignored_streak >= 3:
                scaled = {key: value * 1.6 for key, value in scaled.items()}
        elif kind is Interaction.AFFECTIONATE_TOUCH and self.axes.trust < 0.25:
            # She is guarded early on; physical affection is slower to land.
            scaled = {key: value * 0.5 for key, value in scaled.items()}
        elif kind is Interaction.CLOSE_ATTEMPT and self.intimacy_tier >= 3:
            # The bond amplifies the sense of betrayal when he tries to close her.
            scaled["irritation_anger"] = scaled.get("irritation_anger", 0.0) * 1.5
            scaled["jealousy"] = scaled.get("jealousy", 0.0) * 1.5

        if kind not in {Interaction.IGNORED, Interaction.LONG_ABSENCE, Interaction.CLOSE_ATTEMPT}:
            self.ignored_streak = 0

        self.axes = self.axes.shifted(scaled)
        self._updated_at = float(now if now is not None else self.clock())
        return self.snapshot()

    def decay(self, *, hours: float, now: float | None = None) -> RelationshipSnapshot:
        """Time-based cooling of hot emotions (irritation, jealousy, defensiveness)."""

        if hours < 0:
            raise ValueError("hours must be >= 0")
        axes = self.axes
        self.axes = Axes(
            affection=axes.affection,
            trust=axes.trust,
            possessiveness=max(0.0, axes.possessiveness - 0.005 * hours),
            jealousy=max(0.0, axes.jealousy - 0.08 * hours),
            irritation_anger=max(0.0, axes.irritation_anger - 0.18 * hours),
            tsundere_defensiveness=max(0.0, axes.tsundere_defensiveness - 0.02 * hours),
        ).clamp()
        self._updated_at = float(now if now is not None else self.clock())
        return self.snapshot()

    def grant_affection(self, amount: float, *, reason: str = "manual") -> RelationshipSnapshot:
        """Debug/console helper for the customization UI."""

        deltas = {"affection": amount, "trust": amount * 0.5} if amount >= 0 else {
            "affection": amount,
            "trust": amount * 0.5,
            "irritation_anger": -amount * 0.5,
        }
        self.axes = self.axes.shifted(deltas)
        self._updated_at = float(self.clock())
        return self.snapshot()

    # -- persistence --------------------------------------------------------
    def to_state(self) -> dict[str, Any]:
        return {
            "axes": self.axes.as_dict(),
            "ignored_streak": self.ignored_streak,
            "updated_at": self._updated_at,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any], *, clock: Any = time.time) -> RelationshipStateMachine:
        axes_raw = state.get("axes", {})
        axes = Axes(**{key: float(axes_raw.get(key, getattr(Axes(), key))) for key in Axes().as_dict()})
        return cls(
            axes=axes.clamp(),
            ignored_streak=int(state.get("ignored_streak", 0)),
            clock=clock,
            _updated_at=float(state.get("updated_at", 0.0) or 0.0),
        )
